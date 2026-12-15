"""Synthetic PDF semantics regressions, independent of any dataset case."""
from copy import deepcopy
from pathlib import Path
import os
from zipfile import ZipFile

import fitz
import numpy as np
import pytest

from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.extraction.case_data import build_elements
from pdf2pptx_harness.recovery.pdf_gradient import (
    _device_rgb, _evaluate, _function_spec, extract_path_gradients,
)
from pdf2pptx_harness.recovery.service import _dedupe_fill_stroke, _style_from_element, _svg_commands
from pdf2pptx_harness.rendering.render_scene import SceneRenderer
from pdf2pptx_harness.scene.pptx_scene_adapter import geometry_graph_to_scene
from pdf2pptx_harness.orchestration.render_validation import render_pptx


def pdf(content, *, color_space=None, c0='0 0 0 0', c1='1 0 0 0'):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    if color_space:
        fn = doc.get_new_xref()
        doc.update_object(fn, f'<< /FunctionType 2 /Domain [0 1] /C0 [{c0}] /C1 [{c1}] /N 1 >>')
        pattern = doc.get_new_xref()
        doc.update_object(pattern, f'<< /Type /Pattern /PatternType 2 /Shading << /ShadingType 2 '
                          f'/ColorSpace /{color_space} /Coords [0 0 100 0] /Function {fn} 0 R /Extend [true true] >> >>')
        resources = int(doc.xref_get_key(page.xref, 'Resources')[1].split()[0])
        doc.xref_set_key(resources, 'Pattern', f'<< /P1 {pattern} 0 R >>')
    stream = doc.get_new_xref()
    doc.update_object(stream, '<< >>')
    doc.update_stream(stream, content)
    page.set_contents(stream)
    return doc


@pytest.mark.parametrize('operator', ['s', 'b', 'b*'])
def test_implicit_close_normalizes_only_geometry_not_source_address(operator):
    raw = f'0 0 m 10 0 l 10 10 l {operator}'.encode()
    p = pdf_core.parse_stream(raw, 17).paths[0]
    assert pdf_core.svg_path(p.commands, pdf_core.Matrix()).endswith('Z')
    assert p.topology == ('m', 'l', 'l')
    assert p.raw_content == raw and p.start == 0 and p.end == len(raw)


@pytest.mark.parametrize('operator', ['S', 'B', 'B*', 'f', 'f*', 'F', 'n'])
def test_open_strokes_and_fill_only_do_not_gain_stroked_closure(operator):
    p = pdf_core.parse_stream(f'0 0 m 10 0 l 10 10 l {operator}'.encode(), 17).paths[0]
    assert not pdf_core.svg_path(p.commands, pdf_core.Matrix()).endswith('Z')


def test_closure_respects_current_subpath_and_post_close_bezier_origin():
    p = pdf_core.parse_stream(b'0 0 m 10 0 l 10 10 l h 20 20 m 30 20 l S', 1).paths[0]
    assert pdf_core.svg_path(p.commands, pdf_core.Matrix()).count('Z') == 1
    p = pdf_core.parse_stream(b'0 0 m 10 0 l 10 10 l h 20 20 30 30 v S', 1).paths[0]
    assert 'Z C 0 0 20 20 30 30' in pdf_core.svg_path(p.commands, pdf_core.Matrix())
    with pdf(b'0 0 m 10 0 l 10 10 l s') as doc:
        e = build_elements(doc)['elements'][0]
        assert e['closed_subpaths'] == 1 and e['operator_sequence'] == ['m', 'l', 'l']


def scene_from_doc(doc):
    elements = build_elements(doc)['elements']
    nodes = []
    for e in elements:
        nodes.append({'id': e['element_id'], 'kind': 'path', 'z': e['display_number'],
                      'geometry': _svg_commands(e['instances'][0]['svg_path']),
                      'style': _style_from_element(e)})
    return geometry_graph_to_scene({'page': {'bbox_pt': [0, 0, 100, 100]}, 'nodes': nodes})[0]


