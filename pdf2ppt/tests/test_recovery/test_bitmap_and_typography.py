"""Regressions for inline images, replacement crops and slide typography."""
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree

import fitz
from PIL import Image
from pptx import Presentation
import pytest

from pdf2pptx_harness.fontconfig import fontconfig_environment
from pdf2pptx_harness.recovery.native_text import (
    _audit_and_repair_span,
    _canonical_font_name,
    _embedded_font_inventory,
    _needs_text_raster_fallback,
    _opaque_rectangle_covers,
    _split_span_baselines,
    native_text_objects,
    rasterize_unreliable_text_spans,
)
from pdf2pptx_harness.rendering.render_scene import SceneRenderer
from pdf2pptx_harness.recovery.service import _assign_text_layer_z
from pdf2pptx_harness.scene.geometry_graph import (
    _save_inline_image_asset,
    extract_page_graph,
)


def _png(mode, color):
    stream = BytesIO()
    Image.new(mode, (2, 2), color).save(stream, format="PNG")
    return stream.getvalue()


def test_inline_image_preserves_mask_and_does_not_alias_xref_zero(tmp_path):
    info = {"number": 2, "width": 2, "height": 2, "bbox": [0, 0, 20, 20], "has-mask": True}
    block = {**info, "image": _png("RGB", "red"), "mask": _png("L", 90)}
    first = _save_inline_image_asset(info, [block], tmp_path)
    second = _save_inline_image_asset(info, [{**block, "image": _png("RGB", "blue")}], tmp_path)
    assert first["sha256"] != second["sha256"]
    with Image.open(tmp_path / Path(first["path"]).name) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((0, 0)) == (255, 0, 0, 90)
    assert _save_inline_image_asset(info, [{**block, "number": 3}], tmp_path) is None
    assert _save_inline_image_asset(info, [{**block, "mask": None}], tmp_path) is None
    assert _save_inline_image_asset(info, [block, block], tmp_path) is None


def test_two_real_inline_pdf_images_are_recovered(tmp_path):
    pdf = tmp_path / "input.pdf"
    with fitz.open() as document:
        page = document.new_page(width=100, height=100)
        stream = document.get_new_xref()
        document.update_object(stream, "<<>>")
        document.update_stream(stream, (
            b"q 20 0 0 20 10 10 cm BI /W 1 /H 1 /CS /RGB /BPC 8 /F /AHx ID ff0000> EI Q\n"
            b"q 20 0 0 20 50 50 cm BI /W 1 /H 1 /CS /RGB /BPC 8 /F /AHx ID 0000ff> EI Q\n"
        ))
        page.set_contents(stream)
        document.save(pdf)
    graph = extract_page_graph(pdf, tmp_path / "graph")
    images = [node for node in graph["nodes"] if node["kind"] == "image"]
    assert len(images) == 2
    assert all(node["asset"]["xref"] == 0 for node in images)
    assert images[0]["asset"]["sha256"] != images[1]["asset"]["sha256"]


def _fallback_inputs(tmp_path):
    pdf = tmp_path / "input.pdf"
    with fitz.open() as document:
        page = document.new_page(width=100, height=100)
        page.insert_text((10, 20), "AB")
        document.save(pdf)
    objects = [
        {"id": "ok", "type": "text", "text": "AB", "bbox": [10, 8, 30, 25]},
        {"id": "outside", "type": "text", "text": "C", "bbox": [200, 200, 210, 220]},
        {"id": "invalid", "type": "text", "text": "D", "bbox": []},
        {"id": "ordinary", "type": "text", "text": "E", "bbox": [40, 8, 50, 25]},
    ]
    report = {"glyph_audit": {"unreliable_mapping_records": [
        {"object_id": name, "source_pdf_font": "CambriaMath"}
        for name in ("ok", "outside", "invalid")
    ]}}
    return pdf, objects, report


def test_only_successfully_replaced_ids_removed(tmp_path):
    pdf, objects, report = _fallback_inputs(tmp_path)
    remaining, layers, audit = rasterize_unreliable_text_spans(
        pdf, objects, report, tmp_path / "assets", run_dir=tmp_path)
    assert {obj["id"] for obj in remaining} == {"ordinary", "outside", "invalid"}
    assert layers[0]["source_object_ids"] == ["ok"]
    assert audit["removed_text_object_count"] == 1
    assert audit["retained_text_object_count"] == 2


def test_crop_failure_does_not_mutate_source_objects(tmp_path, monkeypatch):
    pdf, objects, report = _fallback_inputs(tmp_path)
    original = deepcopy(objects)
    def fail(*args, **kwargs):
        raise RuntimeError("raster failure")
    monkeypatch.setattr(fitz.Page, "get_pixmap", fail)
    with pytest.raises(RuntimeError, match="raster failure"):
        rasterize_unreliable_text_spans(pdf, objects, report, tmp_path / "assets", run_dir=tmp_path)
    assert objects == original
    assert not (tmp_path / "assets").exists()


