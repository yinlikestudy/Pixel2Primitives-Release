"""General regressions for equal bounds, paint identity and grouped alpha."""
from copy import deepcopy
import json
import os
from zipfile import ZipFile

import fitz
import pytest

from pdf2pptx_harness.extraction.case_data import build_elements
from pdf2pptx_harness.orchestration.render_validation import render_pptx
from pdf2pptx_harness.recovery.drawing_evidence import (
    command_segments, contour_error, drawing_segments, recover_group_opacity,
)
from pdf2pptx_harness.recovery.pdf_shape_harness import _prepare_render_scene
from pdf2pptx_harness.recovery.service import (
    _match_source_drawing, _resolved_instance_z, _style_from_element, _svg_commands,
)
from pdf2pptx_harness.rendering.render_scene_alpha import render
from pdf2pptx_harness.scene.pptx_scene_adapter import geometry_graph_to_scene


ROUND_PATH = ("M 10 20 L 10 80 C 10 86 14 90 20 90 L 80 90 "
              "C 86 90 90 86 90 80 L 90 20 C 90 14 86 10 80 10 "
              "L 20 10 C 14 10 10 14 10 20 Z")


def _round_drawing(seqno=5, fill=(1, 1, 1)):
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        shape = page.new_shape()
        current = None
        for command in _svg_commands(ROUND_PATH):
            if command["op"] == "move":
                current = command["point"]
            elif command["op"] == "line":
                shape.draw_line(current, command["to"])
                current = command["to"]
            elif command["op"] == "cubic":
                shape.draw_bezier(current, command["control1"], command["control2"], command["to"])
                current = command["to"]
        shape.finish(fill=fill, color=(0, 0, 0))
        shape.commit()
        drawing = page.get_drawings()[0]
        drawing["seqno"] = seqno
        return drawing


def test_identical_bounds_do_not_alias_rectangle_and_rounded_foreground():
    instance = {"bbox": [10, 10, 90, 90], "svg_path": ROUND_PATH,
                "pymupdf_match": {"matched": True, "seqno": 1, "type": "f"}}
    element = {"drawing_type": "f"}
    rectangle = {"type": "f", "seqno": 1, "rect": fitz.Rect(10, 10, 90, 90),
                 "items": [("re", fitz.Rect(10, 10, 90, 90), 1)], "fill": (.9, .9, .9)}
    rounded = _round_drawing()
    match, audit = _match_source_drawing(element, instance, [rectangle, rounded])
    assert match["seqno"] == 5 and audit["contour_verified"]
    assert audit["upstream_contour_rejected"]
    assert _style_from_element(element, match)["fill"] == [1, 1, 1]
    z, evidence = _resolved_instance_z(element, instance, match, audit, 1)
    assert z == pytest.approx(5.0001)
    assert evidence["source"] == "runtime_component_match"


def test_repeated_contours_keep_occurrence_color_and_z():
    first = _round_drawing(seqno=4, fill=(1, 0, 0))
    second = _round_drawing(seqno=12, fill=(0, 0, 1))
    instance = {"bbox": [10, 10, 90, 90], "svg_path": ROUND_PATH,
                "pymupdf_match": {"matched": True, "seqno": 12, "type": "fs"}}
    match, audit = _match_source_drawing({"drawing_type": "fs"}, instance, [first, second])
    assert match["seqno"] == 12 and match["fill"] == (0, 0, 1)
    assert not audit["upstream_contour_rejected"]


def test_repeated_same_mode_occurrences_consume_distinct_drawings():
    first = _round_drawing(seqno=4, fill=(1, 0, 0))
    second = _round_drawing(seqno=12, fill=(0, 0, 1))
    instance = {"bbox": [10, 10, 90, 90], "svg_path": ROUND_PATH,
                "pymupdf_match": {"matched": False}}
    claimed = set()
    match1, audit1 = _match_source_drawing(
        {"drawing_type": "f"}, instance, [first, second], claimed
    )
    match2, audit2 = _match_source_drawing(
        {"drawing_type": "f"}, instance, [first, second], claimed
    )
    assert match1["seqno"] == 4
    assert match2["seqno"] == 12
    assert claimed == {4, 12}
    assert audit1["occurrence_consumed_match"]
    assert audit2["occurrence_consumed_match"]


def test_contour_evidence_checks_cubic_controls_not_only_curve_counts():
    source = command_segments(_svg_commands(ROUND_PATH), filled=True)
    drawing = _round_drawing()
    assert contour_error(source, drawing_segments(drawing)) < .003
    drawing = deepcopy(drawing)
    index = next(i for i, item in enumerate(drawing["items"]) if item[0] == "c")
    changed = list(drawing["items"][index])
    changed[2] = fitz.Point(changed[2].x + 2, changed[2].y)
    drawing["items"][index] = tuple(changed)
    error = contour_error(source, drawing_segments(drawing))
    assert error is None or error > .003


def test_rectangle_evidence_normalizes_reverse_winding_and_implicit_closure():
    drawing = {"type": "f", "items": [("re", fitz.Rect(10, 20, 30, 40), -1)]}
    source = command_segments(_svg_commands("M 30 40 L 30 20 L 10 20 L 10 40"), filled=True)
    assert contour_error(source, drawing_segments(drawing)) == 0
    opened = command_segments(_svg_commands("M 30 40 L 30 20 L 10 20 L 10 40"))
    assert contour_error(opened, drawing_segments(drawing)) is None