def test_multisubpath_flag_does_not_close_last_open_subpath():
    with pdf(b'0 0 10 10 re 20 20 m 30 20 l S') as doc:
        scene = scene_from_doc(doc)
    commands = scene['objects'][0]['geometry']['exact_path']['commands']
    assert sum(c['op'] == 'Z' for c in commands) == 1
    assert commands[-1]['op'] == 'L'


@pytest.mark.parametrize('paint', ['f', 'f*'])
def test_single_subpath_bridged_hole_does_not_become_solid_rectangle(paint):
    # Opposite-winding inner ring linked to outer ring by a doubled bridge.
    # A boundary-distance-only fitter sees both contours as the same rectangle.
    content = ('10 10 m 90 10 l 90 90 l 10 90 l 10 10 l '
               '10.3 10.3 l 10.3 89.7 l 89.7 89.7 l 89.7 10.3 l '
               f'10.3 10.3 l 10 10 l {paint}').encode()
    with pdf(content) as doc:
        obj = scene_from_doc(doc)['objects'][0]
    assert obj['type'] == 'freeform'
    assert not obj['fit_metrics']['candidate_metrics']['preset_topology']['accepted']


def test_real_solid_rectangle_still_uses_native_preset():
    with pdf(b'10 10 80 80 re f') as doc:
        obj = scene_from_doc(doc)['objects'][0]
    assert obj['type'] == 'preset_shape' and obj['preset'] == 'RECTANGLE'


@pytest.mark.parametrize('paint', ['f', 'f*', 'F'])
@pytest.mark.parametrize('path,preset', [
    ('30 50 m 50 15 l 70 50 l 50 85 l', 'DIAMOND'),
    ('10 20 m 70 20 l 70 80 l 10 80 l', 'RECTANGLE'),
    ('50 15 m 80 85 l 20 85 l', 'TRIANGLE'),
])
def test_fill_only_implicit_closure_matches_explicit_preset(paint, path, preset):
    with pdf(f'0.3 0.6 0.2 rg {path} {paint}'.encode()) as doc:
        obj = scene_from_doc(doc)['objects'][0]
    with pdf(f'0.3 0.6 0.2 rg {path} h {paint}'.encode()) as doc:
        explicit = scene_from_doc(doc)['objects'][0]
    assert obj['type'] == 'preset_shape' and obj['preset'] == preset
    assert obj['bbox'] == explicit['bbox'] and obj['style'] == explicit['style']
    # The original path, unlike the recognition copy, still has no Z.
    assert obj['geometry']['exact_path']['commands'][-1]['op'] == 'L'
    assert obj['geometry']['exact_path']['closed_subpaths'] == [False]
    assert obj['fit_metrics']['candidate_metrics']['fill_closure']['source_geometry_unchanged']


@pytest.mark.parametrize('paint', ['S', 'B', 'B*'])
def test_open_diamond_stroke_is_not_closed_by_fill_recognition(paint):
    with pdf(f'0.3 0.6 0.2 rg 0 0 0 RG 1 w '
             f'30 50 m 50 15 l 70 50 l 50 85 l {paint}'.encode()) as doc:
        obj = scene_from_doc(doc)['objects'][0]
    assert obj['type'] == 'freeform'
    assert obj['geometry']['exact_path']['commands'][-1]['op'] == 'L'
    assert 'fill_closure' not in obj['fit_metrics']['candidate_metrics']


def test_multiple_fill_subpaths_remain_exact_freeform():
    with pdf(b'10 10 m 90 10 l 90 90 l 10 90 l '
             b'20 20 m 80 20 l 80 80 l 20 80 l f*') as doc:
        obj = scene_from_doc(doc)['objects'][0]
    assert obj['type'] == 'freeform'
    assert obj['geometry']['exact_path']['closed_subpaths'] == [False, False]


