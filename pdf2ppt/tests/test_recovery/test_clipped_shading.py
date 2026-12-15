"""Explicit PDF shading and disconnected-stroke regressions."""
import fitz
import pytest

from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.recovery.pdf_gradient import extract_clipped_shadings
from pdf2pptx_harness.recovery.service import _match_source_drawing, _style_from_element


def shading_pdf(content):
    document = fitz.open()
    page = document.new_page(width=100, height=100)
    function = document.get_new_xref()
    document.update_object(function, '<< /FunctionType 2 /Domain [0 1] '
                           '/C0 [1 0 0] /C1 [0 0 1] /N 1 >>')
    shading = document.get_new_xref()
    document.update_object(shading, f'<< /ShadingType 2 /ColorSpace /DeviceRGB '
                           f'/Coords [0 0 100 0] /Function {function} 0 R /Extend [true true] >>')
    resources = int(document.xref_get_key(page.xref, 'Resources')[1].split()[0])
    document.xref_set_key(resources, 'Shading', f'<< /S1 {shading} 0 R >>')
    stream = document.get_new_xref()
    document.update_object(stream, '<< >>')
    document.update_stream(stream, content)
    page.set_contents(stream)
    return document


def test_clip_state_restored_by_q_and_preserved_by_extgstate():
    parsed = pdf_core.parse_stream(
        b'0 0 100 100 re W n q 10 10 20 20 re W* n /G1 gs /S1 sh Q /S1 sh', 7)
    assert len(parsed.shading_paints[0].graphics_state.clip_path_ids) == 2
    assert len(parsed.shading_paints[1].graphics_state.clip_path_ids) == 1
    assert all(p.drawing_type == 'clip' for p in parsed.paths)
    assert parsed.shadings == [(p.start, p.end) for p in parsed.shading_paints]


def test_explicit_shading_keeps_holes_transform_and_paint_order():
    with shading_pdf(b'q 10 10 80 80 re 30 30 40 40 re W* n '
                     b'0 1 -1 0 100 0 cm /S1 sh Q 0 0 1 1 re f') as document:
        inventory = pdf_core.collect_inventory(document)
        records = extract_clipped_shadings(document, inventory)
        assert len(records) == 1
        record = records[0]
        assert record['status'] == 'applied'
        assert record['even_odd'] and record['svg_path'].count('M') == 2
        assert record['paint_seqno'] == 0
        gradient = record['gradient']
        assert gradient['position_plane_page'] == pytest.approx([0, -1/80, 90/80])
        assert gradient['stops'][0]['color'] == '#E6001A'
        assert len(inventory.records) == 2  # No artificial visible extraction path.


@pytest.mark.parametrize('content,reason', [
    (b'/S1 sh', 'no recoverable path clip'),
    (b'0 0 20 20 re W n 10 10 80 80 re W n /S1 sh', 'partial ancestor'),
    (b'-10 -10 80 80 re W n /S1 sh', 'partial page'),
])
def test_unresolved_clips_are_reported_not_silently_expanded(content, reason):
    with shading_pdf(content) as document:
        record = extract_clipped_shadings(document, pdf_core.collect_inventory(document))[0]
    assert record['status'] == 'unsupported' and reason in record['reason']


def test_repeated_sh_paints_keep_distinct_occurrences():
    with shading_pdf(b'10 10 80 80 re W n /S1 sh /S1 sh') as document:
        records = extract_clipped_shadings(document, pdf_core.collect_inventory(document))
    assert len({r['id'] for r in records}) == 2
    assert [r['paint_seqno'] for r in records] == [0, 1]


def test_form_shading_inherits_caller_clip_and_transforms():
    with shading_pdf(b'q 1 0 0 1 5 5 cm 5 5 60 60 re W n /Fm Do Q') as document:
        page = document[0]
        resources = int(document.xref_get_key(page.xref, 'Resources')[1].split()[0])
        form = document.get_new_xref()
        document.update_object(form, '<< /Type /XObject /Subtype /Form /BBox [0 0 90 90] >>')
        document.update_stream(form, b'20 20 20 20 re W n /S1 sh')
        document.xref_set_key(resources, 'XObject', f'<< /Fm {form} 0 R >>')
        records = extract_clipped_shadings(document, pdf_core.collect_inventory(document))
        assert len(records) == 1
        record = records[0]
        assert record['status'] == 'applied'
        assert len(record['clip_path_ids']) == 2
        assert record['bbox'] == pytest.approx([25, 55, 45, 75])


def test_shading_bbox_cannot_silently_expand_paint():
    with shading_pdf(b'10 10 80 80 re W n /S1 sh') as document:
        shading = pdf_core.resource_references(document, document[0].xref, 'Shading')['S1']
        document.xref_set_key(shading, 'BBox', '[20 20 30 30]')
        record = extract_clipped_shadings(document, pdf_core.collect_inventory(document))[0]
    assert record['status'] == 'unsupported' and 'Shading BBox' in record['reason']


def test_multisubpath_style_match_uses_all_line_endpoints():
    # A library-reported rect omitted the start of the second subpath.
    drawing = {'type': 's', 'seqno': 3, 'rect': fitz.Rect(10, 10, 50, 20),
               'items': [('l', fitz.Point(10, 10), fitz.Point(50, 20)),
                         ('l', fitz.Point(5, 40), fitz.Point(50, 20))],
               'color': (0.3, 0.6, 0.2), 'width': 0.5, 'dashes': '[2 1] 0',
               'stroke_opacity': 1.0}
    element = {'drawing_type': 's', 'instances': []}
    match, audit = _match_source_drawing(element, {'bbox': [5, 10, 50, 40]}, [drawing])
    assert match is drawing and audit['bbox_source'] == 'line_endpoints'
    style = _style_from_element(element, match)
    assert style['stroke'] == [0.3, 0.6, 0.2] and style['stroke_opacity'] == 1
    assert style['dashes'] == '[2 1] 0'
    match, audit = _match_source_drawing(element, {'bbox': [0, 0, 80, 80]}, [drawing])
    assert match is None  # No tolerance relaxation for unrelated geometry.
