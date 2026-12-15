from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import zipfile

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Pt
import pytest

from pdf2pptx_harness.rendering import render
from pdf2pptx_harness.rendering.render_scene import _recalculate_group_extent
from pdf2pptx_harness.validation.artifacts import NS, audit_candidate


def _scene(tmp_path: Path) -> dict:
    asset = tmp_path / "asset.png"
    Image.new("RGB", (12, 8), "#4472C4").save(asset)
    asset_sha256 = hashlib.sha256(asset.read_bytes()).hexdigest()
    return {
        "format": "pdf2pptx-scene-v1",
        "canvas": {
            "view_box": [0, 0, 200, 120],
            "slide_size_pt": [200, 120],
        },
        "objects": [
            {
                "id": "preset-1",
                "type": "preset_shape",
                "preset": "RECTANGLE",
                "bbox": [5, 5, 35, 25],
                "z": 1,
                "style": {
                    "fill": "#D9EAF7",
                    "line": {"color": "#000000", "width_pt": 0.5},
                },
            },
            {
                "id": "freeform-1",
                "type": "freeform",
                "bbox": [45, 5, 75, 25],
                "z": 2,
                "commands": [
                    {"op": "M", "points": [[45, 25]]},
                    {"op": "L", "points": [[60, 5]]},
                    {"op": "L", "points": [[75, 25]]},
                    {"op": "Z", "points": []},
                ],
                "style": {
                    "fill": "#70AD47",
                    "line": {"color": "#000000", "width_pt": 0.5},
                },
            },
            {
                "id": "connector-1",
                "type": "connector",
                "bbox": [85, 5, 120, 25],
                "z": 3,
                "points": [[85, 5], [120, 25]],
                "connector_type": "STRAIGHT",
                "bind": False,
                "style": {"color": "#C00000", "width_pt": 1.0},
            },
            {
                "id": "text-1",
                "type": "text",
                "bbox": [5, 35, 80, 50],
                "z": 4,
                "text": "stable text",
                "text_style": {
                    "font": "Arial",
                    "size_pt": 9,
                    "align": "LEFT",
                    "vertical": "TOP",
                    "margin_pt": 0,
                },
            },
            {
                "id": "image-1",
                "type": "image",
                "bbox": [90, 35, 130, 60],
                "z": 5,
                "path": "asset.png",
                "asset_sha256": asset_sha256,
            },
        ],
        "components": [
            {
                "id": "group-1",
                "z": 6,
                "to_page": [1, 0, 0, 1, 0, 0],
                "safe_group": True,
                "powerpoint_group": True,
                "objects": [
                    {
                        "id": "group-child-1",
                        "type": "preset_shape",
                        "preset": "OVAL",
                        "space": "page",
                        "bbox": [145, 35, 180, 65],
                        "z": 6,
                        "style": {
                            "fill": "#FFC000",
                            "line": {"color": "#000000", "width_pt": 0.5},
                        },
                    }
                ],
            }
        ],
    }


def _render_case(tmp_path: Path) -> tuple[dict, Path]:
    scene = _scene(tmp_path)
    scene_path = tmp_path / "scene.json"
    scene_path.write_text(json.dumps(scene), encoding="utf-8")
    pptx_path = tmp_path / "candidate.pptx"
    render(scene_path, pptx_path, base_dir=tmp_path)
    return scene, pptx_path


def _rewrite_slide(source: Path, destination: Path, mutate) -> None:
    with zipfile.ZipFile(source) as input_package, zipfile.ZipFile(
        destination, "w"
    ) as output_package:
        for info in input_package.infolist():
            data = input_package.read(info.filename)
            if info.filename == "ppt/slides/slide1.xml":
                root = etree.fromstring(data)
                mutate(root)
                data = etree.tostring(
                    root,
                    xml_declaration=True,
                    encoding="UTF-8",
                    standalone=True,
                )
            output_package.writestr(info, data)