def test_gradient_fill_implicit_closure_uses_native_diamond():
    gradient = {'type': 'linear_gradient', 'angle_deg': 0,
                'stops': [{'position': 0, 'color': '#FF0000'},
                          {'position': 1, 'color': '#0000FF'}]}
    scene, _ = geometry_graph_to_scene({
        'page': {'bbox_pt': [0, 0, 100, 100]},
        'nodes': [{'id': 'gradient-diamond', 'kind': 'path',
                   'geometry': _svg_commands('M 30 50 L 50 15 L 70 50 L 50 85'),
                   'style': {'paint': 'f', 'fill': None, 'stroke': None, 'gradient': gradient}}],
    })
    obj = scene['objects'][0]
    assert obj['preset'] == 'DIAMOND' and obj['style']['gradient'] == gradient
    assert obj['geometry']['exact_path']['commands'][-1]['op'] == 'L'


def test_implicit_diamond_is_trusted_and_not_sent_to_residual_vlm(tmp_path, monkeypatch):
    workspace = Path(__file__).resolve().parents[3]
    if not (workspace/'experiments/trusted_ppt_grouping.py').is_file():
        pytest.skip('optional semantic consumer is not installed')
    monkeypatch.syspath_prepend(str(workspace/'semantic_pipeline'))
    monkeypatch.syspath_prepend(str(workspace/'experiments'))
    from trusted_ppt_grouping import build_trusted, ppt_inventory
    from trusted_ppt_review import residual_units
    with pdf(b'0.3 0.6 0.2 rg 30 50 m 50 15 l 70 50 l 50 85 l f*') as doc:
        scene = scene_from_doc(doc)
    SceneRenderer(scene, tmp_path/'scene.json').render(tmp_path/'diamond.pptx')
    records, groups = ppt_inventory(tmp_path/'diamond.pptx')
    _, inventory, _ = build_trusted(scene, records, groups)
    assert len(inventory['instances']) == 1
    assert inventory['instances'][0]['category'] == 'shape'
    assert inventory['instances'][0]['subtype'] == 'diamond'
    assert residual_units(inventory) == []


@pytest.mark.skipif(os.environ.get('PDF2PPTX_TEST_LO') != '1', reason='opt-in LibreOffice roundtrip')
def test_hollow_border_preserves_background_pixels(tmp_path):
    with pdf(b'0.8 0.85 0.9 rg 10 10 80 80 re f '
             b'0.1 0.2 0.3 rg 10 10 m 90 10 l 90 90 l 10 90 l 10 10 l '
             b'10.3 10.3 l 10.3 89.7 l 89.7 89.7 l 89.7 10.3 l '
             b'10.3 10.3 l 10 10 l f') as source:
        scene = scene_from_doc(source)
        expected = list(source[0].get_pixmap(clip=fitz.Rect(40,40,41,41)).samples[:3])
    SceneRenderer(scene,tmp_path/'scene.json').render(tmp_path/'border.pptx')
    output, _ = render_pptx(tmp_path/'border.pptx', tmp_path)
    with fitz.open(output) as doc:
        actual = list(doc[0].get_pixmap(clip=fitz.Rect(40,40,41,41)).samples[:3])
    assert max(abs(a-b) for a,b in zip(expected,actual)) <= 2


def test_fill_stroke_pair_keeps_closure_and_both_sources(tmp_path):
    with pdf(b'1 0 0 rg 10 10 m 40 10 l 30 40 l f '
             b'0 0 0 RG 10 10 m 40 10 l 30 40 l s') as doc:
        scene = scene_from_doc(doc)
    before = deepcopy(scene)
    merged, report = _dedupe_fill_stroke(scene)
    assert scene == before and len(report) == 1 and len(merged['objects']) == 1
    obj = merged['objects'][0]
    assert obj['geometry']['exact_path']['commands'][-1]['op'] == 'Z'
    assert len(obj['source_atom_ids']) == 2
    assert obj['style']['fill'] == '#FF0000'
    SceneRenderer(merged, tmp_path/'scene.json').render(tmp_path/'result.pptx')
    with ZipFile(tmp_path/'result.pptx') as z:
        xml = z.read('ppt/slides/slide1.xml')
    assert b'a:close' in xml or b'prstGeom' in xml


