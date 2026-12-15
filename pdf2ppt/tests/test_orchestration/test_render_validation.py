from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from pdf2pptx_harness.orchestration.render_validation import image_metrics


def test_metrics_align_uniformly_scaled_powerpoint_page(tmp_path: Path) -> None:
    reference = tmp_path / "reference.png"
    candidate = tmp_path / "candidate.png"
    Image.new("RGB", (624, 158), "white").save(reference)
    Image.new("RGB", (1143, 288), "white").save(candidate)

    metrics = image_metrics(reference, candidate, tmp_path / "diff.png")

    assert metrics["mae"] == 0.0
    assert metrics["reference_size_px"] == [624, 158]
    assert metrics["candidate_size_px"] == [1143, 288]
    assert metrics["size_alignment"]["mode"] == "uniform_page_scale"


def test_metrics_reject_nonuniform_page_dimension_change(tmp_path: Path) -> None:
    reference = tmp_path / "reference.png"
    candidate = tmp_path / "candidate.png"
    Image.new("RGB", (100, 100), "white").save(reference)
    Image.new("RGB", (200, 100), "white").save(candidate)

    with pytest.raises(ValueError, match="rendered pixel dimensions differ"):
        image_metrics(reference, candidate, tmp_path / "diff.png")
