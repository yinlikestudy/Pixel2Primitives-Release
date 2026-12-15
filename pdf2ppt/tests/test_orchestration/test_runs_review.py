from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
import zipfile

import fitz
import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from pdf2pptx_harness.contracts import REVIEW_FORMAT, RUN_FORMAT
from pdf2pptx_harness import cli as cli_module
from pdf2pptx_harness import intervention as intervention_module
from pdf2pptx_harness.formula import FormulaRestorationError
from pdf2pptx_harness.intervention import create_intervention
from pdf2pptx_harness.orchestration import reconstruct as reconstruct_module
from pdf2pptx_harness.orchestration.runs import adopt_case, create_run, load_manifest, save_manifest, status_run
from pdf2pptx_harness.extraction import case_data
from pdf2pptx_harness.review import CHECK_FIELDS, apply_review
from pdf2pptx_harness.review import _candidate_registry, select_guarded_candidate
from pdf2pptx_harness.utils import now_iso, sha256_file, write_json
from pdf2pptx_harness.validation.artifacts import audit_candidate, inspect_pptx, validate_scene


def _pdf(path: Path, *, pages: int = 1) -> None:
    document = fitz.open()
    for _ in range(pages):
        page = document.new_page(width=144, height=72)
        page.draw_rect(fitz.Rect(10, 10, 40, 30), color=(0, 0, 0), fill=(1, 0, 0))
    document.save(path)
    document.close()


def test_guard_selection_restores_final_and_consistent_reports(tmp_path):
    run = tmp_path / 'run'
    _manifest(run)
    _candidate(run)
    record = _candidate_registry(run)['exact_grouped']
    write_json(run / 'reports/repair_request.json', {'candidate': 'rejected', 'metrics': {'stale': True}})
    selected = select_guarded_candidate(run, record, reason='Rejected local trial; restore previous candidate')
    request = json.loads((run / 'reports/repair_request.json').read_text())
    manifest = load_manifest(run)
    assert request['candidate'] == 'exact_grouped'
    assert request['metrics'] == {'full_page': {}}
    assert manifest['status'] == 'review_required'
    assert manifest['stages']['intervention']['candidate']['name'] == 'exact_grouped'
    assert sha256_file(run / selected['png']) == record['png_sha256']


def test_guard_selection_rejects_tampered_candidate_before_publication(tmp_path):
    run = tmp_path / 'run'
    _manifest(run)
    _candidate(run)
    record = _candidate_registry(run)['exact_grouped']
    (run / 'candidates/exact_grouped/candidate.png').write_bytes(b'changed')
    with pytest.raises(ValueError, match='guarded candidate changed'):
        select_guarded_candidate(run, record, reason='Must verify candidate before selecting')
    assert not (run / 'final.png').exists()


def _manifest(run: Path, status: str = "review_required") -> dict:
    source = run / "input" / "source.pdf"
    source.parent.mkdir(parents=True, exist_ok=True)
    _pdf(source)
    payload = {
        "format": RUN_FORMAT,
        "run_id": run.name,
        "status": status,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "source": {"path": "input/source.pdf", "sha256": sha256_file(source)},
        "paths": {},
        "stages": {},
        "warnings": [],
        "errors": [],
        "interventions": [],
    }
    write_json(run / "manifest.json", payload)
    return payload


