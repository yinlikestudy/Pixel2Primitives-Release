from copy import deepcopy
from pathlib import Path
import os
import sys

import pytest
from pptx import Presentation
import fitz

from pdf2pptx_harness.recovery.group_cuboids import group_cuboids
from pdf2pptx_harness.rendering.render_scene import SceneRenderer
from pdf2pptx_harness.orchestration.render_validation import render_pptx


def drawing(name, points, z, closed=False, fill=False):
    commands = [{'op':'M' if i==0 else 'L','p':p} for i,p in enumerate(points)]
    if closed:
        commands.append({'op':'Z'})
    return {'id':name, 'type':'freeform', 'space':'page', 'z':z,
            'bbox':[min(p[0] for p in points),min(p[1] for p in points),max(p[0] for p in points),max(p[1] for p in points)],
            'geometry':{'exact_path':{'commands':commands}},
            'commands':[{'op':c['op'],'points':[c['p']] if 'p' in c else []} for c in commands],
            'style':{'fill':'#ABCDEF' if fill else 'none','fill_alpha':int(fill),
                     'line':{'color':'#123456','width_pt':.5,'alpha':1}}}


def fixture():
    outline=drawing('outline',[[10,20],[20,10],[40,10],[40,30],[30,40],[10,40]],1,True)
    ridge=drawing('ridge',[[10,20],[30,20],[40,10]],2)
    seam=drawing('seam',[[30,20],[30,40]],3)
    return {'canvas':{'view_box':[0,0,100,100],'slide_size_pt':[100,100]},'objects':[outline,ridge,seam]}


def test_complete_wireframe_is_grouped_and_children_unchanged(tmp_path):
    scene=fixture(); before=deepcopy(scene)
    grouped, report=group_cuboids(scene)
    assert scene==before and report['grouped_cuboid_count']==1
    assert grouped['components'][0]['objects']==scene['objects']
    SceneRenderer(grouped,tmp_path/'scene.json').render(tmp_path/'grouped.pptx')
    ppt=Presentation(tmp_path/'grouped.pptx')
    assert len(ppt.slides[0].shapes)==1 and len(ppt.slides[0].shapes[0].shapes)==3


@pytest.mark.parametrize('mutation',['missing_seam','arrow','branch','interleaved','rectangle'])
def test_incomplete_external_arrow_grid_and_paint_interference_are_not_grouped(mutation):
    scene=fixture()
    if mutation=='missing_seam':scene['objects'].pop()
    elif mutation=='arrow':scene['objects'][-1]['style']['line']['end_arrow']='triangle'
    elif mutation=='branch':
        scene['objects'][-1]=drawing('seam',[[30,20],[30,40],[50,50]],3)
    elif mutation=='interleaved':scene['objects'].append(drawing('cover',[[12,22],[25,22],[25,30],[12,30]],2.5,True,True))
    elif mutation=='rectangle':scene['objects'][0]=drawing('outline',[[10,10],[40,10],[40,40],[10,40]],1,True)
    result,report=group_cuboids(scene)
    assert report['grouped_cuboid_count']==0
    assert result['objects']==scene['objects']


def test_distant_interleaved_object_and_external_connector_are_retained():
    scene=fixture()
    extras=[drawing('distant',[[70,70],[80,80]],2.5),drawing('external',[[40,10],[60,10]],4)]
    scene['objects']+=extras
    result,report=group_cuboids(scene)
    assert report['grouped_cuboid_count']==1 and result['objects']==extras


def filled_fixture():
    scene = fixture()
    faces = [
        drawing('front', [[10,20],[30,20],[30,40],[10,40]], -3, True, True),
        drawing('top', [[10,20],[20,10],[40,10],[30,20]], -2, True, True),
        drawing('side', [[30,20],[40,10],[40,30],[30,40]], -1, True, True),
    ]
    scene['objects'] = faces + scene['objects']
    return scene


def test_filled_cuboid_keeps_all_six_members():
    scene = filled_fixture()
    result, report = group_cuboids(scene)
    assert report['grouped_cuboid_count'] == 1
    assert report['grouped_member_count'] == 6
    assert result['components'][0]['objects'] == scene['objects']


@pytest.mark.skipif(os.environ.get('PDF2PPTX_TEST_LO') != '1', reason='opt-in LibreOffice roundtrip')
def test_grouping_does_not_change_rendered_pixels(tmp_path):
    scene = filled_fixture()
    grouped, _ = group_cuboids(scene)
    pixels = []
    for name, item in [('flat', scene), ('grouped', grouped)]:
        SceneRenderer(item, tmp_path/'scene.json').render(tmp_path/f'{name}.pptx')
        pdf, _ = render_pptx(tmp_path/f'{name}.pptx', tmp_path)
        with fitz.open(pdf) as doc:
            pixels.append(doc[0].get_pixmap(matrix=fitz.Matrix(4,4)).samples)
    assert pixels[0] == pixels[1]


def test_ppt_trust_reads_cuboid_as_one_shape_not_internal_lines(tmp_path):
    # Integration with the adjacent semantic consumer, when present.
    workspace=Path(__file__).resolve().parents[3]
    if not (workspace/'experiments/trusted_ppt_grouping.py').is_file():
        pytest.skip('optional semantic consumer is not installed')
    sys.path[:0]=[str(workspace/'experiments'),str(workspace/'semantic_pipeline')]
    from trusted_ppt_grouping import build_trusted,ppt_inventory
    scene,_=group_cuboids(fixture())
    SceneRenderer(scene,tmp_path/'scene.json').render(tmp_path/'grouped.pptx')
    records,groups=ppt_inventory(tmp_path/'grouped.pptx')
    _,inventory,_=build_trusted(scene,records,groups)
    assert len(inventory['instances'])==1
    assert inventory['instances'][0]['category']=='shape'
    assert inventory['instances'][0]['subtype']=='other'
    assert len(inventory['instances'][0]['member_ids'])==3
