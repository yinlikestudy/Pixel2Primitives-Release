"""Source-paint regressions with synthetic, dataset-independent PDF fixtures."""
from copy import deepcopy
import io

import fitz
from lxml import etree
import pytest
from PIL import Image

from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.extraction.case_data import build_elements
from pdf2pptx_harness.recovery.pdf_shape_harness import _assign_image_z_from_bboxlog, _prepare_render_scene
from pdf2pptx_harness.recovery.service import _style_from_element, _svg_commands
from pdf2pptx_harness.recovery.source_paint import reconcile_source_paints
from pdf2pptx_harness.recovery.pdf_paint_render import PdfPaintRenderer, _mask_programs
from pdf2pptx_harness.recovery.svg_paint_render import isolated_svg, render_svg
from pdf2pptx_harness.scene.pptx_scene_adapter import geometry_graph_to_scene
from pdf2pptx_harness.scene.geometry_graph import extract_page_graph


def _document(content):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    stream = doc.get_new_xref()
    doc.update_object(stream, "<< >>")
    doc.update_stream(stream, content)
    page.set_contents(stream)
    return doc


def _scene(doc):
    elements = build_elements(doc)["elements"]
    nodes = []
    for element in elements:
        if not element["target"]:
            continue
        for instance in element["instances"]:
            nodes.append({"id": element["element_id"], "kind": "path",
                          "bbox": instance["bbox"],
                          "z": (instance.get("pymupdf_match") or {}).get("seqno", 0),
                          "geometry": _svg_commands(instance["svg_path"]),
                          "style": _style_from_element(element),
                          "provenance": {"path_id": element['path_id'],
                                         "is_clip_color_supply": element.get("is_clip_color_supply", False)}})
    scene = geometry_graph_to_scene({"page": {"bbox_pt": [0, 0, 100, 100]}, "nodes": nodes})[0]
    _prepare_render_scene(scene)
    return scene


def test_restored_clip_cannot_claim_later_fill_geometry():
    parsed = pdf_core.parse_stream(b"q 10 10 20 20 re W n Q 0 0 100 100 re f", 4)
    assert parsed.paths[0].drawing_type == "clip"
    assert parsed.paths[0].companion_ids == []


def test_active_clip_still_has_covering_fill_companion():
    parsed = pdf_core.parse_stream(b"q 10 10 20 20 re W n 0 0 100 100 re f Q", 4)
    assert parsed.paths[0].companion_ids == [parsed.paths[1].path_id]


def test_materialized_mask_buffer_cannot_steal_distant_image_slot():
    graph = {"nodes": [
        {"id": "buffer", "kind": "image", "bbox": [0, 0, 90, 90], "z": 2000000,
         "asset": {"xref": 0, "path": "mask.png"}},
        {"id": "real", "kind": "image", "bbox": [10, 20, 30, 40], "z": 2000001,
         "asset": {"xref": 9, "path": "image.png"}}]}
    _assign_image_z_from_bboxlog(graph, [("fill-image", [10, 20, 30, 40])])
    assert graph["nodes"][0]["audit"]["matched_bboxlog_seqno"] is None
    assert graph["nodes"][1]["z"] == 0


def test_real_inline_image_is_not_dropped_just_for_xref_zero():
    graph = {"nodes": [{"id": "inline", "kind": "image", "bbox": [10, 20, 30, 40],
                        "z": 2000000, "asset": {"xref": 0, "path": "image.png"}}]}
    _assign_image_z_from_bboxlog(graph, [("fill-image", [10, 20, 30, 40])])
    assert graph["nodes"][0]["z"] == 0


def test_real_inline_pdf_image_remains_visible_after_reconciliation(tmp_path):
    with _document(b"q 20 0 0 20 10 10 cm BI /W 1 /H 1 /CS /RGB /BPC 8 /F /AHx ID ff0000> EI Q") as doc:
        source = tmp_path / "inline.pdf"
        doc.save(source)
        assert doc[0].get_image_info(xrefs=True)[0]["xref"] == 0
        bboxlog = doc[0].get_bboxlog()
    graph_dir = tmp_path / "graph"
    graph = extract_page_graph(source, graph_dir)
    _assign_image_z_from_bboxlog(graph, bboxlog)
    scene = geometry_graph_to_scene(graph)[0]
    _prepare_render_scene(scene)
    _, images, report = reconcile_source_paints(source, {"objects": []}, scene, graph_dir)
    assert len(images["objects"]) == 1
    assert images["objects"][0]["geometry"]["asset"]["xref"] == 0
    assert not any(r["reason"] == "auxiliary_mask_buffer_not_visible_paint" for r in report["records"])