def test_unnamed_type3_cjk_codepoint_is_a_drawing_not_native_text():
    class Page:
        def get_fonts(self, full):
            return [(62, "n/a", "Type3", "", "F1", "", 0)]
    class Document:
        def extract_font(self, xref):
            return ("", "", "Type3", b"")
    records = _embedded_font_inventory(Document(), Page())
    assert records[0]["pdf_font"] == "Unnamed-T3"
    span = {"font": "Unnamed-T3", "size": 12, "bbox": [10, 10, 20, 20],
            "chars": [{"c": "\uf9d1", "origin": [10, 20], "bbox": [10, 10, 20, 20]}]}
    text, audit = _audit_and_repair_span(span, object_id="icon", source_span_index=0,
                                       font_records=records, trace_index={})
    assert text == "\uf9d1"  # No guessed Unicode substitution.
    assert audit["source_font_subtypes"] == ["Type3"]
    assert _needs_text_raster_fallback(None, audit)


@pytest.mark.parametrize("name,expected", [("CMBX10", "Latin Modern Roman"),
    ("CMR7", "Latin Modern Roman"), ("CMSS12", "Latin Modern Sans"), ("CMTT10", "Latin Modern Mono")])
def test_computer_modern_families_do_not_collapse_to_legacy_type1(name, expected):
    assert _canonical_font_name(name, {name: "Computer Modern"}) == expected


def test_overlapping_rows_are_split_by_baseline_not_compressed_horizontally():
    chars = [{"c": "3", "origin": [10, 20], "bbox": [10, 17, 12, 21]},
             {"c": "4", "origin": [10.1, 23.3], "bbox": [10.1, 20.3, 12.1, 24.3]}]
    span = {"size": 4.14, "chars": chars, "origin": chars[0]["origin"], "bbox": [10, 17, 12.1, 24.3]}
    runs = _split_span_baselines(span, [1, 0])
    assert len(runs) == 2
    assert [run["origin"] for run in runs] == [char["origin"] for char in chars]
    assert [run["bbox"] for run in runs] == [char["bbox"] for char in chars]
    assert len(span["chars"]) == 2
    # The exact same positions are one rotated baseline, not two rows.
    assert len(_split_span_baselines(span, [.1, 3.3])) == 1
    chars[1]["origin"] = [30, 20.01]
    assert len(_split_span_baselines(span, [1, 0])) == 1


def test_runtime_fonts_exposed_to_metrics_and_renderer(tmp_path, monkeypatch):
    runtime = tmp_path / "office"
    (runtime / "program").mkdir(parents=True)
    (runtime / "share/fonts").mkdir(parents=True)
    monkeypatch.setattr("pdf2pptx_harness.fontconfig.libreoffice_executable",
                        lambda: str(runtime / "program/soffice"))
    first = fontconfig_environment({"PATH": "/usr/bin"})
    assert first == fontconfig_environment({"PATH": "/usr/bin"})
    content = Path(first["FONTCONFIG_FILE"]).read_text()
    assert ElementTree.fromstring(content).findtext("dir") == str(runtime / "share/fonts")
    assert "resources/fontconfig/fonts.conf" in content


def test_native_text_behind_artwork_not_forced_to_front(tmp_path):
    pdf = tmp_path / "input.pdf"
    with fitz.open() as document:
        page = document.new_page(width=100, height=100)
        page.insert_text((10, 20), "hidden ")
        page.draw_rect(fitz.Rect(0, 0, 100, 30), fill=(1, 1, 1), color=None)
        page.insert_text((10, 40), "visible")
        document.save(pdf)
    texts, _ = native_text_objects(pdf)
    fallback = [{"id": "crop"}]
    audit = _assign_text_layer_z(texts, fallback, 100)
    assert audit["source_order_restored_count"] == 1
    assert texts[0]["source_occluded_by_rect_seqno"] == 1
    assert texts[1]["source_occluded_by_rect_seqno"] is None
    assert texts[0]["z"] < 1 < texts[1]["z"]  # opaque rectangle paints at seqno 1
    assert fallback[0]["z"] > 100
    unknown = [{"id": "ambiguous", "source_paint_seqno": None}]
    assert _assign_text_layer_z(unknown, [], 100)["visible_or_unproven_top_layer_count"] == 1
    assert unknown[0]["z"] == 100


def test_occlusion_uses_painted_glyph_bounds_not_font_line_box(tmp_path):
    pdf = tmp_path / 'painted_bounds.pdf'
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_text((10, 30), 'hidden', fontsize=11)
        boxes = [fitz.Rect(c[3]) for c in page.get_texttrace()[0]['chars']]
        top = min(b.y0 for b in boxes)
        page.draw_rect(fitz.Rect(0, top-.01, 100, 50), fill=(1,1,1), color=None)
        doc.save(pdf)
    texts, _ = native_text_objects(pdf)
    assert texts[0]['source_occluded_by_rect_seqno'] == 1


