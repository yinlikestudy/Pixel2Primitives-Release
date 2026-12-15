"""Verify the actual semantic rasterizer, not just SVG style attributes."""
from copy import deepcopy
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from semantic_pipeline.scene_render import _pdf_dash, _style, render_selected


def stroke_object(path=None):
    return {'id': 'line', 'type': 'connector', 'bbox': [10, 10, 90, 10],
            'geometry': {'exact_path': {'commands': path or [
                {'op': 'M', 'p': [10, 10]}, {'op': 'L', 'p': [90, 10]}]}},
            'canonical_style': {'stroke': {'rgb': '#000000', 'alpha': 1, 'width': 1, 'line_cap': 0},
                                'source_style': {'dashes': '[5 4] 2'}},
            'style': {'color': '#000000', 'width_pt': 1, 'dash': 'DASH'}}


def render(obj):
    scene = {'canvas': {'view_box': [0, 0, 100, 100]}, 'objects': [obj]}
    return np.array(render_selected(scene, Path('/tmp/unused-scene.json'), [obj['id']], (400, 400)))


def test_native_connector_dash_not_lost_with_canonical_stroke():
    obj = stroke_object()
    assert _style(obj)[-1] == 'DASH'
    before = deepcopy(obj)
    rgba = render(obj)
    assert rgba[40, 44, 3] > 200  # t=1 is in first dash after phase=2.
    assert rgba[40, 60, 3] == 0   # t=5 is in its gap.
    assert rgba[40, 76, 3] > 200  # t=9 is in next dash.
    assert obj == before


def test_dashes_reset_at_disconnected_subpaths():
    obj = stroke_object([{'op': 'M', 'p': [10, 10]}, {'op': 'L', 'p': [90, 10]},
                         {'op': 'M', 'p': [10, 30]}, {'op': 'L', 'p': [90, 30]}])
    obj['bbox'] = [10, 10, 90, 30]
    rgba = render(obj)
    np.testing.assert_array_equal(rgba[40, 45:350, 3], rgba[120, 45:350, 3])


def test_closed_curved_frame_keeps_fill_and_dash_gaps():
    obj = {'id': 'frame', 'type': 'preset_shape', 'preset': 'ROUNDED_RECTANGLE',
           'bbox': [10, 10, 90, 90],
           'style': {'fill': '#00FF00', 'fill_alpha': 1,
                     'line': {'color': '#000000', 'width_pt': 1, 'alpha': 1, 'dash': 'DASH'}},
           'canonical_style': {'source_style': {'dashes': '[5 4] 0'}}}
    rgba = render(obj)
    assert tuple(rgba[200, 200, :3]) == (0, 255, 0)
    row = rgba[39, 110:330]
    assert np.count_nonzero(row[:, 3] == 0) > 20
    assert np.count_nonzero(row[:, 3] > 128) > 20


@pytest.mark.parametrize('use_plane', [True, False])
def test_rebased_gradient_uses_local_stop_positions_and_alpha_once(use_plane):
    gradient = {'type': 'linear_gradient', 'start_page': [0, 0], 'end_page': [100, 0],
                'position_plane_page': [1/20, 0, -2], 'alpha': .5,
                'source': {'projected_t_range': [.4, .6]},
                'stops': [{'position': 0, 'color': '#FF0000', 'alpha': .5},
                          {'position': 1, 'color': '#0000FF', 'alpha': .5}]}
    if not use_plane:
        del gradient['position_plane_page']
    obj = {'id': 'gradient', 'type': 'preset_shape', 'preset': 'RECTANGLE',
           'bbox': [40, 20, 60, 80], 'style': {'gradient': gradient}}
    rgba = render(obj)
    assert rgba[100, 164, 0] > 230 and rgba[100, 164, 2] < 25
    assert rgba[100, 234, 2] > 225 and rgba[100, 234, 0] < 30
    assert 120 <= rgba[100, 200, 3] <= 130  # .5, not .5 squared


def test_odd_dash_array_phase_and_empty_solid_are_retained():
    obj = stroke_object()
    obj['canonical_style']['source_style']['dashes'] = '[2 1 3] 1.25'
    assert _pdf_dash(obj, 1, 'DASH') == '[2 1 3] 1.25'
    obj['canonical_style']['source_style']['dashes'] = '[] 0'
    assert _pdf_dash(obj, 1, 'DASH') is None
