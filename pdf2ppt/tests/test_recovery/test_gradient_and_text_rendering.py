from __future__ import annotations

from pathlib import Path
import os
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import fitz
import pytest
from pptx import Presentation

from pdf2pptx_harness.fontconfig import fontconfig_environment
from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.recovery.pdf_gradient import _evaluate, _knots, _pattern_xref
from pdf2pptx_harness.rendering.render_scene import SceneRenderer
from pdf2pptx_harness.scene.pptx_scene_adapter import geometry_graph_to_scene
from pdf2pptx_harness.orchestration.render_validation import render_pptx
from pdf2pptx_harness.libreoffice import libreoffice_executable


def page_gradient_scene(rotation=90):
    # A tall page-space rectangle represented as a rotated wide PPT preset.
    return {
        "canvas": {"view_box": [0, 0, 100, 100], "slide_size_pt": [100, 100]},
        "objects": [{
            "id": "rotated", "type": "preset_shape", "preset": "RECTANGLE",
            "bbox": [10, 40, 90, 60],
            "style": {"rotation": rotation, "line": {"color": "none"}, "gradient": {
                "type": "linear_gradient", "angle_deg": 90,
                "position_plane_page": [0, 1/80, -10/80],
                "stops": [{"position": 0, "color": "#FF0000"},
                          {"position": 1, "color": "#0000FF"}],
            }},
        }],
    }


def test_pdf_gradient_rebased_for_rotated_preset_and_xml_order(tmp_path):
    scene = page_gradient_scene()
    SceneRenderer(scene, tmp_path/"scene.json").render(tmp_path/"gradient.pptx")
    shape = Presentation(tmp_path/"gradient.pptx").slides[0].shapes[0]
    sppr = shape._element.spPr
    names = [node.tag.rsplit("}", 1)[-1] for node in sppr]
    assert names.index("gradFill") < names.index("ln") < names.index("effectLst")
    linear = sppr.xpath("./a:gradFill/a:lin")[0]
    assert linear.get("ang") == "0" and linear.get("scaled") == "0"
    assert scene["objects"][0]["style"]["gradient"]["angle_deg"] == 90


@pytest.mark.skipif(os.environ.get("PDF2PPTX_TEST_LO") != "1", reason="opt-in LibreOffice roundtrip")
def test_pdf_gradient_rotated_preset_roundtrip_pixels(tmp_path):
    SceneRenderer(page_gradient_scene(), tmp_path/"scene.json").render(tmp_path/"gradient.pptx")
    output, _ = render_pptx(tmp_path/"gradient.pptx", tmp_path)
    with fitz.open(output) as doc:
        for y in (15, 30, 50, 70, 85):
            actual = list(doc[0].get_pixmap(clip=fitz.Rect(50, y, 51, y+1)).samples[:3])
            ratio = (y+.5-10)/80
            expected = [255*(1-ratio), 0, 255*ratio]
            assert max(abs(a-b) for a, b in zip(actual, expected)) < 8


@pytest.mark.skipif(os.environ.get("PDF2PPTX_TEST_LO") != "1", reason="opt-in LibreOffice roundtrip")
def test_multistop_gradient_roundtrip_capability(tmp_path):
    scene = page_gradient_scene()
    scene["objects"][0]["style"]["gradient"]["stops"].insert(
        1, {"position": .5, "color": "#00FF00"}
    )
    SceneRenderer(scene, tmp_path/"scene.json").render(tmp_path/"gradient.pptx")
    output, _ = render_pptx(tmp_path/"gradient.pptx", tmp_path)
    with fitz.open(output) as doc:
        actual = list(doc[0].get_pixmap(clip=fitz.Rect(50, 50, 51, 51)).samples[:3])
    if actual[1] < 235 or actual[0] > 20 or actual[2] > 20:
        version = subprocess.run([libreoffice_executable(), "--version"], capture_output=True,
                                 text=True, timeout=30).stdout
        if "LibreOffice 7.3." in version:
            pytest.xfail("LibreOffice 7.3 does not preserve the middle gradient stop")
        pytest.fail(f"middle gradient stop was lost: {actual}; {version.strip()}")