def test_materialized_vector_mask_buffer_is_not_exported_as_image(tmp_path):
    with _document(b"1 w 10 10 m 30 30 l S") as doc:
        source = tmp_path / "input.pdf"
        doc.save(source)
        shapes = _scene(doc)
    asset = tmp_path / "mask.png"
    Image.new("RGB", (8, 8), "black").save(asset)
    buffer = {"id": "buffer", "type": "image", "bbox": [10, 70, 30, 90], "z": 0,
              "path": "mask.png", "geometry": {"asset": {"xref": 0},
              "source_transform": [20, 0, 0, 20, 10, 70],
              "paint_order_evidence": {"matched_bboxlog_seqno": 0}}}
    result, images, report = reconcile_source_paints(source, shapes, {"objects": [buffer]}, tmp_path)
    assert len(result["objects"]) == len(shapes["objects"])
    assert not images["objects"]
    assert any(r["reason"] in {'auxiliary_mask_buffer_not_visible_paint',
                              'auxiliary_mask_buffer_without_inline_paint'} for r in report["records"])


@pytest.mark.parametrize("content", [
    b"0 g 10 10 80 80 re f",  # A genuine black rectangle is NOT a mask.
    b"q 10 10 80 80 re W n 10 10 80 80 re f Q",  # Same contour is clip AND paint.
    b"q 10 10 20 20 re W n 0 0 100 100 re f Q",  # Active clip supplies genuine fill geometry.
    b"10 10 80 80 re 30 30 40 40 re f*",  # Preserve compound winding/hole geometry.
])
def test_genuine_native_fills_and_compound_paths_are_retained(tmp_path, content):
    with _document(content) as doc:
        source = tmp_path / "input.pdf"
        doc.save(source)
        scene = _scene(doc)
    original = deepcopy(scene)
    shapes, images, report = reconcile_source_paints(source, scene, {"objects": []}, tmp_path)
    assert scene == original  # No manual mutation of extraction/Scene contracts.
    assert [o["type"] for o in shapes["objects"]] == [o["type"] for o in scene["objects"]]
    assert not images["objects"]
    assert not report["records"]


def test_verified_vector_outside_active_clip_is_removed(tmp_path):
    with _document(b"q 200 200 10 10 re W n 10 10 20 20 re f Q") as doc:
        source = tmp_path / "input.pdf"
        doc.save(source)
        scene = _scene(doc)
    shapes, _, report = reconcile_source_paints(source, scene, {"objects": []}, tmp_path)
    assert not shapes["objects"]
    assert any(r["reason"] == "outside_active_pdf_clip" for r in report["records"])


def test_isolated_layer_retains_nested_definitions_and_excludes_siblings(tmp_path):
    root = etree.fromstring(b'''<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60">
      <g transform="translate(10 10)">
        <defs><clipPath id="nested"><rect width="10" height="15"/></clipPath></defs>
        <rect width="80" height="60" fill="blue"/>
        <g clip-path="url(#nested)"><rect id="target" width="80" height="60" fill="red"/></g>
      </g></svg>''')
    leaf = root.xpath('//*[@id="target"]')[0]
    path = tmp_path / "paint.png"
    assert render_svg(isolated_svg(root, leaf), path, 80, 60) == [10, 10, 20, 25]
    with Image.open(path) as image:
        assert image.getpixel((20, 20)) == (255, 0, 0, 255)


def test_empty_isolated_paint_does_not_leave_an_asset(tmp_path):
    data = b'''<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60">
      <defs><clipPath id="clip"><rect x="100" y="100" width="10" height="10"/></clipPath></defs>
      <g clip-path="url(#clip)"><rect width="80" height="60"/></g></svg>'''
    path = tmp_path / "empty.png"
    assert render_svg(data, path, 80, 60) is None
    assert not path.exists()


