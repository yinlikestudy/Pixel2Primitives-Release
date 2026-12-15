"""PDF baseline geometry, font aliases and undecodable-glyph regressions."""
from __future__ import annotations

import math
import os

import fitz
import pytest

from pdf2pptx_harness.orchestration.render_validation import render_pptx
from pdf2pptx_harness.recovery.native_text import (
    _canonical_font_name,
    _native_text_layout,
    _needs_text_raster_fallback,
    native_text_objects,
)
from pdf2pptx_harness.rendering.render_scene import SceneRenderer


def _rotated_span(angle):
    dx, dy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    origin = [80.0, 90.0]
    corners = [(origin[0] + dx*x - dy*y, origin[1] + dy*x + dx*y)
               for x in (0, 40) for y in (-10, 3)]
    return {
        "origin": origin, "size": 10, "ascender": 1.0, "descender": -0.3,
        "bbox": [min(p[0] for p in corners), min(p[1] for p in corners),
                 max(p[0] for p in corners), max(p[1] for p in corners)],
    }, (dx, dy)


@pytest.mark.parametrize("angle", [0, 90, -90, 180, 30, -37, 135])
def test_rotated_frame_preserves_page_baseline_and_local_advance(monkeypatch, angle):
    monkeypatch.setattr("pdf2pptx_harness.recovery.native_text._local_font_face",
                        lambda *args: None)
    span, (dx, dy) = _rotated_span(angle)
    box, layout = _native_text_layout(span, "Label", family="Test",
                                     bold=False, italic=False, direction=(dx, dy))
    assert layout["baseline_compensated"]
    assert layout["source_bbox"] == span["bbox"]
    assert box[2] - box[0] == pytest.approx(40.4, abs=1e-4)
    assert box[3] - box[1] == pytest.approx(13.4, abs=1e-4)
    cx, cy = (box[0] + box[2])/2, (box[1] + box[3])/2
    bx, by = box[0] - cx, box[1] + 10 - cy
    painted_baseline = (cx + dx*bx - dy*by, cy + dy*bx + dx*by)
    assert painted_baseline == pytest.approx(span["origin"], abs=1e-4)


@pytest.mark.parametrize("name,alias,expected", [
    ("TimesNewRomanPSMT", "TimesNewRomanPSMT Regula", "Times New Roman"),
    ("TimesNewRomanPS-BoldItal", "TimesNewRomanPS", "Times New Roman"),
    ("ArialMT", "ArialMT Regular", "Arial"),
    ("OpaqueSubset", "TimesNewRomanPSMT Regula", "Times New Roman"),
    ("Helvetica-Bold", None, "Arial"),
    ("Times-Roman", None, "Times New Roman"),
    ("Courier-Oblique", None, "Courier New"),
    ("OpaqueSubset", "Nimbus Roman No9 L", "Nimbus Roman No9 L"),
])
def test_standard_family_not_overridden_by_truncated_embedded_name(name, alias, expected):
    aliases = {name: alias} if alias else None
    assert _canonical_font_name(name, aliases) == expected


def test_undecodable_painted_glyph_gets_visual_fallback_without_guessing_text():
    record = {"source_pdf_font": "Subset-CJK", "unreliable_characters": [{
        "raw_codepoint": "U+6F0F", "trace_glyph_id": 28431,
        "trace_codepoint": "U+FFFD", "trace_match_status": "matched",
    }]}
    assert _needs_text_raster_fallback(None, record)
    record["unreliable_characters"][0]["trace_codepoint"] = "U+6F0F"
    assert not _needs_text_raster_fallback(None, record)
    # Missing font alone is not grounds to rasterize ordinary editable text.
    record["unreliable_characters"][0]["trace_codepoint"] = None
    assert not _needs_text_raster_fallback(None, record)


def _source_pdf(path):
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=420)
        for text, point, rotate in [
            ("Horizontal", (50, 60), 0), ("Upward", (170, 180), 90),
            ("Downward", (300, 100), 270), ("Reverse", (260, 280), 180),
        ]:
            page.insert_text(point, text, fontsize=12, fontname="tiro", rotate=rotate)
        point = fitz.Point(100, 350)
        page.insert_text(point, "Slanted", fontsize=12, fontname="tiro",
                         morph=(point, fitz.Matrix(30)))
        doc.save(path)


def _lines(path):
    with fitz.open(path) as doc:
        return {"".join(s["text"] for s in line["spans"]): line
                for block in doc[0].get_text("dict")["blocks"]
                for line in block.get("lines", [])}


def test_native_pdf_text_direction_uses_clockwise_page_coordinates(tmp_path):
    source = tmp_path / "source.pdf"
    _source_pdf(source)
    objects, _ = native_text_objects(source)
    lines = _lines(source)
    for obj in objects:
        direction = lines[obj["text"]]["dir"]
        assert obj["rotation"] == pytest.approx(math.degrees(math.atan2(direction[1], direction[0])))
        assert obj["text_style"]["font"] == "Times New Roman"
        assert obj["text_style"]["pdf_text_layout"]["baseline_compensated"]


@pytest.mark.skipif(os.environ.get("PDF2PPTX_TEST_LO") != "1", reason="opt-in LibreOffice roundtrip")
def test_rotated_native_text_roundtrip_baselines_and_directions(tmp_path):
    source = tmp_path / "source.pdf"
    _source_pdf(source)
    objects, _ = native_text_objects(source)
    scene = {"canvas": {"view_box": [0, 0, 420, 420], "slide_size_pt": [420, 420]},
             "objects": objects}
    SceneRenderer(scene, tmp_path / "scene.json").render(tmp_path / "result.pptx")
    rendered, _ = render_pptx(tmp_path / "result.pptx", tmp_path)
    expected, actual = _lines(source), _lines(rendered)
    assert set(actual) == set(expected)
    for text, line in expected.items():
        assert actual[text]["dir"] == pytest.approx(line["dir"], abs=0.005)
        assert actual[text]["spans"][0]["origin"] == pytest.approx(
            line["spans"][0]["origin"], abs=0.4)
        assert "Serif" in actual[text]["spans"][0]["font"] or "Times" in actual[text]["spans"][0]["font"]