def _error_codes(audit: dict) -> set[str]:
    return {str(item.get("code")) for item in audit["errors"]}


def test_all_scene_types_and_physical_group_match_cnvpr_objects(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)

    audit = audit_candidate(scene, pptx_path)

    assert audit["valid"], audit["errors"]
    correspondence = audit["object_correspondence"]
    assert correspondence["scene_object_count"] == 7
    assert correspondence["pptx_object_count"] == 7
    actual = {item["id"]: item for item in correspondence["pptx_objects"]}
    assert {item["type"] for item in actual.values()} == {
        "preset_shape",
        "freeform",
        "connector",
        "text",
        "image",
        "group",
    }
    assert actual["group-1"]["group_path"] == []
    assert actual["group-child-1"]["group_path"] == ["group-1"]
    # The p:spTree nvGrpSpPr/cNvPr scaffold is deliberately not counted.
    assert all(item["id"] for item in correspondence["pptx_objects"])


def test_audit_accepts_powerpoint_minimum_slide_size_scaling(tmp_path: Path) -> None:
    scene = {
        "format": "pdf2pptx-scene-v1",
        "canvas": {
            "view_box": [0, 0, 236.4214, 51.1103],
            "slide_size_pt": [236.4214, 51.1103],
        },
        "objects": [],
        "components": [],
    }
    scene_path = tmp_path / "small-scene.json"
    scene_path.write_text(json.dumps(scene), encoding="utf-8")
    pptx_path = tmp_path / "small-slide.pptx"
    render(scene_path, pptx_path, base_dir=tmp_path)

    audit = audit_candidate(scene, pptx_path)

    assert audit["valid"], audit["errors"]
    assert audit["pptx"]["requested_slide_size_pt"] == [236.4214, 51.1103]
    assert audit["pptx"]["slide_size_pt"][1] == pytest.approx(72.0)
    assert audit["pptx"]["powerpoint_size_scale"] == pytest.approx(
        72.0 / 51.1103
    )


def test_base_scene_detects_missing_pptx_only_intervention_object(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)
    presentation = Presentation(pptx_path)
    slide = presentation.slides[0]
    target = next(shape for shape in slide.shapes if shape.name == "freeform-1")
    target._element.getparent().remove(target._element)
    missing_path = tmp_path / "missing.pptx"
    presentation.save(missing_path)

    audit = audit_candidate(scene, missing_path)

    assert not audit["valid"]
    assert "missing_scene_objects_in_pptx" in _error_codes(audit)
    assert audit["object_correspondence"]["missing_ids"] == ["freeform-1"]


def test_unexpected_and_duplicate_pptx_objects_are_rejected(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)
    presentation = Presentation(pptx_path)
    slide = presentation.slides[0]
    extra = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Pt(10), Pt(75), Pt(20), Pt(10))
    extra.name = "PPTX_ONLY"
    extra_path = tmp_path / "extra.pptx"
    presentation.save(extra_path)

    extra_audit = audit_candidate(scene, extra_path)

    assert not extra_audit["valid"]
    assert "unexpected_pptx_objects" in _error_codes(extra_audit)
    assert extra_audit["object_correspondence"]["extra_ids"] == ["PPTX_ONLY"]

    duplicate_presentation = Presentation(pptx_path)
    duplicate_slide = duplicate_presentation.slides[0]
    duplicate = duplicate_slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Pt(10), Pt(75), Pt(20), Pt(10)
    )
    duplicate.name = "preset-1"
    duplicate_path = tmp_path / "duplicate.pptx"
    duplicate_presentation.save(duplicate_path)

    duplicate_audit = audit_candidate(scene, duplicate_path)

    assert not duplicate_audit["valid"]
    assert "duplicate_pptx_object_ids" in _error_codes(duplicate_audit)
    assert duplicate_audit["object_correspondence"]["duplicate_pptx_ids"] == [
        "preset-1"
    ]