def test_rounded_coverage_excludes_corner_cutouts():
    from pdf2pptx_harness.recovery.native_text import _rounded_rectangle_interiors
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.draw_rect(fitz.Rect(10, 10, 90, 90), radius=.2, fill=(1, 1, 1), color=None)
        drawing = page.get_drawings()[0]
        interiors = _rounded_rectangle_interiors(drawing['items'])
        assert interiors
        assert any(box.contains(fitz.Rect(35, 35, 65, 65)) for box in interiors)
        assert not any(box.contains(fitz.Rect(10, 10, 12, 12)) for box in interiors)
        assert _rounded_rectangle_interiors(drawing['items'] + drawing['items']) == []


def test_opaque_normal_groups_allow_coverage_but_transparent_groups_do_not():
    rect = fitz.Rect(0, 0, 100, 100)
    class Page:
        def __init__(self, group):
            self.group = group
            self.rect = rect
        def get_drawings(self, extended):
            return [self.group, {'type':'f', 'level':1, 'items':[('re',rect,1)],
                                 'fill':(1,1,1), 'fill_opacity':1, 'seqno':3}]
    group = {'type':'group', 'level':0, 'opacity':1., 'blendmode':'Normal', 'knockout':False}
    assert _opaque_rectangle_covers(Page(group)) == [(3,rect)]
    assert _opaque_rectangle_covers(Page(group), extended_shapes=False) == []
    for change in ({'opacity':.5}, {'blendmode':'Multiply'}, {'knockout':True}):
        assert _opaque_rectangle_covers(Page({**group, **change})) == []


def test_rectangle_coverage_respects_clips_and_transparency():
    rect = fitz.Rect(0, 0, 100, 100)
    clip = fitz.Rect(20, 20, 80, 80)
    class Page:
        def __init__(self, drawings):
            self.drawings = drawings
            self.rect = rect
        def get_drawings(self, extended):
            return self.drawings
    fill = {"type": "f", "level": 1, "items": [("re", rect, 1)],
            "fill": (1, 1, 1), "fill_opacity": 1, "seqno": 3}
    covers = _opaque_rectangle_covers(Page([
        {"type": "clip", "level": 0, "items": [("re", clip, 1)]}, fill]))
    assert covers == [(3, clip)]
    assert not covers[0][1].contains(fitz.Rect(0, 0, 10, 10))
    assert _opaque_rectangle_covers(Page([
        {"type": "clip", "level": 0, "items": [("l", (0, 0), (100, 100))]}, fill])) == []
    assert _opaque_rectangle_covers(Page([{**fill, "fill_opacity": .5}])) == []
    assert _opaque_rectangle_covers(Page([
        {"type": "group", "level": 0}, fill])) == []


@pytest.mark.parametrize("source_size,scale", [(36, 2), (144, 1), (8064, .5)])
def test_slide_normalization_scales_typography_and_strokes(tmp_path, source_size, scale):
    scene = {"canvas": {"view_box": [0, 0, source_size, source_size],
                        "slide_size_pt": [source_size, source_size]}, "objects": [
        {"id": "text", "type": "text", "bbox": [2, 2, 30, 14], "text": "Text",
         "text_style": {"size_pt": 5, "margin_pt": 1, "character_spacing_pt": .2,
                        "pdf_text_layout": {"baseline_compensated": True,
                                            "target_ascender": .8, "target_descender": -.2}}},
        {"id": "shape", "type": "preset_shape", "preset": "RECTANGLE", "bbox": [1, 20, 15, 30],
         "style": {"line": {"color": "#000000", "width_pt": .5}}},
        {"id": "line", "type": "connector", "points": [[20, 20], [30, 30]],
         "style": {"color": "#000000", "width_pt": .5}},
    ]}
    original = deepcopy(scene)
    output = tmp_path / "out.pptx"
    SceneRenderer(scene, tmp_path / "scene.json").render(output)
    shapes = Presentation(output).slides[0].shapes
    text = next(s for s in shapes if s.name == "text")
    paragraph = text.text_frame.paragraphs[0]
    assert paragraph.runs[0].font.size.pt == pytest.approx(5 * scale)
    assert paragraph.line_spacing.pt == pytest.approx(5 * scale)
    assert text.text_frame.margin_left.pt == pytest.approx(scale)
    assert int(paragraph.runs[0]._r.rPr.get("spc")) == round(20 * scale)
    assert all(s.line.width.pt == pytest.approx(.5 * scale) for s in shapes if s.name != "text")
    assert scene == original
