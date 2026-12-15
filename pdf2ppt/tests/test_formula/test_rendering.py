from __future__ import annotations

from pathlib import Path

import fitz
from PIL import Image
import pytest

from pdf2pptx_harness.formula import (
    FormulaRestorationError,
    build_formula_layers,
    extract_formula_drawing_boxes,
    render_formula_layers,
)


def _write_formula_pdf(path: Path, rectangles: list[tuple[float, float, float, float]]) -> None:
    document = fitz.open()
    page = document.new_page(width=120, height=80)
    for rectangle in rectangles:
        shape = page.new_shape()
        shape.draw_rect(fitz.Rect(rectangle))
        shape.finish(color=(0, 0, 0), fill=(0, 0, 0), width=0.5)
        shape.commit()
    document.save(path)
    document.close()


def _write_stroked_formula_pdf(path: Path, *, width: float) -> None:
    document = fitz.open()
    page = document.new_page(width=120, height=80)
    shape = page.new_shape()
    shape.draw_line(fitz.Point(20, 30), fitz.Point(50, 30))
    shape.finish(color=(0, 0, 0), width=width)
    shape.commit()
    document.save(path)
    document.close()


def _write_off_page_formula_pdf(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=120, height=80)
    shape = page.new_shape()
    shape.draw_rect(fitz.Rect(20, 140, 40, 160))
    shape.finish(color=(0, 0, 0), fill=(0, 0, 0), width=0.5)
    shape.commit()
    document.save(path)
    document.close()


def test_extracts_drawing_bboxes_from_formula_only_pdf(tmp_path: Path) -> None:
    pdf = tmp_path / "formula_only.pdf"
    _write_formula_pdf(pdf, [(10, 12, 20, 24), (40, 30, 45, 36)])
    boxes, audit = extract_formula_drawing_boxes(pdf)
    # The accepted box includes half of the 0.5pt painted stroke width.
    assert boxes == [[9.75, 11.75, 20.25, 24.25], [39.75, 29.75, 45.25, 36.25]]
    assert audit["page_count"] == 1
    assert audit["accepted_bbox_count"] == 2
    assert audit["dropped_bbox_count"] == 0


def test_stable_build_api_uses_default_6x_policy(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [(10, 10, 20, 20)])
    layers, audit = build_formula_layers(
        pdf,
        run / "assets" / "formula",
        run_dir=run,
        expected_formula_count=1,
    )
    assert len(layers) == 1
    assert audit["render"]["scale"] == 6.0


