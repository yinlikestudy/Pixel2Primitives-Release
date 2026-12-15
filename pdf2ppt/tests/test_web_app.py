"""The web contract, including real vector crops and isolated sessions."""

from io import BytesIO
import os
import time
from threading import Event

from PIL import Image
from pptx import Presentation
import pymupdf as pdf
import pytest

from web_app import app as web
from web_app import jobs
from web_app.pdf import crop


HEADERS = {"X-FigureSlide": "1"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    server = web.create_app(tmp_path / "jobs")
    server.config["TESTING"] = True
    yield server
    server.extensions["jobs"].pool.shutdown()


def sample(password=None):
    with pdf.open() as document:
        for name in ("Page one", "Page two"):
            page = document.new_page(width=520, height=360)
            page.insert_text((100, 110), name)
            page.draw_rect((85, 85, 205, 135))
            page.insert_text((310, 275), "Outside")
            page.draw_rect((309, 246, 468, 290))
        if password is not None:
            return document.tobytes(encryption=pdf.PDF_ENCRYPT_AES_128,
                                    owner_pw="owner", user_pw=password)
        return document.tobytes()


def upload(client, content=None):
    return client.post("/api/docs", headers=HEADERS, data={
        "file": (BytesIO(content if content is not None else sample()), "../input.pdf")
    })


def start(client, path, page=2, bbox=None):
    return client.post(path + "/jobs", headers=HEADERS, json={
        "page": page, "bbox": [.1, .15, .45, .45] if bbox is None else bbox
    })


def wait_for_job(client, path, *, timeout=150):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(path).json
        if data["state"] in ("done", "error"):
            return data
        time.sleep(.1)
    pytest.fail("Web conversion timed out")


def test_demo_upload_pages_privacy_and_removal(app):
    client = app.test_client()
    assert client.get("/").status_code == 200
    assert client.post("/api/docs?demo=1").status_code == 403
    demo = client.post("/api/docs?demo=1", headers=HEADERS)
    assert demo.json["pages"] == 3 and demo.json["bbox"]
    response = upload(client)
    assert response.status_code == 201 and response.json["name"] == "input.pdf"
    path = "/api/docs/" + response.json["id"]
    assert client.get(path + "/pages/3").status_code == 400
    page = client.get(path + "/pages/2")
    assert page.status_code == 200 and page.mimetype == "image/png"
    assert float(page.headers["X-Width-Pt"]) == 520
    thumb = client.get(path + "/pages/1?thumb=1")
    assert max(Image.open(BytesIO(thumb.data)).size) == 220
    stranger = app.test_client()
    assert stranger.get(path + "/pages/2").status_code == 404
    assert stranger.delete(path, headers=HEADERS).status_code == 404
    assert client.delete(path, headers=HEADERS).status_code == 204
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("payload", [b"", b"not a PDF", b"%PDF-1.5"])
def test_bad_uploads_do_not_persist(app, payload):
    r = upload(app.test_client(), payload)
    assert r.status_code == 400
    assert not list(app.extensions["jobs"].root.iterdir())


@pytest.mark.parametrize("password", ["", "protected"])
def test_encrypted_upload(app, password):
    assert upload(app.test_client(), sample(password)).json["error"] == "encrypted"


@pytest.mark.parametrize("bad", [[0, 0, 1.1, .5], [.2, .5, .8, .1], [0]*4,
                                  [1, 2], [False, 0, 1, 1], [0, 0, float("nan"), 1], "x"])
def test_reject_bad_selections(app, bad):
    client = app.test_client()
    path = "/api/docs/" + upload(client).json["id"]
    assert start(client, path, bbox=bad).status_code == 400
    assert start(client, path, page=0).status_code == 400
    assert start(client, path, page=True).status_code == 400


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("margin", [0, 25])
def test_crop_matches_displayed_page_without_foreign_ink(tmp_path, angle, margin):
    source = tmp_path / "paper.pdf"
    target = tmp_path / "figure.pdf"
    with pdf.open(stream=sample(), filetype="pdf") as doc:
        page = doc[1]
        page.set_cropbox((margin, margin, 520, 360))
        page.set_rotation(angle)
        visible = pdf.Rect(65-margin, 65-margin, 225-margin, 155-margin) * page.rotation_matrix
        bounds = [x / side for x, side in zip(visible, (page.rect.width, page.rect.height)*2)]
        expected = page.get_pixmap(clip=visible).samples
        doc.save(source)
    before = source.read_bytes()
    crop(source, target, 1, bounds)
    assert source.read_bytes() == before
    with pdf.open(target) as doc:
        assert len(doc) == 1 and not doc.is_encrypted
        assert doc[0].get_text().strip() == "Page two"
        assert len(doc[0].get_drawings()) == 1
        assert doc[0].get_pixmap().samples == expected


def test_busy_results_and_expiry(app, monkeypatch):
    client = app.test_client()
    owner = upload(client).json["id"]
    path = "/api/docs/" + owner
    entered, leave = Event(), Event()

    def mock_job(doc, index, bbox):
        entered.set()
        assert leave.wait(15)
        folder = doc.path / doc.job
        folder.mkdir()
        (folder / "final.pptx").write_bytes(b"test")

    monkeypatch.setattr(web, "libreoffice_executable", lambda: "local")
    monkeypatch.setattr(jobs, "convert", mock_job)
    r = start(client, path)
    assert r.status_code == 202 and entered.wait(10)
    assert start(client, path).status_code == 409
    assert client.delete(path, headers=HEADERS).status_code == 409
    leave.set()
    assert wait_for_job(client, path)["state"] == "done"
    prefix = path + "/jobs/" + r.json["job"] + "/"
    assert client.get(prefix + "conversion.log").status_code == 404
    assert client.get(prefix + "final.pptx").data == b"test"
    assert app.test_client().get(prefix + "final.pptx").status_code == 404
    registry = app.extensions["jobs"]
    registry.documents[owner].seen = 0
    unrelated = registry.root / "doc_other"
    unrelated.mkdir()
    registry.sweep()
    assert unrelated.is_dir()
    assert client.get(path).status_code == 404


def test_job_failure_does_not_publish_paths(app, monkeypatch):
    client = app.test_client()
    path = "/api/docs/" + upload(client).json["id"]
    monkeypatch.setattr(web, "libreoffice_executable", lambda: None)
    assert start(client, path).status_code == 503
    monkeypatch.setattr(web, "libreoffice_executable", lambda: "soffice")
    assert start(client, path, bbox=[0,0,.001,.001]).status_code == 202
    response = wait_for_job(client, path)
    assert response["error"] == "bounds" and response["state"] == "error"


@pytest.mark.skipif(not os.environ.get("PDF2PPTX_TEST_LO"), reason="requires LibreOffice")
def test_real_conversion_returns_editable_selected_page_only(app):
    client = app.test_client()
    path = "/api/docs/" + upload(client).json["id"]
    assert start(client, path).status_code == 202
    # Allow the real CLI and LibreOffice to cold-start on a network filesystem.
    data = wait_for_job(client, path, timeout=420)
    assert data["state"] == "done", data
    prefix = path + "/jobs/" + data["job"] + "/"
    preview_image = client.get(prefix + "final.png")
    Image.open(BytesIO(preview_image.data)).verify()
    item = client.get(prefix + "final.pptx")
    assert "input-p2.pptx" in item.headers["Content-Disposition"]
    ppt = Presentation(BytesIO(item.data))
    assert len(ppt.slides) == 1
    content = " ".join(getattr(obj, "text", "") for obj in ppt.slides[0].shapes)
    assert "Page two" in content and "Outside" not in content and "Page one" not in content
    assert not list(app.extensions["jobs"].root.glob("doc_*/*/run"))


def test_visual_crop_guard_restores_missing_ink(tmp_path, monkeypatch):
    from web_app import pdf as backend

    source = tmp_path / "paper.pdf"
    source.write_bytes(sample())
    target = tmp_path / "selection.pdf"
    # Simulate a content-stream rewrite losing a visible patch in a Form XObject.
    clip = backend.pdf.Page.clip_to_rect

    def faulty(self, rect):
        clip(self, rect)
        self.draw_rect((80, 80, 210, 140), color=None, fill=(1, 1, 1))

    monkeypatch.setattr(backend.pdf.Page, "clip_to_rect", faulty)
    backend.crop(source, target, 1, [0, 0, .5, .5])
    with pdf.open(target) as result, pdf.open(source) as reference:
        assert result[0].get_text().strip() == "Page two"
        assert result[0].get_pixmap().samples == reference[1].get_pixmap(clip=result[0].rect).samples