def test_pair_merge_does_not_move_stroke_across_overlapping_object():
    with pdf(b'1 0 0 rg 10 10 m 40 10 l 30 40 l f '
             b'0 0 1 rg 10 10 40 40 re f '
             b'0 0 0 RG 10 10 m 40 10 l 30 40 l s') as doc:
        scene = scene_from_doc(doc)
    merged, report = _dedupe_fill_stroke(scene)
    assert not report and len(merged['objects']) == 3


@pytest.mark.parametrize('space,c0,c1', [
    ('DeviceCMYK','0 0 0 0','0 1 1 0'),
    ('DeviceRGB','1 1 1','1 0 0'),
    ('DeviceGray','1','0'),
])
def test_gradient_component_count_and_real_pdf_color_samples(space, c0, c1):
    with pdf(b'/Pattern cs /P1 scn 0 0 100 100 re f', color_space=space, c0=c0, c1=c1) as doc:
        _, records = extract_path_gradients(doc, pdf_core.collect_inventory(doc))
        assert len(records) == 1 and records[0]['status'] == 'applied'
        grad = records[0]['gradient']
        assert grad['source']['color_space'] == space
        pix = doc[0].get_pixmap(colorspace=fitz.csRGB)
        pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(100, 100, 3)
        stops = grad['stops']
        for x in (10, 35, 70, 90):
            t = (x+.5)/100
            hi = next(i for i,s in enumerate(stops) if s['position'] >= t)
            lo = hi-1
            ratio = (t-stops[lo]['position'])/(stops[hi]['position']-stops[lo]['position'])
            rgb = lambda s: np.array([int(s['color'][i:i+2],16) for i in (1,3,5)])
            predicted = rgb(stops[lo])*(1-ratio)+rgb(stops[hi])*ratio
            assert np.max(abs(predicted-pixels[50,x])) < 5


def test_pattern_coordinates_ignore_path_local_ctm_and_stroke_fill_state():
    content = (b'/Pattern cs /P1 scn q 1 0 0 1 30 0 cm 0 0 20 20 re f Q '
               b'30 30 20 20 re f 30 30 m 50 30 l S')
    with pdf(content, color_space='DeviceCMYK') as doc:
        _, records = extract_path_gradients(doc, pdf_core.collect_inventory(doc))
    assert len(records) == 2 and all(r['status']=='applied' for r in records)
    assert records[0]['gradient']['stops'] == records[1]['gradient']['stops']
    assert records[0]['gradient']['source']['projected_t_range'] == [.3,.5]


def test_gradient_function_preserves_black_component_and_checks_dimensions():
    with pdf(b'', color_space='DeviceCMYK',c0='0 0 0 0',c1='0 0 0 1') as doc:
        fn = next(x for x in range(1,doc.xref_length()) if doc.xref_get_key(x,'FunctionType') == ('int','2'))
        spec = _function_spec(doc,fn)
    assert _evaluate(spec,.5) == [0,0,0,.5]
    assert _device_rgb('/DeviceCMYK',(0,0,0,1)) != _device_rgb('/DeviceCMYK',(0,0,0,0))
    with pytest.raises(ValueError, match='component mismatch'):
        _device_rgb('/DeviceCMYK',(0,0,0))


@pytest.mark.parametrize('bits,raw', [
    (1,b'\x40'), (2,b'\x30'), (4,b'\x0f'), (8,b'\x00\xff'),
    (12,b'\x00\x0f\xff'), (16,b'\x00\x00\xff\xff'),
    (24,b'\x00\x00\x00\xff\xff\xff'),
    (32,b'\x00\x00\x00\x00\xff\xff\xff\xff'),
])
def test_sampled_function_precision_encode_decode_and_range(bits, raw):
    with fitz.open() as doc:
        x = doc.get_new_xref()
        doc.update_object(x, f'<< /FunctionType 0 /Domain [2 4] /Size [2] '
                          f'/BitsPerSample {bits} /Encode [1 0] /Decode [0 2] /Range [0 1] >>')
        doc.update_stream(x,raw)
        spec = _function_spec(doc,x)
    assert _evaluate(spec,2) == [1]
    assert _evaluate(spec,4) == [0]
    assert _evaluate(spec,3.5) == [.5]