def test_missing_optional_renderer_retains_native_objects(tmp_path, monkeypatch):
    import pdf2pptx_harness.recovery.source_paint as source_paint
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        image = Image.new("RGB", (8, 8), "red")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        page.insert_image(fitz.Rect(10, 10, 30, 30), stream=buffer.getvalue())
        source = tmp_path / "input.pdf"
        doc.save(source)
    def unavailable(*args, **kwargs):
        raise OSError("Optional librsvg unavailable")
    monkeypatch.setattr(source_paint, "render_svg", unavailable)
    _, _, report = reconcile_source_paints(source, {"objects": []}, {"objects": []}, tmp_path)
    assert report["warnings"][0]["reason"] == "source_paint_fallback_failed"
    assert report["rolled_back"] and report["changed_count"] == 0


def test_native_pdf_image_fallback_preserves_alpha_not_siblings(tmp_path):
    image = Image.new("RGBA", (16, 16), (255, 0, 0, 128))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.draw_rect(fitz.Rect(0, 0, 100, 100), fill=(0, 1, 0))
        xref = page.insert_image(fitz.Rect(10, 20, 30, 40), stream=buffer.getvalue())
        page.insert_text((12, 32), "Sibling", fontsize=5)
        streams = {x: doc.xref_stream(x) for x in page.get_contents()}
        renderer = PdfPaintRenderer(doc)
        try:
            path = tmp_path / "image.png"
            bbox = renderer.render("image", xref, path, [10, 20, 30, 40])
            assert bbox == [10, 20, 30, 40]
            with Image.open(path) as result:
                r, g, b, a = result.getpixel((60, 60))
                assert r >= 250 and g < 3 and b < 3 and 110 < a < 140
            assert streams == {x: doc.xref_stream(x) for x in page.get_contents()}
        finally:
            renderer.close()


def test_native_pdf_context_restores_image_when_svg_is_empty(tmp_path, monkeypatch):
    import pdf2pptx_harness.recovery.source_paint as source_paint
    image = Image.new("RGBA", (8, 8), (0, 0, 255, 128))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(fitz.Rect(10, 20, 30, 40), stream=buffer.getvalue())
        source = tmp_path / "source.pdf"
        doc.save(source)
        bboxlog = page.get_bboxlog()
    graph_dir = tmp_path / "graph"
    graph = extract_page_graph(source, graph_dir)
    _assign_image_z_from_bboxlog(graph, bboxlog)
    scene = geometry_graph_to_scene(graph)[0]
    _prepare_render_scene(scene)
    monkeypatch.setattr(source_paint, "render_svg", lambda *args, **kwargs: None)
    identifier = scene["objects"][0]["id"]
    _, images, _ = reconcile_source_paints(source, {"objects": []}, scene, graph_dir,
        {"records": [{"object_id": identifier, "reason": "empty_clip_intersection"}]})
    assert len(images["objects"]) == 1
    assert images["objects"][0]["provenance"]["paint_engine"] == "native_pdf"


def _masked_document(mask_type='Alpha', gray=0, mask_width=100):
    """Inline nested ExtGState soft mask; black means opaque ONLY for Alpha."""
    doc = _document(b'0 g 0 0 100 100 re f /Body Do')
    mask = doc.get_new_xref()
    doc.update_object(mask, '<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] '
                      '/Group << /S /Transparency /CS /DeviceGray >> /Resources << >> >>')
    doc.update_stream(mask, f'{gray} g 0 0 {mask_width} 100 re f'.encode())
    body = doc.get_new_xref()
    doc.update_object(body, f'<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] '
                      f'/Resources << /ExtGState << /Opacity << /Type /ExtGState '
                      f'/SMask << /S /{mask_type} /G {mask} 0 R >> >> >> >> >>')
    doc.update_stream(body, b'/Opacity gs 1 g 10 10 80 80 re f 1 0 0 rg 20 20 20 20 re f')
    doc.xref_set_key(doc[0].xref, 'Resources', f'<< /XObject << /Body {body} 0 R >> >>')
    return doc, mask, body


def test_inline_nested_soft_mask_group_is_protected():
    doc, mask, _ = _masked_document()
    try:
        assert mask in _mask_programs(doc)
    finally:
        doc.close()


@pytest.mark.parametrize('mask_type,gray,visible', [('Alpha', 0, True),
                         ('Luminosity', 1, True), ('Luminosity', 0, False)])
