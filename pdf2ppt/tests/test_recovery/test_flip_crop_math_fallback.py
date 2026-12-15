from pathlib import Path
from unittest.mock import patch

import fitz
import pytest

from pdf2pptx_harness.recovery.image_clip_restore import restore_rectangular_image_clips
from pdf2pptx_harness.recovery.native_text import rasterize_unreliable_text_spans


@pytest.mark.parametrize('horizontal,vertical', [(False, True), (True, False), (True, True)])
def test_reflection_swaps_crop_sides(tmp_path, horizontal, vertical):
    pdf = tmp_path/'input.pdf'
    with fitz.open() as doc:
        doc.new_page(width=100, height=100)
        doc.save(pdf)
    matrix = [-40 if horizontal else 40, 0, 0, -40 if vertical else 40,
              50 if horizontal else 10, 50 if vertical else 10]
    scene = {'objects': [{'id': 'img', 'type': 'image', 'bbox': [10, 10, 50, 50],
                          'geometry': {'source_transform': matrix}}]}
    placement = dict(full_bbox=[10, 10, 50, 50], transform=matrix,
                     unit_transform=matrix, clip_ids=['clip'],
                     clip_rectangles=[[14, 18, 38, 46]], unsupported_clip_ids=[])
    with patch('pdf2pptx_harness.recovery.image_clip_restore._svg_placements',
               return_value=([placement], [])):
        restored, report = restore_rectangular_image_clips(pdf, scene)
    image = restored['objects'][0]
    assert report['transformed_image_count'] == 1
    assert image['bbox'] == [14, 18, 38, 46]
    assert image['flip_horizontal'] == horizontal
    assert image['flip_vertical'] == vertical
    assert image['crop']['left'] == pytest.approx(.3 if horizontal else .1)
    assert image['crop']['top'] == pytest.approx(.1 if vertical else .2)


def test_equivalent_ambiguous_placements_restore_same_flip_and_crop(tmp_path):
    pdf = tmp_path/'input.pdf'
    with fitz.open() as doc:
        doc.new_page(width=100, height=100)
        doc.save(pdf)
    matrix = [40, 0, 0, -40, 10, 50]
    scene = {'objects': [
        {'id': f'img-{index}', 'type': 'image', 'bbox': [10, 10, 50, 50],
         'geometry': {'source_transform': matrix}}
        for index in range(2)
    ]}
    placement = dict(full_bbox=[10, 10, 50, 50], transform=matrix,
                     unit_transform=matrix, clip_ids=['clip'],
                     clip_rectangles=[[14, 18, 38, 46]], unsupported_clip_ids=[])
    with patch('pdf2pptx_harness.recovery.image_clip_restore._svg_placements',
               return_value=([placement, dict(placement)], [])):
        restored, report = restore_rectangular_image_clips(pdf, scene)
    assert report['matched_image_count'] == 2
    assert report['transformed_image_count'] == 2
    for image, record in zip(restored['objects'], report['records']):
        assert image['bbox'] == [14, 18, 38, 46]
        assert image['flip_vertical'] is True
        assert image['crop']['top'] == pytest.approx(.1)
        assert record['match_resolution'] == 'equivalent_ambiguous_svg_placement_match'


def test_math_punctuation_without_audit_error_is_preserved(tmp_path):
    pdf = tmp_path/'input.pdf'
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=50)
        page.insert_text((10, 20), 'L2', fontsize=12)
        doc.save(pdf)
    objects = [{'id': 'formula', 'type': 'text', 'bbox': [10, 7, 30, 23],
                'text': '%&', 'text_style': {'source_pdf_font': 'CambriaMath2'}},
               {'id': 'body', 'type': 'text', 'bbox': [50, 7, 90, 23],
                'text': 'normal', 'text_style': {'source_pdf_font': 'Arial'}}]
    remaining, layers, report = rasterize_unreliable_text_spans(
        pdf, objects, {'glyph_audit': {'unreliable_mapping_records': []}},
        tmp_path/'assets'/'fallback', run_dir=tmp_path)
    assert [o['id'] for o in remaining] == ['body']
    assert report['removed_text_object_count'] == 1
    assert layers[0]['source_text_objects'][0]['text'] == '%&'
    assert (tmp_path/layers[0]['path']).is_file()


def test_zero_width_math_span_does_not_abort_other_fallbacks(tmp_path):
    pdf = tmp_path/'input.pdf'
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=50)
        page.insert_text((10, 20), 'x', fontsize=12)
        doc.save(pdf)
    objects = [
        {'id': 'zero', 'type': 'text', 'text': '!', 'bbox': [30, 7, 30, 23],
         'text_style': {'source_pdf_font': 'CambriaMath3'}},
        {'id': 'valid', 'type': 'text', 'text': 'x', 'bbox': [10, 7, 20, 23],
         'text_style': {'source_pdf_font': 'CambriaMath'}},
    ]
    remaining, layers, report = rasterize_unreliable_text_spans(
        pdf, objects, {}, tmp_path/'assets'/'fallback', run_dir=tmp_path)
    assert [o['id'] for o in remaining] == ['zero']
    assert len(layers) == 1
    assert any(r['status'] == 'degenerate_bbox_retained' for r in report['records'])