def test_compound_fill_winding_is_not_certified_from_unoriented_segments():
    commands = _svg_commands("M 0 0 L 40 0 L 40 40 L 0 40 Z "
                             "M 10 10 L 10 30 L 30 30 L 30 10 Z")
    assert command_segments(commands, filled=True) == []
    assert command_segments(commands, filled=False)  # Independent stroke segments are safe.


def _group(level, opacity, **extra):
    return {"type": "group", "level": level, "opacity": opacity,
            "isolated": True, "knockout": False, "blendmode": "Normal", **extra}


def _fill(level=2, seqno=1, **extra):
    return {"type": "f", "level": level, "seqno": seqno,
            "fill": (0, 0, 0), "fill_opacity": .4, **extra}


def test_nested_group_alpha_multiplies_and_exits_at_sibling_level():
    records = [_group(0, 1), _group(1, .5), _group(2, .25),
               {"type": "clip", "level": 3}, _fill(4), _fill(1, seqno=2)]
    original = deepcopy(records)
    drawings, audit = recover_group_opacity(records)
    assert drawings[0]["fill_opacity"] == pytest.approx(.05)
    assert drawings[1]["fill_opacity"] == .4
    assert audit["applied_count"] == 2 and audit["unsupported_count"] == 0
    assert records == original


@pytest.mark.parametrize("extra", [{"blendmode": "Multiply"}, {"knockout": True}, {"isolated": False}])
def test_unsupported_compositing_is_reported_not_distributed(extra):
    drawings, report = recover_group_opacity([_group(0, .5, **extra), _fill(1)])
    assert drawings[0]["fill_opacity"] == .4
    assert report["unsupported_count"] == 1 and report["applied_count"] == 0


def test_multi_drawing_group_alpha_is_not_applied_per_child():
    drawings, report = recover_group_opacity([_group(0, .5), _fill(1), _fill(1, seqno=2)])
    assert all(d["fill_opacity"] == .4 for d in drawings)
    assert report["records"][0]["reason"] == "group_requires_multi_drawing_compositing"


def test_zero_group_alpha_and_fill_stroke_approximation_are_explicit():
    drawings, report = recover_group_opacity([
        _group(0, 0), _fill(1, type="fs", stroke_opacity=.8)])
    assert drawings[0]["fill_opacity"] == drawings[0]["stroke_opacity"] == 0
    assert report["records"][0]["warnings"] == ["fill_stroke_overlap_alpha_is_approximate"]


def _transparent_source():
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    form = doc.get_new_xref()
    doc.update_object(form, "<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] "
                      "/Group << /S /Transparency /I true /K false /CS /DeviceRGB >> "
                      "/Resources << /ExtGState << /Inner << /ca .4 >> >> >> >>")
    doc.update_stream(form, b"/Inner gs 0 0 0 rg 20 20 60 60 re f")
    resources = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
    doc.xref_set_key(resources, "XObject", f"<< /Shadow {form} 0 R >>")
    doc.xref_set_key(resources, "ExtGState", "<< /GroupAlpha << /ca .25 >> >>")
    stream = doc.get_new_xref()
    doc.update_object(stream, "<<>>")
    doc.update_stream(stream, b".8 .7 .9 rg 0 0 100 100 re f "
                      b"q /GroupAlpha gs /Shadow Do Q "
                      b"1 1 1 rg 40 40 20 20 re f")
    page.set_contents(stream)
    return doc


def _transparent_scene(doc):
    drawings, report = recover_group_opacity(doc[0].get_drawings(extended=True))
    nodes = []
    for element in build_elements(doc)["elements"]:
        for index, instance in enumerate(element["instances"], 1):
            drawing, audit = _match_source_drawing(element, instance, drawings)
            z, _ = _resolved_instance_z(element, instance, drawing, audit, index)
            nodes.append({"id": element["element_id"], "kind": "path", "z": z,
                          "geometry": _svg_commands(instance["svg_path"]),
                          "style": _style_from_element(element, drawing)})
    scene = geometry_graph_to_scene({"page": {"bbox_pt": [0, 0, 100, 100]}, "nodes": nodes})[0]
    _prepare_render_scene(scene)
    return scene, report


def test_real_pdf_group_alpha_reaches_pptx_not_just_report(tmp_path):
    with _transparent_source() as doc:
        scene, report = _transparent_scene(doc)
    assert report["applied_count"] == 1
    assert any(o["style"].get("fill_alpha") == pytest.approx(.1) for o in scene["objects"])
    scene_path = tmp_path / "scene.json"
    scene_path.write_text(json.dumps(scene))
    render(scene_path, tmp_path / "alpha.pptx")
    with ZipFile(tmp_path / "alpha.pptx") as archive:
        assert b'<a:alpha val="10000"' in archive.read("ppt/slides/slide1.xml")


@pytest.mark.skipif(os.environ.get("PDF2PPTX_TEST_LO") != "1", reason="opt-in LibreOffice roundtrip")
def test_group_shadow_and_outside_foreground_roundtrip_pixels(tmp_path):
    points = [(10, 10), (30, 30), (50, 50)]
    def samples(doc):
        return [list(doc[0].get_pixmap(clip=fitz.Rect(x, y, x+1, y+1)).samples[:3]) for x, y in points]
    with _transparent_source() as doc:
        expected = samples(doc)
        scene, _ = _transparent_scene(doc)
    scene_path = tmp_path / "scene.json"
    scene_path.write_text(json.dumps(scene))
    render(scene_path, tmp_path / "alpha.pptx")
    output, _ = render_pptx(tmp_path / "alpha.pptx", tmp_path)
    with fitz.open(output) as doc:
        actual = samples(doc)
    assert max(abs(a - b) for p, q in zip(actual, expected) for a, b in zip(p, q)) <= 3
