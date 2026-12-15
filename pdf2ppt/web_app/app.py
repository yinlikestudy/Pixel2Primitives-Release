"""Run from this checkout with python web_app/app.py."""

import argparse
from functools import wraps
from pathlib import Path
import secrets
import shutil
import sys
from threading import Event, Thread
import time
import webbrowser

from flask import Flask, abort, jsonify, request, Response, send_file, session
from werkzeug.exceptions import HTTPException

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from pdf2pptx_harness.libreoffice import libreoffice_executable
from web_app.demo import EXAMPLE_BOX, make_example
from web_app.jobs import Document, Jobs
from web_app.pdf import InvalidPDF, PDF_LOCK, inspect_pdf, preview, validate_bounds

MAX_MB = 50


def create_app(root=ROOT / "runs/web", workers=1, ttl_hours=24):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32), SESSION_COOKIE_NAME="figureslide",
        SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True,
        MAX_CONTENT_LENGTH=(MAX_MB+1)*1024*1024,
    )
    jobs = Jobs(root, workers, ttl_hours)
    app.extensions["jobs"] = jobs

    @app.before_request
    def require_browser():
        if request.method in {"POST", "DELETE"} and request.headers.get("X-FigureSlide") != "1":
            abort(403)

    @app.after_request
    def prevent_cache(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'none'"
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(exc):
        code = {413: "size", 404: "expired", 409: "busy", 503: "missing_office"}
        return jsonify(error=code.get(exc.code, "invalid_request")), exc.code

    @app.errorhandler(InvalidPDF)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    def owned(handler):
        @wraps(handler)
        def wrapped(key, **kwargs):
            with jobs.lock:
                doc = jobs.documents.get(key)
            if not doc or session.get("owner") != doc.owner:
                abort(404)
            with doc.lock:
                if not doc.path.is_dir():
                    abort(404)
                doc.seen = time.time()
                return handler(doc, **kwargs)
        return wrapped

    @app.get("/")
    def index():
        session.setdefault("owner", secrets.token_hex(24))
        return send_file(ROOT / "web_app/static/index.html")

    @app.post("/api/docs")
    def upload():
        demo = request.args.get("demo") == "1"
        upload = None if demo else request.files.get("file")
        if not demo and (not upload or not upload.filename.lower().endswith(".pdf")):
            raise InvalidPDF("invalid_pdf")
        key = secrets.token_hex(20)
        folder = jobs.root / ("doc_" + key)
        folder.mkdir(mode=0o700)
        path = folder / "input.pdf"
        try:
            if demo:
                name = "Vision Transformer.pdf"
                with PDF_LOCK:
                    make_example(path)
            else:
                name = upload.filename.replace("\\", "/").split("/")[-1][-150:]
                upload.save(path)
                if path.stat().st_size > MAX_MB * 1024**2:
                    abort(413)
            count = inspect_pdf(path)
            (folder / ".figureslide").touch()
            doc = Document(folder, session.setdefault("owner", secrets.token_hex(24)), count, name)
            with jobs.lock:
                jobs.documents[key] = doc
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return jsonify(id=key, pages=count, name=name, bbox=EXAMPLE_BOX if demo else None), 201

    @app.delete("/api/docs/<key>")
    def remove(key):
        with jobs.lock:
            doc = jobs.documents.get(key)
            if not doc or session.get("owner") != doc.owner:
                abort(404)
            with doc.lock:
                if doc.busy:
                    abort(409)
                shutil.rmtree(doc.path)
                jobs.documents.pop(key)
        return "", 204

    @app.get("/api/docs/<key>/pages/<int:page>")
    @owned
    def read_page(doc, page):
        if not 1 <= page <= doc.pages:
            abort(400)
        try:
            data, w, h = preview(doc.path / "input.pdf", page - 1, request.args.get("thumb") == "1")
        except Exception as exc:
            raise InvalidPDF("page_size") from exc
        return Response(data, mimetype="image/png",
                        headers={"X-Width-Pt": str(w), "X-Height-Pt": str(h)})

    @app.post("/api/docs/<key>/jobs")
    @owned
    def start(doc):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        page, bbox = body.get("page"), body.get("bbox")
        if type(page) is not int or not 1 <= page <= doc.pages:
            abort(400)
        # Validate the shape of the request first. Physical limits are checked on the page.
        validate_bounds(bbox)
        if not libreoffice_executable():
            abort(503)
        if not jobs.submit(doc, page - 1, bbox):
            abort(409)
        return jsonify(job=doc.job), 202

    @app.get("/api/docs/<key>")
    @owned
    def status(doc):
        return jsonify(state=doc.state, job=doc.job, page=doc.page, error=doc.error)

    @app.get("/api/docs/<key>/jobs/<job>/<asset>")
    @owned
    def result(doc, job, asset):
        if job != doc.job or doc.state != "done" or asset not in {"final.pptx", "final.png"}:
            abort(404)
        ppt = asset.endswith(".pptx")
        stem = "".join(c for c in Path(doc.name).stem if c.isprintable())[:64]
        name = f"{stem or 'figure'}-p{doc.page}.pptx" if ppt else "preview.png"
        return send_file(doc.path / job / asset, as_attachment=ppt, download_name=name)

    return app


def main():
    parser = argparse.ArgumentParser(description="Select a PDF region and export a PowerPoint slide")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--jobs-root", type=Path, default=ROOT / "runs/web")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--ttl-hours", type=int, default=24)
    parser.add_argument("--open", action="store_true", help="Open the browser on startup")
    args = parser.parse_args()
    if args.ttl_hours < 1:
        parser.error("Use a positive TTL in hours")
    if not libreoffice_executable():
        parser.error("Install LibreOffice Impress or set PDF2PPTX_LIBREOFFICE to the soffice executable.")
    app = create_app(args.jobs_root, args.workers, args.ttl_hours)
    jobs = app.extensions["jobs"]
    jobs.sweep()
    stop = Event()

    def expire():
        while not stop.wait(600):
            jobs.sweep()

    Thread(target=expire, daemon=True).start()
    if args.open:
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
    try:
        app.run(host=args.host, port=args.port, debug=False, use_reloader=False, threaded=True)
    finally:
        stop.set()
        jobs.pool.shutdown()


if __name__ == "__main__":
    main()