def _candidate(run: Path, name: str = "exact_grouped", *, valid: bool = True) -> None:
    directory = run / "candidates" / name
    directory.mkdir(parents=True, exist_ok=True)
    presentation = Presentation()
    presentation.slide_width = Inches(2)
    presentation.slide_height = Inches(1)
    presentation.slides.add_slide(presentation.slide_layouts[6])
    presentation.save(directory / "candidate.pptx")
    Image.new("RGB", (200, 100), "white").save(directory / "candidate.png")
    Image.new("RGB", (200, 100), "white").save(directory / "candidate.pdf", "PDF")
    write_json(
        directory / "scene.json",
        {
            "format": "pdf2pptx-scene-v1",
            "schema_version": 1,
            "coordinate_system": {"unit": "pt", "origin": "top-left"},
            "canvas": {"view_box": [0, 0, 144, 72], "slide_size_pt": [144, 72]},
            "objects": [],
            "components": [],
        },
    )
    write_json(
        directory / "audit.json",
        {
            "format": "pdf2pptx-candidate-audit-v1",
            "valid": valid,
            "errors": [] if valid else [{"code": "bad"}],
            "render_back": {"valid": True},
        },
    )
    write_json(directory / "metrics.json", {"full_page": {}})
    write_json(directory / "render.json", {"format": "pdf2pptx-render-result-v1"})
    comparison = run / "comparison" / name / "comparison.png"
    comparison.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (200, 100), "white").save(comparison)
    reference = run / "comparison" / "reference.png"
    Image.new("RGB", (200, 100), "white").save(reference)
    record = {
        "name": name,
        "status": "ready",
        "scene": f"candidates/{name}/scene.json",
        "scene_sha256": sha256_file(directory / "scene.json"),
        "pptx": f"candidates/{name}/candidate.pptx",
        "pptx_sha256": sha256_file(directory / "candidate.pptx"),
        "pdf": f"candidates/{name}/candidate.pdf",
        "pdf_sha256": sha256_file(directory / "candidate.pdf"),
        "png": f"candidates/{name}/candidate.png",
        "png_sha256": sha256_file(directory / "candidate.png"),
        "audit": f"candidates/{name}/audit.json",
        "audit_sha256": sha256_file(directory / "audit.json"),
        "metrics_path": f"candidates/{name}/metrics.json",
        "metrics_sha256": sha256_file(directory / "metrics.json"),
        "render_path": f"candidates/{name}/render.json",
        "render_sha256": sha256_file(directory / "render.json"),
        "metrics": {"full_page": {}},
        "reference": "comparison/reference.png",
        "reference_sha256": sha256_file(reference),
        "comparison": f"comparison/{name}/comparison.png",
        "comparison_sha256": sha256_file(comparison),
        "montages": {},
        "montage_sha256": {},
    }
    reports = run / "reports"
    reports.mkdir(exist_ok=True)
    reconstruction_path = reports / "reconstruction.json"
    write_json(
        reconstruction_path,
        {"format": "pdf2pptx-reconstruction-v1", "candidates": {name: record}, "recommended_candidate": name},
    )
    write_json(
        reports / "review_request.json",
        {
            "format": "pdf2pptx-review-request-v1",
            "recommended_candidate": name,
            "required_full_page_evidence": [
                "comparison/reference.png",
                record["png"],
                record["comparison"],
            ],
        },
    )
    manifest = load_manifest(run)
    manifest.setdefault("stages", {})["reconstruction"] = {
        "status": "reconstructed",
        "report": "reports/reconstruction.json",
        "report_sha256": sha256_file(reconstruction_path),
    }
    save_manifest(run, manifest)


def _response(run: Path, *, decision: str = "approve", accepted: list[dict] | None = None) -> Path:
    response = run / "response.json"
    write_json(
        response,
        {
            "format": REVIEW_FORMAT,
            "decision": decision,
            "selected_candidate": "exact_grouped",
            "checks": {key: False for key in CHECK_FIELDS},
            "evidence": [
                "comparison/reference.png",
                "candidates/exact_grouped/candidate.png",
                "comparison/exact_grouped/comparison.png",
                "candidates/exact_grouped/audit.json",
            ],
            "accepted_warnings": accepted or [],
            "notes": "reviewed",
        },
    )
    return response


