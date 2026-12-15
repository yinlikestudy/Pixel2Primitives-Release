from __future__ import annotations

import tempfile
import unittest
import zipfile
import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import fitz


from pdf2pptx_harness.recovery.dash_ooxml import parse_pdf_dash
from pdf2pptx_harness.recovery.compound_fill_fix import repair_nonzero_compound_overlaps
from pdf2pptx_harness.recovery.group_arrow_representation import group_compound_arrows
from pdf2pptx_harness.recovery.image_clip_restore import (
    _decompose_image_transform,
    _rectangle_bbox,
    _sanitize_svg_xml,
    _slide_bounds_already_clip,
    restore_rectangular_image_clips,
)
from pdf2pptx_harness.recovery.native_text import (
    _canonical_font_name,
    native_text_objects,
    sanitize_text,
)
from pdf2pptx_harness.recovery.service import (
    _copy_image_assets,
    _candidate,
    _connector_arrow_label,
    _match_source_drawing,
    _resolved_instance_z,
    _style_from_element,
    _svg_commands,
    _validate_case,
    render_recovery_candidate,
)
from pdf2pptx_harness.recovery.pdf_shape_harness import _assign_image_z_from_bboxlog
from pdf2pptx_harness.validation.artifacts import audit_candidate


class StablePathTests(unittest.TestCase):
    def test_image_assets_get_full_digest_and_renderer_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            graph = root / "graph"
            work = root / "run"
            (graph / "assets").mkdir(parents=True)
            asset = graph / "assets" / "image.png"
            asset.write_bytes(
                bytes.fromhex(
                    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                    "0000000d49444154789c6360f8cfc00000040101005f3b2b9d0000000049454e44ae426082"
                )
            )
            scene = {
                "canvas": {"view_box": [0, 0, 72, 72], "slide_size_pt": [72, 72]},
                "objects": [
                    {
                        "id": "image-1",
                        "type": "image",
                        "bbox": [0, 0, 24, 24],
                        "z": 1,
                        "path": "assets/image.png",
                        "geometry": {"asset": {"sha256_16": "legacy"}},
                    }
                ],
                "components": [],
            }

            copied, report = _copy_image_assets(graph, work, scene)
            image = copied["objects"][0]
            expected = hashlib.sha256(asset.read_bytes()).hexdigest()

            self.assertEqual(image["asset_sha256"], expected)
            self.assertEqual(image["geometry"]["asset"]["sha256"], expected)
            self.assertNotIn("sha256_16", image["geometry"]["asset"])
            self.assertEqual(report["records"][0]["sha256"], expected)

            destination = work / image["path"]
            destination.write_bytes(destination.read_bytes() + b"tampered")
            with self.assertRaisesRegex(ValueError, "SHA256"):
                render_recovery_candidate(
                    copied, work / "scene.json", work / "result.pptx", base_dir=work
                )

    def test_image_transform_decomposition_supports_rotation_scale_and_reflection(self) -> None:
        rotated = _decompose_image_transform(
            [0.0, 69.7214, -28.3536, 0.0, 426.9516, 195.288]
        )

        self.assertEqual(rotated["status"], "supported")
        self.assertAlmostEqual(rotated["rotation_deg"], 90.0)
        self.assertAlmostEqual(rotated["width"], 69.7214)
        self.assertAlmostEqual(rotated["height"], 28.3536)
        self.assertFalse(rotated["flip_horizontal"])
        self.assertFalse(rotated["flip_vertical"])
        self.assertLess(rotated["corner_reprojection_error_pt"], 1e-9)

        reflected = _decompose_image_transform([10, 0, 0, -5, 20, 30])
        self.assertEqual(reflected["status"], "supported")
        self.assertTrue(reflected["flip_vertical"])
        self.assertLess(reflected["corner_reprojection_error_pt"], 1e-9)

        sheared = _decompose_image_transform([10, 1, 2, 10, 0, 0])
        self.assertEqual(sheared["status"], "unsupported")
        self.assertEqual(sheared["reason"], "sheared_image")

    def test_image_transform_restore_requires_unique_corner_consistent_match(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "input.pdf"
            document = fitz.open()
            document.new_page(width=100, height=100)
            document.save(pdf_path)
            document.close()
            matrix = [0.0, 20.0, -10.0, 0.0, 40.0, 50.0]
            scene = {
                "objects": [
                    {
                        "id": "rotated-image",
                        "type": "image",
                        "bbox": [30.0, 50.0, 40.0, 70.0],
                        "geometry": {"source_transform": matrix},
                    }
                ]
            }
            placement = {
                "full_bbox": [30.0, 50.0, 40.0, 70.0],
                "transform": matrix,
                "unit_transform": matrix,
                "clip_ids": [],
                "clip_rectangles": [],
                "unsupported_clip_ids": [],
            }

            with patch(
                "pdf2pptx_harness.recovery.image_clip_restore._svg_placements",
                return_value=([placement], []),
            ):
                restored, report = restore_rectangular_image_clips(pdf_path, scene)

            image = restored["objects"][0]
            self.assertEqual(report["transformed_image_count"], 1)
            self.assertEqual(report["matched_image_count"], 1)
            self.assertEqual(image["rotation"], 90.0)
            self.assertEqual(image["bbox"], [25.0, 55.0, 45.0, 65.0])
            self.assertFalse(image["flip_vertical"])
            self.assertEqual(
                image["geometry"]["image_transform_restore"]["strategy"],
                "native_rotation_scale_flip",
            )

            ambiguous_scene = {
                "objects": [
                    {
                        "id": f"duplicate-{index}",
                        "type": "image",
                        "bbox": [30.0, 50.0, 40.0, 70.0],
                        "geometry": {"source_transform": matrix},
                    }
                    for index in range(2)
                ]
            }
            with patch(
                "pdf2pptx_harness.recovery.image_clip_restore._svg_placements",
                return_value=(
                    [
                        {**placement, "clip_ids": ["clip-a"], "clip_rectangles": [[30, 50, 38, 70]]},
                        {**placement, "clip_ids": ["clip-b"], "clip_rectangles": [[32, 50, 40, 70]]},
                    ],
                    [],
                ),
            ):
                unchanged, ambiguous_report = restore_rectangular_image_clips(
                    pdf_path, ambiguous_scene
                )

            self.assertEqual(ambiguous_report["matched_image_count"], 0)
            self.assertEqual(ambiguous_report["transformed_image_count"], 0)
            self.assertTrue(
                all(
                    record["reason"] == "ambiguous_svg_placement_match"
                    for record in ambiguous_report["records"]
                )
            )
            self.assertTrue(
                all("rotation" not in image for image in unchanged["objects"])
            )

    def test_renderer_writes_native_image_rotation_and_reflection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset_dir = root / "assets"
            asset_dir.mkdir()
            asset = asset_dir / "image.png"
            asset.write_bytes(
                bytes.fromhex(
                    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                    "0000000d49444154789c6360f8cfc00000040101005f3b2b9d0000000049454e44ae426082"
                )
            )
            scene = {
                "canvas": {
                    "view_box": [0, 0, 72, 72],
                    "slide_size_pt": [72, 72],
                },
                "objects": [
                    {
                        "id": "rotated-image",
                        "type": "image",
                        "space": "page",
                        "bbox": [10, 15, 40, 25],
                        "z": 1,
                        "path": "assets/image.png",
                        "asset_sha256": hashlib.sha256(asset.read_bytes()).hexdigest(),
                        "rotation": 90,
                        "flip_vertical": True,
                    }
                ],
                "components": [],
            }
            render_recovery_candidate(
                scene, root / "scene.json", root / "result.pptx", base_dir=root
            )
            with zipfile.ZipFile(root / "result.pptx") as package:
                slide = package.read("ppt/slides/slide1.xml")

        self.assertIn(b'rot="5400000"', slide)
        self.assertIn(b'flipV="1"', slide)

    def test_pdf_font_aliases_cover_numbered_postscript_names(self) -> None:
        self.assertEqual(_canonical_font_name("TimesNewRomanPSMT4"), "Times New Roman")
        self.assertEqual(
            _canonical_font_name("TimesNewRomanPS-BoldItalicMT17"), "Times New Roman"
        )
        self.assertEqual(_canonical_font_name("Arial-BoldMT3"), "Arial")
        self.assertEqual(
            _canonical_font_name(
                "CairoFont-3-0", {"CairoFont-3-0": "Nimbus Roman No9 L"}
            ),
            "Nimbus Roman No9 L",
        )

    def test_recovery_uses_adopt_case_soft_validation_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            case = Path(directory)
            document = fitz.open()
            document.new_page(width=100, height=50)
            document.save(case / "input.pdf")
            document.close()
            shutil.copy2(case / "input.pdf", case / "shape_only.pdf")
            shutil.copy2(case / "input.pdf", case / "formula_only.pdf")
            digest = hashlib.sha256((case / "input.pdf").read_bytes()).hexdigest()
            payloads = {
                "document.json": {"source_sha256": digest},
                "elements.json": {
                    "target_instance_count": 1,
                    "drawing_match": {
                        "pymupdf_target_count": 0,
                        "unmatched_element_ids": ["E000001"],
                        "unmatched_pymupdf_drawings": [],
                    },
                    "elements": [{"element_id": "E000001", "target": True}],
                },
                "selection_state.json": {
                    "status": "complete",
                    "revision": 1,
                    "source_sha256": digest,
                    "shape_ids": ["E000001"],
                    "formula_confirmed_ids": [],
                    "unreviewed_ids": [],
                },
                "build_manifest.json": {
                    "source_sha256": digest,
                    "state_revision": 1,
                    "shape_element_ids": ["E000001"],
                    "formula_element_ids": [],
                    "outputs": {},
                },
                "validation.json": {
                    "status": "complete",
                    "revision": 1,
                    "valid": False,
                    "counts": {"target": 1, "shape": 1, "formula": 0, "unreviewed": 0},
                    "errors": [
                        "content-stream target instance count 1 differs from PyMuPDF target count 0",
                        "stable stream elements do not map one-to-one to every PyMuPDF f/s/fs drawing",
                        "shape_only did not preserve source visible_image_blocks",
                    ],
                    "warnings": [],
                },
            }
            payloads["validation.json"]["build_manifest"] = payloads[
                "build_manifest.json"
            ]
            for name, payload in payloads.items():
                (case / name).write_text(json.dumps(payload), encoding="utf-8")

            _, _, audit = _validate_case(case)

        self.assertTrue(audit["ok"])
        self.assertFalse(audit["errors"])
        self.assertTrue(
            all(item["code"].endswith("warning") or item["code"].endswith("diagnostic") for item in audit["warnings"])
        )

    def test_page_boundary_only_crop_is_left_to_the_slide_viewport(self) -> None:
        self.assertTrue(
            _slide_bounds_already_clip(
                [-7.95, -7.74, 489.77, 226.08],
                [0.0, 0.0, 482.04, 217.65],
                [0.0, 0.0, 482.04, 217.65],
            )
        )
        self.assertFalse(
            _slide_bounds_already_clip(
                [50.55, 33.84, 105.91, 89.20],
                [86.35, 34.77, 104.80, 55.62],
                [0.0, 0.0, 442.92, 190.85],
            )
        )

    def test_invalid_surrogate_character_reference_is_removed_from_svg(self) -> None:
        svg, removed = _sanitize_svg_xml(
            '<svg><text>&#56419;</text><text>&#x1F642;</text></svg>'
        )

        self.assertEqual(removed, 1)
        self.assertNotIn("56419", svg)
        self.assertIn("&#x1F642;", svg)

    def test_raw_fill_prefers_exact_fs_over_nearby_fill(self) -> None:
        element = {"drawing_type": "f", "display_number": 152}
        instance = {
            "bbox": [16.9513, 167.6029, 33.6341, 184.2858],
            "pymupdf_match": {
                "matched": True,
                "type": "f",
                "seqno": 153,
                "fill": [0.0, 0.0, 0.0],
                "fill_opacity": 0.102,
            },
        }
        drawings = [
            {
                "type": "f",
                "seqno": 153,
                "rect": fitz.Rect(16.9513, 167.6029, 33.6341, 180.1151),
                "fill": [0.0, 0.0, 0.0],
                "fill_opacity": 0.102,
            },
            {
                "type": "fs",
                "seqno": 150,
                "rect": fitz.Rect(16.9513, 167.6029, 33.6341, 184.2858),
                "fill": [1.0, 0.960938, 0.800781],
                "fill_opacity": 1.0,
                "color": [0.0, 0.0, 0.0],
                "stroke_opacity": 1.0,
            },
        ]

        match, audit = _match_source_drawing(element, instance, drawings)
        style = _style_from_element(element, match)

        self.assertEqual(match["type"], "fs")
        self.assertEqual(match["seqno"], 150)
        self.assertTrue(audit["replaced_upstream_match"])
        self.assertEqual(style["fill"], [1.0, 0.960938, 0.800781])
        self.assertEqual(style["fill_opacity"], 1.0)
        self.assertEqual(style["style_source"], "pymupdf_component_match+raw_stream")

    def test_raw_stroke_can_take_stroke_component_from_fs(self) -> None:
        element = {"drawing_type": "s", "display_number": 153}
        instance = {"bbox": [1.0, 2.0, 5.0, 6.0]}
        drawing = {
            "type": "fs",
            "seqno": 10,
            "rect": fitz.Rect(1.0, 2.0, 5.0, 6.0),
            "fill": [1.0, 0.0, 0.0],
            "color": [0.1, 0.2, 0.3],
            "stroke_opacity": 0.75,
            "width": 1.25,
        }

        match, audit = _match_source_drawing(element, instance, [drawing])
        style = _style_from_element(element, match)

        self.assertEqual(audit["status"], "matched")
        self.assertIsNone(style["fill"])
        self.assertEqual(style["stroke"], [0.1, 0.2, 0.3])
        self.assertEqual(style["stroke_opacity"], 0.75)
        self.assertEqual(style["stroke_width"], 1.25)

    def test_component_match_rejects_noncoincident_bbox(self) -> None:
        element = {"drawing_type": "f"}
        instance = {"bbox": [0.0, 0.0, 2.0, 2.0]}
        drawing = {
            "type": "fs",
            "seqno": 1,
            "rect": fitz.Rect(0.0, 0.0, 2.0, 2.5),
        }

        match, audit = _match_source_drawing(element, instance, [drawing])

        self.assertIsNone(match)
        self.assertEqual(audit["reason"], "bbox_error_exceeds_tolerance")

    def test_unmatched_raw_fill_uses_runtime_fs_seqno_for_z(self) -> None:
        element = {"drawing_type": "f", "display_number": 4}
        instance = {
            "bbox": [1.0, 2.0, 5.0, 6.0],
            "pymupdf_match": {"matched": False},
        }
        drawing = {"type": "fs", "seqno": 7}

        z, audit = _resolved_instance_z(
            element,
            instance,
            drawing,
            {"status": "matched"},
            1,
        )

        self.assertAlmostEqual(z, 7.0001)
        self.assertEqual(audit["source"], "runtime_component_match")
        self.assertEqual(audit["matched_drawing_type"], "fs")

    def test_one_to_one_extraction_z_wins_over_runtime_duplicate_match(self) -> None:
        element = {"drawing_type": "f", "display_number": 3}
        instance = {
            "bbox": [1.0, 2.0, 5.0, 6.0],
            "pymupdf_match": {
                "matched": True,
                "type": "f",
                "seqno": 58,
            },
        }
        drawing = {"type": "f", "seqno": 57}

        z, audit = _resolved_instance_z(
            element,
            instance,
            drawing,
            {"status": "matched", "replaced_upstream_match": True},
            1,
        )

        self.assertAlmostEqual(z, 58.0001)
        self.assertEqual(audit["source"], "extraction_pymupdf_one_to_one")

    def test_each_instance_keeps_its_own_seqno(self) -> None:
        element = {"drawing_type": "s", "display_number": 2}
        first = {"pymupdf_match": {"matched": True, "seqno": 5}}
        second = {"pymupdf_match": {"matched": True, "seqno": 50}}

        first_z, _ = _resolved_instance_z(
            element, first, None, {"status": "unmatched"}, 1
        )
        second_z, _ = _resolved_instance_z(
            element, second, None, {"status": "unmatched"}, 2
        )

        self.assertAlmostEqual(first_z, 5.0001)
        self.assertAlmostEqual(second_z, 50.0002)

    def test_instance_z_falls_back_to_inventory_display_number(self) -> None:
        element = {"drawing_type": "s", "display_number": 12}
        instance = {"pymupdf_match": {"matched": False}}

        z, audit = _resolved_instance_z(
            element,
            instance,
            None,
            {"status": "unmatched"},
            3,
        )

        self.assertAlmostEqual(z, 12.0003)
        self.assertEqual(audit["source"], "inventory_display_number_fallback")

    def test_mupdf_rectangle_clip_path_is_recognized(self) -> None:
        bbox = _rectangle_bbox(
            "M1999.07 2489.69H2317.32V2849.378H1999.07Z",
            (0.057977003, 0.0, 0.0, -0.057977003, -29.552174, 199.96379),
        )

        self.assertIsNotNone(bbox)
        self.assertAlmostEqual(bbox[0], 86.3479, places=3)
        self.assertAlmostEqual(bbox[1], 34.7654, places=3)
        self.assertAlmostEqual(bbox[2], 104.7991, places=3)
        self.assertAlmostEqual(bbox[3], 55.6190, places=3)

    def test_compound_elbow_arrow_becomes_stroked_shaft_head_group(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "elbow-arrow",
                    "type": "freeform",
                    "z": 10,
                    "bbox": [0, 0, 12, 8],
                    "commands": [
                        {"op": "M", "points": [[10, 0]]},
                        {"op": "L", "points": [[10, 5]]},
                        {"op": "L", "points": [[2, 5]]},
                        {"op": "L", "points": [[2.5, 4.5]]},
                        {"op": "L", "points": [[2.5, 7]]},
                        {"op": "L", "points": [[1.5, 7]]},
                        {"op": "L", "points": [[1.5, 4]]},
                        {"op": "L", "points": [[9.5, 4]]},
                        {"op": "L", "points": [[9, 4.5]]},
                        {"op": "L", "points": [[9, 0]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[3, 6.5]]},
                        {"op": "L", "points": [[2, 8]]},
                        {"op": "L", "points": [[1, 6.5]]},
                        {"op": "Z", "points": []},
                    ],
                    "style": {"fill": "#2F5597", "fill_alpha": 1.0},
                }
            ]
        }

        converted, report = group_compound_arrows(scene)

        self.assertEqual(converted["objects"], [])
        component = converted["components"][0]
        self.assertTrue(component["powerpoint_group"])
        shaft, head = component["objects"]
        self.assertEqual(shaft["style"]["fill"], "none")
        self.assertEqual(shaft["style"]["line"]["color"], "#2F5597")
        self.assertNotIn("Z", [command["op"] for command in shaft["commands"]])
        self.assertGreaterEqual(len(shaft["commands"]), 4)
        self.assertEqual(head["style"]["fill"], "#2F5597")
        self.assertEqual(head["commands"][-1]["op"], "Z")
        self.assertEqual(report["grouped_arrow_count"], 1)

    def test_separate_elbow_shaft_and_triangle_become_editable_group(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "elbow-shaft",
                    "type": "freeform",
                    "z": 10,
                    "bbox": [1.5, 0, 10, 7],
                    "commands": [
                        {"op": "M", "points": [[10, 0]]},
                        {"op": "L", "points": [[10, 5]]},
                        {"op": "L", "points": [[2, 5]]},
                        {"op": "L", "points": [[2.5, 4.5]]},
                        {"op": "L", "points": [[2.5, 7]]},
                        {"op": "L", "points": [[1.5, 7]]},
                        {"op": "L", "points": [[1.5, 4]]},
                        {"op": "L", "points": [[9.5, 4]]},
                        {"op": "L", "points": [[9, 4.5]]},
                        {"op": "L", "points": [[9, 0]]},
                        {"op": "Z", "points": []},
                    ],
                    "style": {"fill": "#2F5597", "fill_alpha": 1.0},
                },
                {
                    "id": "triangle-head",
                    "type": "preset_shape",
                    "preset": "ISOSCELES_TRIANGLE",
                    "z": 11,
                    "bbox": [1, 6.5, 3, 8],
                    "geometry": {
                        "vertices_page": [[3, 6.5], [2, 8], [1, 6.5]]
                    },
                    "style": {"fill": "#2F5597", "fill_alpha": 1.0},
                },
            ]
        }

        converted, report = group_compound_arrows(scene)

        self.assertEqual(converted["objects"], [])
        component = converted["components"][0]
        shaft, head = component["objects"]
        self.assertTrue(component["powerpoint_group"])
        self.assertEqual(shaft["style"]["fill"], "none")
        self.assertNotIn("Z", [command["op"] for command in shaft["commands"]])
        self.assertEqual(shaft["provenance"]["native_begin_arrow"], "none")
        self.assertEqual(shaft["provenance"]["native_end_arrow"], "none")
        self.assertEqual(head["type"], "preset_shape")
        self.assertEqual(head["preset"], "ISOSCELES_TRIANGLE")
        self.assertEqual(report["grouped_arrow_count"], 1)
        self.assertEqual(report["records"][0]["source_representation"], "separate")

    def test_nonzero_overlapping_arrow_subpaths_are_unioned(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "arrow",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 1]]},
                        {"op": "L", "points": [[9, 1]]},
                        {"op": "L", "points": [[9, 2]]},
                        {"op": "L", "points": [[0, 2]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[8, 0]]},
                        {"op": "L", "points": [[10, 1.5]]},
                        {"op": "L", "points": [[8, 3]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "nonzero",
                        "fill": {"type": "solid"},
                        "stroke": {"type": "none"},
                    },
                    "geometry": {"exact_path": {}},
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        commands = repaired["objects"][0]["commands"]
        self.assertEqual(sum(command["op"] == "M" for command in commands), 1)
        self.assertEqual(report["repaired_object_count"], 1)

    def test_disjoint_dash_and_head_subpaths_are_preserved(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "dashed-arrow",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 1]]},
                        {"op": "L", "points": [[2, 1]]},
                        {"op": "L", "points": [[2, 2]]},
                        {"op": "L", "points": [[0, 2]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[3, 1]]},
                        {"op": "L", "points": [[5, 1]]},
                        {"op": "L", "points": [[5, 2]]},
                        {"op": "L", "points": [[3, 2]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[6, 0]]},
                        {"op": "L", "points": [[8, 1.5]]},
                        {"op": "L", "points": [[6, 3]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "nonzero",
                        "fill": {"type": "solid"},
                        "stroke": {"type": "none"},
                    },
                    "geometry": {"exact_path": {}},
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        self.assertEqual(repaired, scene)
        self.assertEqual(report["repaired_object_count"], 0)

    def test_invalid_compound_polygon_is_skipped(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "self-intersecting",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 0]]},
                        {"op": "L", "points": [[2, 2]]},
                        {"op": "L", "points": [[0, 2]]},
                        {"op": "L", "points": [[2, 0]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[1, 0]]},
                        {"op": "L", "points": [[3, 0]]},
                        {"op": "L", "points": [[3, 1]]},
                        {"op": "L", "points": [[1, 1]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "nonzero",
                        "fill": {"type": "solid"},
                        "stroke": {"type": "none"},
                    },
                    "geometry": {"exact_path": {}},
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        self.assertEqual(repaired, scene)
        self.assertEqual(report["skipped_object_count"], 1)

    def test_same_winding_invalid_compound_uses_separate_drawingml_paths(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "outlined-curve-with-head",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 0]]},
                        {"op": "L", "points": [[4, 4]]},
                        {"op": "L", "points": [[0, 4]]},
                        {"op": "L", "points": [[3, 0]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[2, 0]]},
                        {"op": "L", "points": [[3, 1]]},
                        {"op": "L", "points": [[1, 1]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "nonzero",
                        "fill": {"type": "solid", "alpha": 1.0},
                        "stroke": {"type": "none"},
                    },
                    "geometry": {"exact_path": {}},
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        obj = repaired["objects"][0]
        self.assertEqual(obj["geometry"]["drawingml_path_mode"], "separate_a_paths")
        self.assertEqual(report["separate_path_object_count"], 1)
        self.assertEqual(report["skipped_object_count"], 0)

    def test_evenodd_compound_path_is_not_rewritten(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "evenodd-arrow",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 1]]},
                        {"op": "L", "points": [[9, 1]]},
                        {"op": "L", "points": [[9, 2]]},
                        {"op": "L", "points": [[0, 2]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[8, 0]]},
                        {"op": "L", "points": [[10, 1.5]]},
                        {"op": "L", "points": [[8, 3]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "evenodd",
                        "fill": {"type": "solid"},
                        "stroke": {"type": "none"},
                    },
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        self.assertEqual(repaired, scene)
        self.assertEqual(report["repaired_object_count"], 0)

    def test_opposite_winding_interaction_is_skipped(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "mixed-winding",
                    "type": "freeform",
                    "commands": [
                        {"op": "M", "points": [[0, 0]]},
                        {"op": "L", "points": [[4, 0]]},
                        {"op": "L", "points": [[4, 4]]},
                        {"op": "L", "points": [[0, 4]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[2, 0]]},
                        {"op": "L", "points": [[6, 0]]},
                        {"op": "L", "points": [[6, 4]]},
                        {"op": "L", "points": [[2, 4]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[3, 3]]},
                        {"op": "L", "points": [[5, 3]]},
                        {"op": "L", "points": [[5, 1]]},
                        {"op": "L", "points": [[3, 1]]},
                        {"op": "Z", "points": []},
                    ],
                    "canonical_style": {
                        "fill_rule": "nonzero",
                        "fill": {"type": "solid"},
                        "stroke": {"type": "none"},
                    },
                    "geometry": {"exact_path": {}},
                }
            ]
        }

        repaired, report = repair_nonzero_compound_overlaps(scene)

        self.assertEqual(repaired, scene)
        self.assertEqual(report["repaired_object_count"], 0)
        self.assertEqual(report["skipped"][0]["reason"], "opposite_winding_interaction")

    def test_svg_path_parser_keeps_cubic_and_close(self) -> None:
        self.assertEqual(
            _svg_commands("M 1 2 C 3 4 5 6 7 8 L 9 10 Z"),
            [
                {"op": "move", "point": [1.0, 2.0]},
                {
                    "op": "cubic",
                    "control1": [3.0, 4.0],
                    "control2": [5.0, 6.0],
                    "to": [7.0, 8.0],
                },
                {"op": "line", "to": [9.0, 10.0]},
                {"op": "close"},
            ],
        )

    def test_pdf_dash_parser_expands_odd_array(self) -> None:
        parsed = parse_pdf_dash("[3 2 1] 0.5")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["canonical_even_array"], [3.0, 2.0, 1.0] * 2)
        self.assertTrue(parsed["odd_array_expanded"])

    def test_pdf_dash_parser_rejects_negative(self) -> None:
        self.assertFalse(parse_pdf_dash("[3 -2] 0")["ok"])

    def test_native_text_uses_visible_spans_and_font_flags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "two-lines.pdf"
            document = fitz.open()
            page = document.new_page(width=200, height=100)
            page.insert_textbox(
                fitz.Rect(10, 10, 190, 80),
                "First line\nSecond line",
                fontname="Times-Bold",
                fontsize=12,
            )
            document.save(pdf_path)
            document.close()

            objects, audit = native_text_objects(pdf_path)

        self.assertEqual([item["text"] for item in objects], ["First line", "Second line"])
        self.assertEqual(audit["source_visible_text_span_count"], 2)
        self.assertTrue(all(item["text_style"]["bold"] for item in objects))
        self.assertTrue(objects[0]["bbox"][1] < objects[1]["bbox"][1])

    def test_native_text_skips_pdf_render_mode_three_search_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "invisible-search-text.pdf"
            document = fitz.open()
            page = document.new_page(width=200, height=100)
            page.insert_text((10, 25), "Visible", fontsize=12)
            page.insert_text((10, 50), "OCR shadow", fontsize=12, render_mode=3)
            document.save(pdf_path)
            document.close()

            objects, audit = native_text_objects(pdf_path)

        self.assertEqual([item["text"] for item in objects], ["Visible"])
        self.assertEqual(audit["source_text_span_count"], 2)
        self.assertEqual(audit["source_visible_text_span_count"], 1)
        self.assertEqual(audit["skipped_invisible_span_count"], 1)
        self.assertEqual(audit["skipped_invisible_character_count"], 10)

    def test_unrenderable_image_does_not_consume_bboxlog_z_slot(self) -> None:
        graph = {
            "nodes": [
                {
                    "id": "virtual",
                    "kind": "image",
                    "bbox": [0, 0, 10, 10],
                    "asset": None,
                    "z": 2_000_000,
                },
                {
                    "id": "real",
                    "kind": "image",
                    "bbox": [0, 0, 10, 10],
                    "asset": {"path": "assets/image.png"},
                    "z": 2_000_001,
                },
            ]
        }
        bboxlog = [
            ("fill-image", (20, 20, 30, 30)),
            ("fill-path", (0, 0, 1, 1)),
            ("fill-image", (0, 0, 10, 10)),
        ]

        _assign_image_z_from_bboxlog(graph, bboxlog)

        self.assertEqual(graph["nodes"][0]["z"], 2_000_000)
        self.assertEqual(graph["nodes"][1]["z"], 2)
        self.assertEqual(
            graph["nodes"][1]["audit"]["matched_bboxlog_seqno"], 2
        )

    def test_surrogate_is_removed_without_dropping_valid_span_text(self) -> None:
        cleaned, removed = sanitize_text("left\ud800right")

        self.assertEqual(cleaned, "leftright")
        self.assertEqual(removed, 1)

    def test_high_confidence_compound_arrow_builds_right_arrow_candidate(self) -> None:
        node = {
            "id": "compound-arrow",
            "kind": "path",
            "bbox": [0, 0, 10, 3],
            "z": 1,
            "geometry": [
                {"op": "move", "point": [0, 1]},
                {"op": "line", "to": [8, 1]},
                {"op": "line", "to": [8, 2]},
                {"op": "line", "to": [0, 2]},
                {"op": "close"},
                {"op": "move", "point": [8, 0]},
                {"op": "line", "to": [10, 1.5]},
                {"op": "line", "to": [8, 3]},
                {"op": "close"},
            ],
            "style": {
                "paint": "f",
                "fill": [0, 0, 0],
                "stroke": None,
                "fill_opacity": 1,
                "stroke_opacity": 0,
                "stroke_width": 0,
                "even_odd": False,
            },
        }
        label = _connector_arrow_label(node)
        self.assertIsNotNone(label)
        normalized = label.pop("normalized_geometry")
        manifest_node = dict(node, geometry=normalized)
        exact = {
            "canvas": {"view_box": [0, 0, 10, 3], "slide_size_pt": [100, 30]},
            "objects": [
                {
                    "id": "compound-arrow",
                    "type": "freeform",
                    "bbox": [0, 0, 10, 3],
                    "z": 1,
                    "commands": [],
                    "style": {"fill": "#000000", "line": {"color": "none"}},
                    "geometry": {},
                    "source_atom_ids": ["compound-arrow"],
                }
            ],
            "components": [],
        }

        candidate, report = _candidate(
            exact,
            {"visual_vectors": [manifest_node], "native_labels": [label]},
            mode="right_arrow",
        )

        self.assertEqual(report["native_arrow_count"], 1)
        self.assertEqual(candidate["objects"][0]["preset"], "RIGHT_ARROW")

    def test_custom_dash_is_injected_into_group_child(self) -> None:
        scene = {
            "canvas": {"view_box": [0, 0, 100, 100], "slide_size_pt": [100, 100]},
            "objects": [],
            "components": [
                {
                    "id": "dash-group",
                    "z": 1,
                    "to_page": [1, 0, 0, 1, 0, 0],
                    "safe_group": True,
                    "powerpoint_group": True,
                    "objects": [
                        {
                            "id": "dashed-child",
                            "type": "freeform",
                            "space": "page",
                            "bbox": [10, 10, 90, 11],
                            "z": 1,
                            "commands": [
                                {"op": "M", "points": [[10, 10]]},
                                {"op": "L", "points": [[90, 10]]},
                            ],
                            "style": {
                                "fill": "none",
                                "line": {
                                    "color": "#112233",
                                    "width_pt": 2,
                                    "dash": "solid",
                                },
                            },
                            "canonical_style": {
                                "source_style": {"dashes": "[3 2 1] 0.5"},
                                "stroke": {"line_cap": 1},
                            },
                        }
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = render_recovery_candidate(
                scene, root / "scene.json", root / "result.pptx", base_dir=root
            )
            with zipfile.ZipFile(root / "result.pptx") as package:
                slide = package.read("ppt/slides/slide1.xml")

        self.assertEqual(result["dash_failure_count"], 0)
        self.assertIn(b"custDash", slide)
        self.assertEqual(result["dash_records"][0]["id"], "dashed-child")

    def test_native_text_disables_geometry_mutating_autofit(self) -> None:
        scene = {
            "canvas": {"view_box": [0, 0, 144, 72], "slide_size_pt": [144, 72]},
            "objects": [
                {
                    "id": "text-at-page-edge",
                    "type": "text",
                    "space": "page",
                    "bbox": [1.5, 4, 55, 12],
                    "z": 1,
                    "text": "Human activity label",
                    "text_style": {
                        "font": "MissingSourceFont",
                        "size_pt": 8,
                        "align": "LEFT",
                        "vertical": "TOP",
                        "margin_pt": 0,
                        "word_wrap": False,
                    },
                }
            ],
            "components": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            render_recovery_candidate(
                scene, root / "scene.json", root / "result.pptx", base_dir=root
            )
            with zipfile.ZipFile(root / "result.pptx") as package:
                slide = package.read("ppt/slides/slide1.xml")
            audit = audit_candidate(scene, root / "result.pptx")

        self.assertIn(b"noAutofit", slide)
        self.assertNotIn(b"spAutoFit", slide)
        self.assertTrue(audit["valid"], audit["errors"])
        self.assertEqual(audit["expected_text_count"], 1)
        self.assertEqual(audit["pptx"]["xml"]["text_box_no_autofit_count"], 1)

    def test_grouped_arrow_propagates_pdf_dash_and_arrow_provenance(self) -> None:
        scene = {
            "objects": [
                {
                    "id": "dashed-arrow",
                    "type": "freeform",
                    "z": 10,
                    "bbox": [0, 0, 12, 8],
                    "commands": [
                        {"op": "M", "points": [[10, 0]]},
                        {"op": "L", "points": [[10, 5]]},
                        {"op": "L", "points": [[2, 5]]},
                        {"op": "L", "points": [[2.5, 4.5]]},
                        {"op": "L", "points": [[2.5, 7]]},
                        {"op": "L", "points": [[1.5, 7]]},
                        {"op": "L", "points": [[1.5, 4]]},
                        {"op": "L", "points": [[9.5, 4]]},
                        {"op": "L", "points": [[9, 4.5]]},
                        {"op": "L", "points": [[9, 0]]},
                        {"op": "Z", "points": []},
                        {"op": "M", "points": [[3, 6.5]]},
                        {"op": "L", "points": [[2, 8]]},
                        {"op": "L", "points": [[1, 6.5]]},
                        {"op": "Z", "points": []},
                    ],
                    "style": {"fill": "#2F5597", "fill_alpha": 1.0},
                    "canonical_style": {
                        "source_style": {"dashes": "[3 2] 0", "line_cap": 1},
                        "stroke": {"line_cap": 1},
                    },
                    "geometry": {"drawingml_path_mode": "separate_a_paths"},
                }
            ]
        }

        converted, _ = group_compound_arrows(scene)
        component = converted["components"][0]
        shaft, head = component["objects"]

        self.assertTrue(component["metadata"]["is_arrow"])
        self.assertEqual(shaft["provenance"]["semantic_role"], "arrow_shaft")
        self.assertEqual(head["provenance"]["semantic_role"], "arrow_head")
        self.assertEqual(
            shaft["canonical_style"]["source_style"]["dashes"], "[3 2] 0"
        )
        self.assertEqual(shaft["style"]["line"]["cap"], "rnd")


if __name__ == "__main__":
    unittest.main()
