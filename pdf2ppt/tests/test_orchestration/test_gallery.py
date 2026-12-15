from __future__ import annotations

from pathlib import Path

from PIL import Image

from pdf2pptx_harness.orchestration.gallery import build_batch_gallery
from pdf2pptx_harness.utils import write_json


def test_batch_gallery_includes_success_and_failure_tiles(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    comparison = ready / "comparison" / "exact_grouped" / "comparison.png"
    comparison.parent.mkdir(parents=True)
    Image.new("RGB", (600, 180), "white").save(comparison)
    reports = ready / "reports"
    reports.mkdir()
    write_json(
        reports / "reconstruction.json",
        {
            "recommended_candidate": "exact_grouped",
            "candidates": {
                "exact_grouped": {
                    "comparison": "comparison/exact_grouped/comparison.png",
                    "metrics": {"full_page": {"mae": 0.01, "ink_iou": 0.9}},
                }
            },
        },
    )
    gallery = build_batch_gallery(
        tmp_path,
        [
            {"case": "ready", "status": "review_required"},
            {"case": "broken", "status": "blocked", "error": "off-page formula"},
        ],
        columns=1,
        tile_width=420,
        tile_height=180,
    )
    assert gallery["format"] == "pdf2pptx-batch-gallery-v1"
    assert gallery["size_px"] == [420, 360]
    assert (tmp_path / "GALLERY.png").is_file()
    assert [item["case"] for item in gallery["records"]] == ["broken", "ready"]
    assert gallery["records"][1]["preview"] == "ready/comparison/exact_grouped/comparison.png"