def test_init_rejects_multi_page_and_copies_one_page(tmp_path: Path) -> None:
    two = tmp_path / "two.pdf"
    one = tmp_path / "one.pdf"
    _pdf(two, pages=2)
    _pdf(one)
    with pytest.raises(ValueError, match="one-page"):
        create_run(two, tmp_path / "bad")
    manifest = create_run(one, tmp_path / "good")
    assert manifest["status"] == "ready_for_reconstruction"
    assert (tmp_path / "good" / "input" / "source.pdf").read_bytes() == one.read_bytes()
    state = json.loads((tmp_path / "good" / "extraction" / "selection_state.json").read_text())
    assert state["mode"] == "all_vector_rule_reconstruction"
    assert not state["formula_confirmed_ids"]
    assert status_run(tmp_path / "good")["next_actions"] == ["reconstruct"]


def test_status_reports_actionable_warning_and_error_details(tmp_path: Path) -> None:
    run = tmp_path / "run"
    manifest = _manifest(run, status="needs_intervention")
    manifest["warnings"] = [{"code": "dash_phase", "message": "inspect SHAPE_7"}]
    manifest["errors"] = [{"code": "formula_alpha_empty", "message": "no alpha"}]
    save_manifest(run, manifest)

    result = status_run(run)

    assert result["warning_count"] == 1
    assert result["error_count"] == 1
    assert result["warnings"] == manifest["warnings"]
    assert result["errors"] == manifest["errors"]
    assert result["next_actions"] == ["intervention create", "intervention apply", "review"]


def test_review_requires_warning_acceptance_and_promotes(tmp_path: Path) -> None:
    run = tmp_path / "run"
    manifest = _manifest(run)
    manifest["warnings"] = [
        {"code": "manual_warning", "message": "inspect", "requires_acceptance": True}
    ]
    save_manifest(run, manifest)
    _candidate(run)
    with pytest.raises(ValueError, match="explicitly accept"):
        apply_review(run, _response(run))
    result = apply_review(
        run,
        _response(run, accepted=[{"code": "manual_warning", "reason": "evidence inspected"}]),
    )
    assert result["status"] == "complete"
    assert (run / "final.pptx").is_file()
    assert load_manifest(run)["status"] == "complete"


def test_review_treats_structural_errors_as_diagnostics_but_requires_audit_file(tmp_path: Path) -> None:
    run = tmp_path / "run"
    _manifest(run)
    _candidate(run, valid=False)
    assert apply_review(run, _response(run))["status"] == "complete"

    run = tmp_path / "missing"
    _manifest(run)
    _candidate(run)
    (run / "candidates" / "exact_grouped" / "audit.json").unlink()
    with pytest.raises(ValueError, match="missing|outside run"):
        apply_review(run, _response(run))


def test_review_detects_registry_and_visual_evidence_tampering(tmp_path: Path) -> None:
    run = tmp_path / "run"
    _manifest(run)
    _candidate(run)
    comparison = run / "comparison" / "exact_grouped" / "comparison.png"
    Image.new("RGB", (200, 100), "black").save(comparison)
    with pytest.raises(ValueError, match="comparison changed"):
        apply_review(run, _response(run))

    _candidate(run)
    reconstruction = run / "reports" / "reconstruction.json"
    payload = json.loads(reconstruction.read_text())
    payload["recommended_candidate"] = "forged"
    write_json(reconstruction, payload)
    with pytest.raises(ValueError, match="registry changed"):
        apply_review(run, _response(run))