class GradientAndTextRenderingTests(unittest.TestCase):
    def test_pdf_parser_records_pattern_fill_graphics_state(self) -> None:
        parsed = pdf_core.parse_stream(
            b"/Pattern cs /P1 scn 10 10 80 40 re f\n",
            stream_xref=17,
        )

        self.assertEqual(len(parsed.paths), 1)
        state = parsed.paths[0].graphics_state
        self.assertEqual(state.fill_color_space, "Pattern")
        self.assertEqual(state.fill_pattern, "P1")

    def test_gradient_pattern_can_be_owned_by_the_form_stream(self) -> None:
        inventory = SimpleNamespace(resource_owners={59: {96}})
        path = SimpleNamespace(
            stream_xref=59,
            graphics_state=SimpleNamespace(fill_pattern="R58"),
        )

        def resources(_document, owner, kind):
            self.assertEqual(kind, "Pattern")
            return {"R58": 58} if owner == 59 else {}

        with patch(
            "pdf2pptx_harness.recovery.pdf_gradient.pdf_core.resource_references",
            side_effect=resources,
        ):
            pattern_xref, owners = _pattern_xref(object(), inventory, path)

        self.assertEqual(pattern_xref, 58)
        self.assertEqual(owners, [59, 96])

    def test_gradient_only_path_is_not_discarded_as_transparent(self) -> None:
        gradient = {
            "type": "linear_gradient",
            "angle_deg": 0.0,
            "stops": [
                {"position": 0.0, "color": "#FF0000", "alpha": 1.0},
                {"position": 1.0, "color": "#0000FF", "alpha": 1.0},
            ],
        }
        scene, report = geometry_graph_to_scene(
            {
                "source_pdf": "input.pdf",
                "page_number": 1,
                "page": {"bbox_pt": [0.0, 0.0, 100.0, 100.0]},
                "nodes": [
                    {
                        "id": "gradient-path",
                        "kind": "path",
                        "z": 1.0,
                        "geometry": [
                            {"op": "rect", "rect": [10.0, 10.0, 90.0, 90.0]}
                        ],
                        "style": {
                            "paint": "f",
                            "fill": None,
                            "stroke": None,
                            "gradient": gradient,
                        },
                    }
                ],
            }
        )

        self.assertFalse(report["warnings"])
        self.assertEqual(len(scene["objects"]), 1)
        self.assertEqual(scene["objects"][0]["style"]["gradient"], gradient)

    def test_exponential_gradient_is_sampled_and_evaluated(self) -> None:
        spec = {
            "type": 2,
            "domain": [0.0, 1.0],
            "c0": [1.0, 0.0, 0.0],
            "c1": [0.0, 0.0, 1.0],
            "exponent": 2.0,
        }

        self.assertEqual(len(_knots(spec)), 17)
        self.assertEqual(_evaluate(spec, 0.5), [0.75, 0.0, 0.25])

    def test_scene_renderer_writes_native_gradient_and_font_properties(self) -> None:
        scene = {
            "canvas": {
                "view_box": [0.0, 0.0, 100.0, 100.0],
                "slide_size_pt": [100.0, 100.0],
            },
            "objects": [
                {
                    "id": "gradient-rect",
                    "type": "preset_shape",
                    "preset": "RECTANGLE",
                    "bbox": [10.0, 10.0, 90.0, 50.0],
                    "z": 1.0,
                    "style": {
                        "gradient": {
                            "type": "linear_gradient",
                            "angle_deg": 90.0,
                            "stops": [
                                {"position": 0.0, "color": "#FF0000", "alpha": 1.0},
                                {"position": 1.0, "color": "#0000FF", "alpha": 0.5},
                            ],
                        },
                        "line": {"color": "none"},
                    },
                },
                {
                    "id": "source-text",
                    "type": "text",
                    "bbox": [10.0, 60.0, 90.0, 80.0],
                    "z": 2.0,
                    "text": "保留文本",
                    "source_text_raw": "保留文本",
                    "text_style": {
                        "font": "Microsoft Ya Hei",
                        "size_pt": 12.0,
                        "align": "LEFT",
                        "vertical": "TOP",
                        "margin_pt": 0.0,
                        "character_spacing_pt": 0.25,
                    },
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "result.pptx"
            SceneRenderer(scene, root / "scene.json").render(output)
            with zipfile.ZipFile(output) as archive:
                xml = archive.read("ppt/slides/slide1.xml").decode("utf-8")

        self.assertIn("<a:gradFill", xml)
        self.assertIn('ang="5400000"', xml)
        self.assertIn('<a:gs pos="100000">', xml)
        self.assertIn('<a:alpha val="50000"', xml)
        self.assertIn('spc="25"', xml)
        self.assertIn('<a:ea typeface="Microsoft Ya Hei"', xml)
        self.assertIn('<a:cs typeface="Microsoft Ya Hei"', xml)
        self.assertIn("保留文本", xml)

    def test_packaged_fontconfig_is_used_by_subprocesses(self) -> None:
        environment = fontconfig_environment({"PATH": "/usr/bin"})
        config = Path(environment["FONTCONFIG_FILE"])

        self.assertTrue(config.is_file())
        self.assertTrue("resources/fontconfig/fonts.conf" in config.as_posix()
                        or "resources/fontconfig/fonts.conf" in config.read_text())


if __name__ == "__main__":
    unittest.main()