def test_native_masked_path_preserves_alpha_vs_luminosity(tmp_path, mask_type, gray, visible):
    doc, _, body = _masked_document(mask_type, gray)
    try:
        renderer = PdfPaintRenderer(doc)
        path_id = next(r.path.path_id for r in renderer.inventory.records.values()
                       if r.path.stream_xref == body)
        original = {x: doc.xref_stream(x) for x in renderer.inventory.parses}
        try:
            path = tmp_path/'white.png'
            box = renderer.render('path', path_id, path, [10, 10, 90, 90])
            assert bool(box) == visible
            if visible:
                with Image.open(path) as im:
                    assert im.getpixel((120, 120)) == (255, 255, 255, 255)
            assert original == {x: doc.xref_stream(x) for x in renderer.inventory.parses}
        finally:
            renderer.close()
    finally:
        doc.close()


def test_masked_vectors_use_native_pdf_not_svg_luminance(tmp_path, monkeypatch):
    import pdf2pptx_harness.recovery.source_paint as source_paint
    doc, _, _ = _masked_document()
    try:
        source = tmp_path/'masked.pdf'
        doc.save(source)
        shapes = _scene(doc)
    finally:
        doc.close()
    def broken_svg(*args, **kwargs):
        raise AssertionError('Native path identity should avoid SVG mask interpretation')
    monkeypatch.setattr(source_paint, 'render_svg', broken_svg)
    fixed, _, report = reconcile_source_paints(source, shapes, {'objects': []}, tmp_path)
    assert len(fixed['objects']) == len(shapes['objects'])
    assert all(o['type'] != 'image' for o in fixed['objects'])
    assert sum(r['reason']=='masked_vector_equivalent_native_retained' for r in report['records']) == 2
    assert report['changed_count'] == 0
    assert all(r.get('visible') is not False for r in report['records'])


def test_partial_alpha_mask_is_not_mistaken_for_an_equivalent_native_vector(tmp_path):
    doc, _, _ = _masked_document(mask_width=50)
    try:
        source = tmp_path/'partial.pdf'
        doc.save(source)
        shapes = _scene(doc)
    finally:
        doc.close()
    fixed, _, report = reconcile_source_paints(source, shapes, {'objects': []}, tmp_path)
    fallback = [o for o in fixed['objects'] if o.get('provenance', {}).get('paint_engine') == 'native_pdf']
    assert len(fallback) == 1  # White rectangle is clipped, red one lies inside.
    assert fallback[0]['bbox'][2] <= 50


def test_mask_geometry_cannot_supply_black_style_for_gray_body_paint(tmp_path):
    doc, mask, body = _masked_document()
    try:
        # The mask and visible body have identical control points. MuPDF's
        # drawing list exposes the black mask before the actual gray body.
        doc.update_stream(mask, b'0 g 10 10 80 80 re f')
        doc.update_stream(body, b'/Opacity gs .85 g 10 10 80 80 re f')
        source = tmp_path/'style_collision.pdf'
        doc.save(source)
        shapes = _scene(doc)
        target = next(o for o in shapes['objects']
                      if o['provenance']['path_id'].startswith(f'x{body}_'))
        assert target['style']['fill'] == '#000000'
    finally:
        doc.close()
    fixed, _, report = reconcile_source_paints(source, shapes, {'objects': []}, tmp_path)
    result = next(o for o in fixed['objects'] if o['id'] == target['id'])
    assert result['style']['fill'] == '#D9D9D9'
    assert result['type'] != 'image'
    assert result['z'] > target['z']
    assert any(r['reason'] == 'mask_program_style_collision' for r in report['records'])


def test_empty_svg_masked_vector_retains_original_without_visibility_proof(tmp_path, monkeypatch):
    import pdf2pptx_harness.recovery.source_paint as source_paint
    doc, _, _ = _masked_document()
    try:
        source = tmp_path/'masked.pdf'
        doc.save(source)
        shapes = _scene(doc)
    finally:
        doc.close()
    original = deepcopy(shapes)
    # Missing stable path identities emulates an unsupported isolation context.
    for obj in shapes['objects']:
        obj['provenance'].pop('path_id', None)
    monkeypatch.setattr(source_paint, 'render_svg', lambda *a, **k: None)
    fixed, _, report = reconcile_source_paints(source, shapes, {'objects': []}, tmp_path)
    assert [o['id'] for o in fixed['objects']] == [o['id'] for o in original['objects']]
    assert not any(r.get('visible') is False for r in report['records'])
    assert any(w['reason'] == 'empty_source_paint_unconfirmed' for w in report['warnings'])