def test_sampled_cmyk_pdf_is_supported():
    with pdf(b'/Pattern cs /P1 scn 0 0 100 100 re f', color_space='DeviceCMYK') as doc:
        fn = next(x for x in range(1,doc.xref_length()) if doc.xref_get_key(x,'FunctionType') == ('int','2'))
        doc.update_object(fn, '<< /FunctionType 0 /Domain [0 1] /Size [2] /BitsPerSample 8 '
                          '/Range [0 1 0 1 0 1 0 1] >>')
        doc.update_stream(fn,bytes([0,0,0,0,0,0,0,255]))
        _, records = extract_path_gradients(doc,pdf_core.collect_inventory(doc))
    assert records[0]['status'] == 'applied'
    assert records[0]['gradient']['stops'][0]['color'] == '#FFFFFF'
    assert records[0]['gradient']['stops'][-1]['color'] != '#FFFFFF'


def test_sampled_stitching_reversed_encode_matches_pdf_pixels():
    with pdf(b'/Pattern cs /P1 scn 0 0 100 100 re f', color_space='DeviceCMYK') as doc:
        fn = next(x for x in range(1,doc.xref_length()) if doc.xref_get_key(x,'FunctionType') == ('int','2'))
        child = doc.get_new_xref()
        doc.update_object(child, '<< /FunctionType 0 /Domain [0 1] /Size [2] /BitsPerSample 8 '
                          '/Range [0 1 0 1 0 1 0 1] >>')
        doc.update_stream(child, bytes([0,0,0,0,0,0,0,255]))
        doc.update_object(fn, f'<< /FunctionType 3 /Domain [0 1] /Functions [{child} 0 R] '
                          '/Bounds [] /Encode [1 0] >>')
        _, records = extract_path_gradients(doc, pdf_core.collect_inventory(doc))
        grad = records[0]['gradient']
        stops = grad['stops']
        assert stops[-1]['color'] == '#FFFFFF' and stops[0]['color'] != '#FFFFFF'
        for x in (10, 30, 60, 85):
            t = (x+.5)/100
            hi = next(i for i,s in enumerate(stops) if s['position'] >= t)
            a, b = stops[hi-1], stops[hi]
            weight = (t-a['position'])/(b['position']-a['position'])
            rgb = lambda s: np.array([int(s['color'][i:i+2],16) for i in (1,3,5)])
            predicted = rgb(a)*(1-weight)+rgb(b)*weight
            actual = np.array(list(doc[0].get_pixmap(clip=fitz.Rect(x,50,x+1,51)).samples[:3]))
            assert np.max(abs(predicted-actual)) < 5


def test_gradient_paint_order_follows_nested_form_execution():
    with pdf(b'/Pattern cs /P1 scn 0 0 20 20 re f /F1 Do '
             b'0 0 0 RG 0 0 m 20 20 l S '
             b'/Pattern cs /P1 scn 50 0 20 20 re f', color_space='DeviceRGB',
             c0='1 0 0', c1='0 0 1') as doc:
        resources = int(doc.xref_get_key(doc[0].xref,'Resources')[1].split()[0])
        form = doc.get_new_xref()
        doc.update_object(form, f'<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] '
                          f'/Resources {resources} 0 R >>')
        doc.update_stream(form,b'/Pattern cs /P1 scn 25 0 20 20 re f')
        doc.xref_set_key(resources,'XObject',f'<< /F1 {form} 0 R >>')
        inventory = pdf_core.collect_inventory(doc)
        _, records = extract_path_gradients(doc, inventory)
        ordered = sorted(records,key=lambda r:r['paint_seqno'])
        assert [r['bbox'][0] for r in ordered] == [0,25,50]
        assert [r['paint_seqno'] for r in ordered] == [0,1,3]
        # Missing a parsed paint event must not shift every subsequent fill.
        inventory.shading_events.pop()
        _, unresolved = extract_path_gradients(doc, inventory)
        assert all(r['paint_seqno'] is None for r in unresolved)