def test_reconstruct_publishes_final_without_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "run"
    manifest = _manifest(run, status="partition_complete")
    manifest["stages"]["extraction"] = {
        "status": "partition_complete",
        "formula_element_count": 0,
        "core_file_sha256": {},
    }
    save_manifest(run, manifest)
    (run / "reports").mkdir()
    (run / "extraction").mkdir()
    (run / "extraction" / "input.pdf").write_bytes(
        (run / "input" / "source.pdf").read_bytes()
    )

    monkeypatch.setattr(
        reconstruct_module,
        "repository_provenance",
        lambda: {
            "format": "pdf2pptx-repository-provenance-v1",
            "head": "a" * 40,
            "branch": "main",
            "tracked_worktree_sha256": "b" * 64,
            "tracked_clean": True,
            "tracked_status": [],
        },
    )
    monkeypatch.setattr(
        reconstruct_module,
        "verify_case_file_hashes",
        lambda *_args, **_kwargs: {"ok": True, "errors": []},
    )
    monkeypatch.setattr(
        reconstruct_module,
        "preflight_case",
        lambda *_args, **_kwargs: {"ok": True, "errors": []},
    )
    monkeypatch.setattr(
        reconstruct_module,
        "recover_scene",
        lambda *_args, **_kwargs: {
            "candidates": {
                "exact_grouped": {
                    "canvas": {"slide_size_pt": [144, 72]},
                    "objects": [],
                }
            },
            "reports": {},
        },
    )

    def fake_reference(_pdf: Path, output: Path, *, scale: float) -> Path:
        assert scale == 4.0
        output.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 100), "white").save(output)
        return output

    monkeypatch.setattr(reconstruct_module, "render_pdf", fake_reference)

    def fake_candidate(*_args, **_kwargs) -> dict:
        _candidate(run)
        return json.loads((run / "reports" / "reconstruction.json").read_text())[
            "candidates"
        ]["exact_grouped"]

    monkeypatch.setattr(reconstruct_module, "_candidate_evidence", fake_candidate)

    result = reconstruct_module.reconstruct_run(run)

    assert result["status"] == "reconstructed"
    assert result["final"]["pptx"] == "final.pptx"
    assert (run / "final.pptx").is_file()
    assert (run / "final.pdf").is_file()
    assert (run / "final.png").is_file()
    persisted = load_manifest(run)
    assert persisted["status"] == "reconstructed"
    assert persisted["stages"]["repair"]["status"] == "inspection_required"
    assert (run / "reports" / "repair_request.json").is_file()


def test_intervention_create_snapshots_candidate_and_prefers_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intervention_module, "_tracked_status", lambda: [])
    run = tmp_path / "run"
    _manifest(run)
    _candidate(run)
    created = create_intervention(run, "dash rhythm differs")
    attempt = Path(created["attempt"])
    record = json.loads((attempt / "intervention.json").read_text())
    override = json.loads((attempt / "override.json").read_text())
    assert record["base_candidate"] == "exact_grouped"
    assert override["format"] == "pdf2pptx-structured-override-v1"
    assert (attempt / "input" / "scene.json").is_file()
    assert load_manifest(run)["status"] == "needs_intervention"


def test_intervention_does_not_require_git_cleanliness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "run"
    _manifest(run)
    _candidate(run)
    monkeypatch.setattr(
        intervention_module,
        "_tracked_status",
        lambda: [" M src/pdf2pptx_harness/recovery/shapes.py"],
    )
    result = create_intervention(run, "standalone repair")
    assert Path(result["attempt"]).is_dir()


def test_intervention_tree_rejects_symlinks_and_hardlinks(tmp_path: Path) -> None:
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    target = attempt / "target.txt"
    target.write_text("input", encoding="utf-8")
    symlink = attempt / "escape"
    symlink.symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="symlink"):
        intervention_module._assert_attempt_tree_safe(attempt)
    symlink.unlink()
    os.link(target, attempt / "hardlink.txt")
    with pytest.raises(ValueError, match="hardlink"):
        intervention_module._assert_attempt_tree_safe(attempt)


def test_python_intervention_sandbox_allows_output_and_blocks_escape() -> None:
    probe = intervention_module.probe_python_intervention_sandbox()
    if not probe["ok"]:
        pytest.skip(f"Linux user/mount namespace unavailable: {probe}")
    assert probe["allowed_write"] is True
    assert probe["escaped_write"] is False


