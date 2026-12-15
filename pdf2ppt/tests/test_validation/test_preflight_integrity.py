from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf2pptx_harness import cli as cli_module
from pdf2pptx_harness.extraction import case_data
from pdf2pptx_harness.orchestration import reconstruct as reconstruct_module
from pdf2pptx_harness.orchestration.runs import adopt_case, create_run, load_manifest
from pdf2pptx_harness.utils import read_json, sha256_file, write_json
from pdf2pptx_harness.validation.preflight import (
    case_file_hashes,
    preflight_case,
    verify_case_file_hashes,
)


def _pdf(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=120, height=80)
    page.draw_rect(
        fitz.Rect(8, 8, 28, 28),
        color=(0, 0, 0),
        fill=(1, 0, 0),
    )
    page.draw_rect(
        fitz.Rect(70, 40, 100, 60),
        color=(0, 0, 0),
        fill=(0, 0, 1),
    )
    document.save(path)
    document.close()


def _completed_case(root: Path) -> Path:
    source = root / "source.pdf"
    case = root / "case"
    _pdf(source)
    case_data.initialize_case(source, case)
    targets = sorted(case_data.target_ids(case))
    assert len(targets) == 2
    state = read_json(case / "selection_state.json")
    state.update(
        {
            "revision": 1,
            "shape_ids": [targets[0]],
            "formula_confirmed_ids": [targets[1]],
            "unreviewed_ids": [],
            "unresolved": [],
            "clean_review_streak": 2,
            "status": "complete",
        }
    )
    write_json(case / "selection_state.json", state)
    validation = case_data.validate_case(case)
    assert validation["valid"], validation
    assert preflight_case(case)["ok"]
    return case


def _error_codes(case: Path) -> set[str]:
    return {item["code"] for item in preflight_case(case)["errors"]}


def _clean_provenance() -> dict[str, object]:
    return {
        "format": "pdf2pptx-repository-provenance-v1",
        "head": "a" * 40,
        "branch": "main",
        "tracked_worktree_sha256": "b" * 64,
        "tracked_clean": True,
        "tracked_status": [],
    }


def test_preflight_requires_exact_shape_formula_complement(tmp_path: Path) -> None:
    case = _completed_case(tmp_path)
    state = read_json(case / "selection_state.json")
    state["formula_confirmed_ids"] = []
    write_json(case / "selection_state.json", state)

    codes = _error_codes(case)

    assert "invalid_partition" in codes
    assert "formula_confirmation_mismatch" in codes


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("selection_source", "source_hash_mismatch"),
        ("build_revision", "stale_case_revision"),
        ("validation_revision", "stale_case_revision"),
        ("build_ids", "stale_build_partition"),
        ("validation_status", "validation_status_not_complete"),
        ("validation_valid", "validation_not_valid"),
    ],
)
def test_preflight_rejects_stale_case_contracts(
    tmp_path: Path, mutation: str, expected_code: str
) -> None:
    case = _completed_case(tmp_path)
    state = read_json(case / "selection_state.json")
    build = read_json(case / "build_manifest.json")
    validation = read_json(case / "validation.json")
    if mutation == "selection_source":
        state["source_sha256"] = "0" * 64
    elif mutation == "build_revision":
        build["state_revision"] += 1
    elif mutation == "validation_revision":
        validation["revision"] += 1
    elif mutation == "build_ids":
        build["shape_element_ids"] = []
    elif mutation == "validation_status":
        validation["status"] = "active"
    elif mutation == "validation_valid":
        validation["valid"] = False
        validation["errors"] = ["real hard failure"]
    write_json(case / "selection_state.json", state)
    write_json(case / "build_manifest.json", build)
    write_json(case / "validation.json", validation)

    assert expected_code in _error_codes(case)