def test_empty_native_image_context_keeps_original_asset(tmp_path, monkeypatch):
    import pdf2pptx_harness.recovery.source_paint as source_paint
    buffer = io.BytesIO()
    Image.new('RGBA', (8, 8), (255, 0, 0, 128)).save(buffer, format='PNG')
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(fitz.Rect(10, 20, 30, 40), stream=buffer.getvalue())
        source = tmp_path/'input.pdf'
        doc.save(source)
        log = page.get_bboxlog()
    graph = extract_page_graph(source, tmp_path)
    _assign_image_z_from_bboxlog(graph, log)
    scene = geometry_graph_to_scene(graph)[0]
    _prepare_render_scene(scene)
    monkeypatch.setattr(source_paint.PdfPaintRenderer, 'render', lambda *a, **k: None)
    _, fixed, report = reconcile_source_paints(source, {'objects': []}, scene, tmp_path)
    assert len(fixed['objects']) == 1
    assert fixed['objects'][0]['path'] == scene['objects'][0]['path']
    assert any(w['reason'] == 'empty_source_paint_unconfirmed' for w in report['warnings'])


def test_verified_off_page_image_is_removed_without_using_empty_render_as_proof(tmp_path):
    data = io.BytesIO()
    Image.new('RGB', (8, 8), 'red').save(data, format='PNG')
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(fitz.Rect(10, 120, 30, 140), stream=data.getvalue())
        source = tmp_path/'off_page.pdf'
        doc.save(source)
        bboxlog = page.get_bboxlog()
    graph_dir = tmp_path/'graph'
    graph = extract_page_graph(source, graph_dir)
    _assign_image_z_from_bboxlog(graph, bboxlog)
    images = geometry_graph_to_scene(graph)[0]
    _prepare_render_scene(images)
    assert images['objects']
    _, fixed, report = reconcile_source_paints(source, {'objects': []}, images, graph_dir)
    assert fixed['objects'] == []
    assert any(r['reason'] == 'outside_source_page' for r in report['records'])


def test_real_native_zero_alpha_over_verified_full_image_placement_is_proof(tmp_path):
    data = io.BytesIO()
    Image.new('RGB', (8, 8), 'red').save(data, format='PNG')
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(fitz.Rect(10, 20, 30, 40), stream=data.getvalue())
        xref = page.get_contents()[0]
        doc.update_stream(xref, b'q 60 60 20 20 re W n\n' + doc.xref_stream(xref) + b'\nQ')
        source = tmp_path/'clipped.pdf'
        doc.save(source)
        bboxlog = page.get_bboxlog()
        info = page.get_image_info(xrefs=True)[0]
        renderer = PdfPaintRenderer(doc)
        try:
            assert renderer.render('image', info['xref'], tmp_path/'empty.png', info['bbox']) is None
            assert renderer.proves_empty_image(info['xref'], info['bbox'])
            assert not renderer.proves_empty_image(info['xref'], [10, 20, 20, 30])
        finally:
            renderer.close()
    graph_dir = tmp_path/'graph'
    graph = extract_page_graph(source, graph_dir)
    _assign_image_z_from_bboxlog(graph, bboxlog)
    images = geometry_graph_to_scene(graph)[0]
    _prepare_render_scene(images)
    from pdf2pptx_harness.recovery.image_clip_restore import restore_rectangular_image_clips
    images, clip_report = restore_rectangular_image_clips(source, images)
    _, fixed, report = reconcile_source_paints(source, {'objects': []}, images, graph_dir,
                                              image_clip_report=clip_report)
    assert fixed['objects'] == []
    assert any(r['reason'] == 'native_pdf_empty_image_confirmed' for r in report['records'])


def test_auxiliary_buffer_cannot_use_svg_geometry_to_cover_real_image(tmp_path):
    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), 'red').save(buffer, format='PNG')
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_image(fitz.Rect(10, 20, 30, 40), stream=buffer.getvalue())
        source = tmp_path/'input.pdf'
        doc.save(source)
    Image.new('RGB', (8, 8), 'gray').save(tmp_path/'buffer.png')
    phantom = {'id': 'buffer', 'type': 'image', 'bbox': [10, 20, 30, 40], 'z': 2000000,
               'path': 'buffer.png', 'geometry': {'asset': {'xref': 0},
               'source_transform': [20, 0, 0, 20, 10, 20]}}
    _, fixed, report = reconcile_source_paints(source, {'objects': []}, {'objects': [phantom]}, tmp_path)
    assert not any(o['id'] == 'buffer' for o in fixed['objects'])
    assert any(r['reason'] == 'auxiliary_mask_buffer_without_inline_paint' for r in report['records'])
