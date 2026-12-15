import fitz
import pytest

from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.recovery.service import _transformed_stroke_style


def test_resolved_opacity_preserves_pen_and_q_stack():
    parsed = pdf_core.parse_stream(
        b'12700 w [2 3] 1 d /Opacity gs q /Pen gs 0 0 m 10 0 l S Q 0 1 m 10 1 l S',
        1, ext_gstates={'Opacity': {}, 'Pen': {'raw_line_width': 5}},
    )
    assert [p.graphics_state.raw_line_width for p in parsed.paths] == [5, 12700]
    assert parsed.paths[1].graphics_state.dash_array == (2, 3)


def test_unresolved_state_remains_conservative():
    p = pdf_core.parse_stream(b'10 w /Unknown gs 0 0 m 10 0 l S', 1,
                              ext_gstates={}).paths[0]
    assert p.graphics_state.raw_line_width is None


@pytest.mark.parametrize('indirect', [False, True])
def test_form_own_resources_without_nested_xobjects(indirect):
    doc = fitz.open()
    page = doc.new_page()
    gs = doc.get_new_xref()
    doc.update_object(gs, '<< /ca 1 >>')
    form = doc.get_new_xref()
    resource = f'{gs} 0 R' if indirect else '<< /ca 1 >>'
    doc.update_object(form, '<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] '
                      f'/Resources << /ExtGState << /Opacity {resource} >> >> >>')
    doc.update_stream(form, b'12700 w /Opacity gs 0.00004 0 0 0.00004 0 0 cm 0 0 m 100000 0 l S')
    stream = doc.get_new_xref()
    doc.update_object(stream, '<< >>')
    doc.update_stream(stream, b'/F Do')
    doc.xref_set_key(page.xref, 'Resources', f'<< /XObject << /F {form} 0 R >> >>')
    doc.xref_set_key(page.xref, 'Contents', f'{stream} 0 R')
    record = next(iter(pdf_core.collect_inventory(doc).records.values()))
    override, audit = _transformed_stroke_style(record.path, record.instances[0].matrix)
    assert audit['status'] == 'applied'
    assert override['width_pt'] == pytest.approx(0.508)


def test_explicit_resource_pen_fields():
    doc = fitz.open()
    page = doc.new_page()
    doc.xref_set_key(page.xref, 'Resources',
                     '<< /ExtGState << /Pen << /LW 3 /LC 1 /LJ 2 /ML 9 /D [[4 2] 1] >> >> >>')
    state = pdf_core.stroke_resources(doc, page.xref)['Pen']
    assert state == dict(raw_line_width=3, line_cap=1, line_join=2,
                         miter_limit=9, dash_array=(4, 2), dash_phase=1)


@pytest.mark.parametrize('size,expected', [(0.65, 1), (12, 12), (4100, 4000)])
def test_export_font_size_bounds(size, expected):
    from pptx import Presentation
    from pdf2pptx_harness.rendering.render_scene import _format_text_frame
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    frame = slide.shapes.add_textbox(0, 0, 1000000, 1000000).text_frame
    _format_text_frame(frame, 'tiny', {'size_pt': size})
    assert frame.paragraphs[0].runs[0].font.size.pt == expected