def test_zero_height_thick_stroke_is_expanded_and_not_dropped(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_stroked_formula_pdf(pdf, width=8.0)
    boxes, extraction = extract_formula_drawing_boxes(pdf)
    assert len(boxes) == 1
    assert boxes[0] == pytest.approx([16.0, 26.0, 54.0, 34.0])
    assert extraction["accepted"][0]["raw_bbox"][1] == extraction["accepted"][0]["raw_bbox"][3]
    layers, _ = build_formula_layers(
        pdf,
        run / "assets" / "formula",
        run_dir=run,
        expected_formula_count=1,
    )
    assert len(layers) == 1
    assert layers[0]["bbox"][3] - layers[0]["bbox"][1] >= 8.0


def test_renders_6x_transparent_trimmed_png_with_relative_scene_path(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [(20, 20, 30, 30)])
    assets = run / "assets" / "formula"
    layers, audit = render_formula_layers(
        pdf,
        assets,
        run_dir=run,
        expected_formula_count=1,
        padding_pt=4.0,
    )
    assert audit["status"] == "complete"
    assert audit["render"]["scale"] == 6.0
    assert audit["render"]["alpha_guard_px"] == 1
    assert audit["render"]["atomic_publish"] is True
    assert len(layers) == 1
    layer = layers[0]
    assert layer["path"] == "assets/formula/formula_0000.png"
    assert not Path(layer["path"]).is_absolute()
    asset = run / layer["path"]
    assert asset.is_file()
    with Image.open(asset) as image:
        assert image.mode == "RGBA"
        assert image.getchannel("A").getbbox() is not None
        width_pt = layer["bbox"][2] - layer["bbox"][0]
        height_pt = layer["bbox"][3] - layer["bbox"][1]
        assert width_pt == pytest.approx(image.width / 6.0)
        assert height_pt == pytest.approx(image.height / 6.0)
        # The alpha crop is materially tighter than the 18pt padded clip.
        assert width_pt < 14.0
        assert height_pt < 14.0


def test_padding_overlap_produces_one_overlay_and_unique_ownership(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [(20, 20, 22, 24), (24, 20, 26, 24)])
    layers, audit = render_formula_layers(
        pdf,
        run / "assets" / "formula",
        run_dir=run,
        expected_formula_count=2,
        horizontal_gap_pt=0,
        vertical_gap_pt=0,
        padding_pt=1.0,
    )
    assert audit["clustering"]["cluster_count"] == 2
    assert audit["padding_merge"]["output_cluster_count"] == 1
    assert len(layers) == 1
    assert layers[0]["source_drawing_indices"] == [0, 1]


def test_empty_page_is_valid_when_upstream_has_no_formula(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [])
    assets = run / "assets" / "formula"
    assets.mkdir(parents=True)
    (assets / "formula_0099.png").write_bytes(b"stale")
    layers, audit = render_formula_layers(
        pdf,
        assets,
        run_dir=run,
        expected_formula_count=0,
    )
    assert layers == []
    assert audit["status"] == "complete"
    assert audit["formula_expected"] is False
    assert audit["render"]["stale_asset_count"] == 1
    assert list(assets.iterdir()) == []


def test_expected_formula_with_zero_nonempty_layers_is_hard_failure_and_cleans_stale(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [])
    assets = run / "assets" / "formula"
    assets.mkdir(parents=True)
    (assets / "old.png").write_bytes(b"stale")
    with pytest.raises(FormulaRestorationError) as caught:
        render_formula_layers(
            pdf,
            assets,
            run_dir=run,
            expected_formula_count=3,
        )
    assert caught.value.audit["status"] == "failed"
    assert caught.value.audit["errors"][0]["code"] == "formula_layers_empty"
    assert caught.value.audit["render"]["atomic_publish"] is True
    assert list(assets.iterdir()) == []


def test_expected_formula_wholly_outside_page_has_specialized_hard_error(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_off_page_formula_pdf(pdf)
    with pytest.raises(FormulaRestorationError) as caught:
        render_formula_layers(
            pdf,
            run / "assets" / "formula",
            run_dir=run,
            expected_formula_count=1,
        )
    audit = caught.value.audit
    assert audit["extraction"]["drawing_record_count"] == 1
    assert audit["extraction"]["accepted_bbox_count"] == 0
    assert audit["errors"][0]["code"] == "formula_paths_outside_page"


def test_successful_rerun_replaces_entire_asset_directory(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [(10, 10, 20, 20)])
    assets = run / "assets" / "formula"
    assets.mkdir(parents=True)
    (assets / "formula_9999.png").write_bytes(b"stale")
    (assets / "unrelated.txt").write_text("stale", encoding="utf-8")
    layers, audit = render_formula_layers(pdf, assets, run_dir=run, expected_formula_count=1)
    assert {path.name for path in assets.iterdir()} == {"formula_0000.png"}
    assert audit["render"]["stale_asset_count"] == 2
    assert audit["render"]["replaced_assets"] == ["formula_9999.png", "unrelated.txt"]
    assert (run / layers[0]["path"]).is_file()


def test_rejects_assets_outside_run_so_scene_cannot_leak_absolute_path(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [])
    with pytest.raises(ValueError, match="inside the run directory"):
        render_formula_layers(pdf, tmp_path / "outside", run_dir=run, expected_formula_count=0)


def test_rejects_run_root_as_asset_directory(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    pdf = run / "formula_only.pdf"
    _write_formula_pdf(pdf, [])
    with pytest.raises(ValueError, match="dedicated descendant"):
        build_formula_layers(pdf, run, run_dir=run, expected_formula_count=0)