def test_native_type_mismatch_is_not_hidden_by_matching_id(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)
    changed_scene = deepcopy(scene)
    changed_scene["objects"][0]["type"] = "freeform"

    audit = audit_candidate(changed_scene, pptx_path)

    assert not audit["valid"]
    assert "scene_pptx_object_type_mismatch" in _error_codes(audit)
    assert audit["object_correspondence"]["type_mismatches"] == [
        {
            "id": "preset-1",
            "scene_type": "freeform",
            "pptx_type": "preset_shape",
        }
    ]


def test_duplicate_scene_id_between_group_and_child_is_rejected(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)
    scene["components"][0]["objects"][0]["id"] = "group-1"

    audit = audit_candidate(scene, pptx_path)

    assert not audit["valid"]
    assert "duplicate_object_ids" in _error_codes(audit)
    assert "duplicate_scene_business_object_ids" in _error_codes(audit)
    assert audit["object_correspondence"]["duplicate_scene_ids"] == ["group-1"]


def test_group_membership_mismatch_is_rejected(tmp_path: Path) -> None:
    scene, pptx_path = _render_case(tmp_path)
    moved_path = tmp_path / "moved-out-of-group.pptx"

    def move_child(root: etree._Element) -> None:
        groups = root.xpath(
            ".//p:grpSp[p:nvGrpSpPr/p:cNvPr[@name='group-1']]", namespaces=NS
        )
        children = groups[0].xpath(
            "./p:sp[p:nvSpPr/p:cNvPr[@name='group-child-1']]", namespaces=NS
        )
        shape_tree = root.xpath("./p:cSld/p:spTree", namespaces=NS)[0]
        groups[0].remove(children[0])
        shape_tree.append(children[0])

    _rewrite_slide(pptx_path, moved_path, move_child)

    audit = audit_candidate(scene, moved_path)

    assert not audit["valid"]
    assert "scene_pptx_group_membership_mismatch" in _error_codes(audit)
    assert audit["object_correspondence"]["group_membership_mismatches"] == [
        {
            "id": "group-child-1",
            "scene_group_path": ["group-1"],
            "pptx_group_path": [],
        }
    ]


def test_nested_powerpoint_groups_are_enumerated_recursively(tmp_path: Path) -> None:
    presentation = Presentation()
    presentation.slide_width = Pt(200)
    presentation.slide_height = Pt(120)
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    outer = slide.shapes.add_group_shape()
    outer.name = "outer-group"
    inner = outer.shapes.add_group_shape()
    inner.name = "inner-group"
    leaf = inner.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Pt(20), Pt(20), Pt(30), Pt(15)
    )
    leaf.name = "nested-leaf"
    _recalculate_group_extent(inner)
    _recalculate_group_extent(outer)
    pptx_path = tmp_path / "nested.pptx"
    presentation.save(pptx_path)
    scene = {
        "canvas": {
            "view_box": [0, 0, 200, 120],
            "slide_size_pt": [200, 120],
        },
        "objects": [],
        "components": [
            {
                "id": "outer-group",
                "powerpoint_group": True,
                "safe_group": True,
                "objects": [],
                "components": [
                    {
                        "id": "inner-group",
                        "powerpoint_group": True,
                        "safe_group": True,
                        "objects": [
                            {
                                "id": "nested-leaf",
                                "type": "preset_shape",
                                "bbox": [20, 20, 50, 35],
                            }
                        ],
                        "components": [],
                    }
                ],
            }
        ],
    }

    audit = audit_candidate(scene, pptx_path)

    assert audit["valid"], audit["errors"]
    actual = {
        item["id"]: item["group_path"]
        for item in audit["object_correspondence"]["pptx_objects"]
    }
    assert actual == {
        "outer-group": [],
        "inner-group": ["outer-group"],
        "nested-leaf": ["outer-group", "inner-group"],
    }