def test_python_intervention_timeout_kills_descendants(tmp_path: Path) -> None:
    probe = intervention_module.probe_python_intervention_sandbox()
    if not probe["ok"]:
        pytest.skip(f"Linux user/mount namespace unavailable: {probe}")
    run = tmp_path / "run"
    attempt = tmp_path / "attempt"
    run.mkdir()
    attempt.mkdir()
    script = attempt / "transform.py"
    late = repr(str(attempt / "output" / "late.txt"))
    script.write_text(
        "import argparse, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--run', type=Path, required=True)\n"
        "p.add_argument('--attempt', type=Path, required=True)\n"
        "p.parse_args()\n"
        "subprocess.Popen([sys.executable, '-c', "
        + repr(f"import time; from pathlib import Path; time.sleep(0.5); Path({late}).write_text('late')")
        + "])\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    result = intervention_module._run_python_transform(run, attempt, script, timeout=0.2)
    assert result.returncode == 124
    time.sleep(0.7)
    assert not (attempt / "output" / "late.txt").exists()


def test_intervention_apply_failure_is_persisted_and_cli_returns_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intervention_module, "_tracked_status", lambda: [])
    monkeypatch.setattr(intervention_module, "_tracked_fingerprint", lambda: {})
    run = tmp_path / "run"
    _manifest(run)
    _candidate(run)
    created = create_intervention(run, "exercise failure recording")

    guard_parent = tmp_path / "guard-parent"
    guard = guard_parent / "repository"
    guard.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet"], cwd=guard, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Harness Test",
            "-c",
            "user.email=harness@example.invalid",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "guard",
        ],
        cwd=guard,
        check=True,
    )
    monkeypatch.setattr(intervention_module, "_repo_guard_snapshot", lambda: (guard, {}))
    monkeypatch.setattr(
        intervention_module,
        "_run_python_transform",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 17, "", "intentional failure\n"),
    )
    record = intervention_module.apply_intervention(run, "001")
    persisted = json.loads((Path(created["attempt"]) / "intervention.json").read_text())
    assert record["ok"] is False
    assert persisted["status"] == "failed"
    assert persisted["exit_code"] == 17

    monkeypatch.setattr(cli_module, "apply_intervention", lambda *args, **kwargs: record)
    assert cli_module.main(["intervention", "apply", "--run", str(run), "--id", "001"]) == 1


def test_formula_renderer_is_not_in_active_reconstruction_module() -> None:
    assert not hasattr(reconstruct_module, "build_formula_layers")
    assert not hasattr(reconstruct_module, "merge_formula_layers")


def test_scene_and_pptx_audit_cover_ids_size_groups_and_embedded_images(tmp_path: Path) -> None:
    duplicate_scene = {
        "canvas": {"slide_size_pt": [144, 72]},
        "objects": [
            {"id": "same", "type": "text", "bbox": [0, 0, 10, 10], "z": 1},
            {"id": "same", "type": "text", "bbox": [10, 0, 20, 10], "z": 2},
        ],
        "components": [],
    }
    assert not validate_scene(duplicate_scene)["valid"]

    png = tmp_path / "image.png"
    Image.new("RGB", (8, 8), "red").save(png)
    presentation = Presentation()
    presentation.slide_width = Inches(2)
    presentation.slide_height = Inches(1)
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    first_picture = slide.shapes.add_picture(str(png), 0, 0, Inches(0.5), Inches(0.5))
    first_picture.name = "a"
    second_picture = slide.shapes.add_picture(
        str(png), Inches(1), 0, Inches(0.5), Inches(0.5)
    )
    second_picture.name = "b"
    pptx = tmp_path / "images.pptx"
    presentation.save(pptx)
    inspection = inspect_pptx(pptx, expected_size_pt=[144, 72])
    assert inspection["valid"]
    assert inspection["xml"]["embedded_image_count"] == 2
    assert inspection["xml"]["embedded_image_relationship_count"] == 1

    scene = {
        "canvas": {"slide_size_pt": [144, 72]},
        "objects": [
            {"id": "a", "type": "image", "bbox": [0, 0, 36, 36], "z": 1},
            {"id": "b", "type": "image", "bbox": [72, 0, 108, 36], "z": 2},
        ],
        "components": [],
    }
    assert audit_candidate(scene, pptx)["valid"]