def test_adopt_anchors_every_core_file_and_reconstruct_detects_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _completed_case(tmp_path)
    run = tmp_path / "run"
    manifest = adopt_case(case, run)
    anchors = manifest["stages"]["preparation"]["core_file_sha256"]

    assert anchors == case_file_hashes(run / "extraction")
    assert set(anchors) == set(preflight_case(run / "extraction")["facts"]["required_files"])

    elements = run / "extraction" / "elements.json"
    elements.write_bytes(elements.read_bytes() + b"\n")
    audit = verify_case_file_hashes(run / "extraction", anchors)
    assert not audit["ok"]
    assert audit["errors"][0]["code"] == "extraction_file_hash_mismatch"

    called = False

    def should_not_recover(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("recovery must not consume a changed extraction case")

    monkeypatch.setattr(reconstruct_module, "recover_scene", should_not_recover)
    monkeypatch.setattr(reconstruct_module, "repository_provenance", _clean_provenance)
    with pytest.raises(ValueError, match="integrity check failed"):
        reconstruct_module.reconstruct_run(run)
    assert called is False
    assert load_manifest(run)["status"] == "ready_for_reconstruction"


def test_reconstruct_rejects_partial_hash_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _completed_case(tmp_path)
    run = tmp_path / "run"
    manifest = adopt_case(case, run)
    manifest["stages"]["preparation"]["core_file_sha256"].pop("validation.json")
    write_json(run / "manifest.json", manifest)
    monkeypatch.setattr(reconstruct_module, "repository_provenance", _clean_provenance)

    with pytest.raises(ValueError, match="active case contract"):
        reconstruct_module.reconstruct_run(run)


@pytest.mark.parametrize(
    "filename",
    [
        "input.pdf",
        "document.json",
        "elements.json",
        "selection_state.json",
        "build_manifest.json",
        "validation.json",
    ],
)
def test_every_anchored_core_file_detects_byte_tampering(
    tmp_path: Path, filename: str
) -> None:
    case = _completed_case(tmp_path)
    run = tmp_path / "run"
    anchors = adopt_case(case, run)["stages"]["preparation"]["core_file_sha256"]
    target = run / "extraction" / filename
    target.write_bytes(target.read_bytes() + b"\n")

    audit = verify_case_file_hashes(run / "extraction", anchors)

    assert not audit["ok"]
    mismatch = next(
        item
        for item in audit["errors"]
        if item["code"] == "extraction_file_hash_mismatch"
    )
    assert mismatch["files"] == [filename]


def test_init_rejects_non_pdf_document_even_when_mupdf_can_open_it(
    tmp_path: Path,
) -> None:
    image = tmp_path / "image.png"
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2, 2), False)
    pixmap.save(image)

    with pytest.raises(ValueError, match="not a PDF"):
        create_run(image, tmp_path / "run")
    assert not (tmp_path / "run").exists()


def test_preflight_rejects_non_pdf_input_even_when_mupdf_can_open_it(
    tmp_path: Path,
) -> None:
    case = _completed_case(tmp_path)
    image = tmp_path / "replacement.png"
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 2, 2), False)
    pixmap.save(image)
    (case / "input.pdf").write_bytes(image.read_bytes())
    digest = sha256_file(case / "input.pdf")
    for filename, key in (
        ("document.json", "source_sha256"),
        ("selection_state.json", "source_sha256"),
        ("build_manifest.json", "source_sha256"),
    ):
        payload = read_json(case / filename)
        payload[key] = digest
        write_json(case / filename, payload)

    assert "not_pdf" in _error_codes(case)


def test_formula_scale_option_is_removed_from_api_and_cli(tmp_path: Path) -> None:
    import inspect

    assert "formula_scale" not in inspect.signature(reconstruct_module.reconstruct_run).parameters
    with pytest.raises(SystemExit) as error:
        cli_module.build_parser().parse_args(
            ["reconstruct", "--run", str(tmp_path / "run"), "--formula-scale", "5"]
        )
    assert error.value.code == 2


def test_reconstruct_does_not_use_git_cleanliness_as_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.pdf"
    _pdf(source)
    run = tmp_path / "run"
    create_run(source, run)
    dirty = _clean_provenance()
    dirty.update({"tracked_clean": False, "tracked_status": [" M pipeline.py"]})
    monkeypatch.setattr(reconstruct_module, "repository_provenance", lambda: dirty)

    monkeypatch.setattr(
        reconstruct_module,
        "recover_scene",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("recovery reached")),
    )
    with pytest.raises(RuntimeError, match="recovery reached"):
        reconstruct_module.reconstruct_run(run)


def test_nonterminal_reconstruction_failure_enters_intervention_state(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    source = run / "input" / "source.pdf"
    source.parent.mkdir(parents=True)
    _pdf(source)
    write_json(
        run / "manifest.json",
        {
            "format": "pdf2pptx-run-v1",
            "run_id": "run",
            "status": "partition_complete",
            "created_at": "now",
            "updated_at": "now",
            "source": {"path": "input/source.pdf", "sha256": sha256_file(source)},
            "paths": {},
            "stages": {},
            "warnings": [],
            "errors": [],
            "interventions": [],
        },
    )

    reconstruct_module._record_reconstruction_failure(run, RuntimeError("broken"))

    manifest = load_manifest(run)
    assert manifest["status"] == "needs_intervention"
    assert manifest["stages"]["reconstruction"]["status"] == "needs_intervention"
