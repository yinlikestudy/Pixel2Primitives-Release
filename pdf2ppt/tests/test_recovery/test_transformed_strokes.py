from __future__ import annotations

import unittest

from pdf2pptx_harness.extraction import pdf_core
from pdf2pptx_harness.recovery.service import _transformed_stroke_style


class TransformedStrokeTests(unittest.TestCase):
    def test_direct_form_scale_preserves_existing_effective_width(self) -> None:
        parsed = pdf_core.parse_stream(
            b"/R106 gs\n0.685054 w\n10.433 M\n"
            b"3979.59 7065.48 m\n3979.59 6938.71 l\nS\n",
            9,
        )

        override, audit = _transformed_stroke_style(
            parsed.paths[0], pdf_core.Matrix(0.1, 0.0, 0.0, -0.1)
        )

        self.assertAlmostEqual(override["width_pt"], 0.0685054, places=9)
        self.assertEqual(audit["status"], "applied")
        self.assertEqual(audit["anisotropy_ratio"], 1.0)
        self.assertEqual(audit["warnings"], [])
        self.assertEqual(parsed.paths[0].graphics_state.ext_gstate, "R106")
        self.assertAlmostEqual(parsed.paths[0].graphics_state.miter_limit, 10.433)

    def test_nested_cm_uses_normal_width_instead_of_raw_pymupdf_width(self) -> None:
        parsed = pdf_core.parse_stream(
            b"/R106 gs\n0.678569 w\n4 M\nq\n"
            b"0.829177 0.303645 0.829177 -0.303645 0 0 cm\n"
            b"13772.7 6394.02 m\n13925.6 6394.02 l\n"
            b"13925.6 6241.12 l\n13772.7 6241.12 l\nh\n"
            b"13772.7 6394.02 m\nS\nQ\n",
            9,
        )

        override, audit = _transformed_stroke_style(
            parsed.paths[0],
            pdf_core.Matrix(0.1, 0.0, 0.0, -0.1),
            pymupdf_width=0.6785690188407898,
        )

        self.assertAlmostEqual(override["width_pt"], 0.03869581, places=7)
        self.assertGreater(audit["anisotropy_ratio"], 2.7)
        self.assertEqual(audit["sample_count"], 4)
        self.assertEqual(
            [item["code"] for item in audit["warnings"]],
            ["anisotropic_stroke_transform_approximated"],
        )
        self.assertLess(override["width_pt"], audit["pymupdf_width_pt"] / 10.0)

    def test_q_and_Q_restore_all_stroke_graphics_state(self) -> None:
        parsed = pdf_core.parse_stream(
            b"2 w\nq\n4 w\n2 J\n1 j\n[3 2 1] 0.5 d\n"
            b"2 0 0 1 0 0 cm\n0 0 m\n10 0 l\nS\nQ\n"
            b"0 0 m\n10 0 l\nS\n",
            17,
        )

        nested, restored = parsed.paths
        self.assertEqual(nested.graphics_state.raw_line_width, 4.0)
        self.assertEqual(nested.graphics_state.line_cap, 2)
        self.assertEqual(nested.graphics_state.line_join, 1)
        self.assertEqual(nested.graphics_state.dash_array, (3.0, 2.0, 1.0))
        self.assertEqual(nested.graphics_state.dash_phase, 0.5)
        self.assertEqual(nested.graphics_state.ctm, pdf_core.Matrix(2, 0, 0, 1, 0, 0))
        self.assertEqual(restored.graphics_state.raw_line_width, 2.0)
        self.assertIsNone(restored.graphics_state.line_cap)
        self.assertIsNone(restored.graphics_state.dash_array)
        self.assertEqual(restored.graphics_state.ctm, pdf_core.Matrix())

    def test_unresolved_extgstate_causes_conservative_width_fallback(self) -> None:
        parsed = pdf_core.parse_stream(
            b"2 w\n/Unknown gs\n0 0 m\n10 0 l\nS\n", 3
        )

        override, audit = _transformed_stroke_style(
            parsed.paths[0], pdf_core.Matrix(0.25, 0, 0, 0.25)
        )

        self.assertEqual(override, {})
        self.assertEqual(audit["status"], "fallback")
        self.assertEqual(audit["reason"], "missing_explicit_line_width")
        self.assertEqual(audit["ext_gstate"], "Unknown")

    def test_uniform_dash_transform_scales_array_and_phase_with_width(self) -> None:
        parsed = pdf_core.parse_stream(
            b"1 w\n[3 2 1] 0.5 d\n0 0 m\n10 0 l\nS\n", 5
        )

        override, audit = _transformed_stroke_style(
            parsed.paths[0], pdf_core.Matrix(0.1, 0, 0, -0.1)
        )

        self.assertAlmostEqual(override["width_pt"], 0.1)
        self.assertEqual(override["dashes"], "[0.3 0.2 0.1] 0.05")
        self.assertEqual(audit["dash_transform"], "uniform_scale")

    def test_anisotropic_dash_is_not_silently_reduced_to_one_scale(self) -> None:
        parsed = pdf_core.parse_stream(
            b"1 w\n[3 2] 0 d\n0 0 m\n10 0 l\nS\n", 6
        )

        override, audit = _transformed_stroke_style(
            parsed.paths[0], pdf_core.Matrix(2, 0, 0, 1)
        )

        self.assertAlmostEqual(override["width_pt"], 1.0)
        self.assertNotIn("dashes", override)
        self.assertEqual(audit["dash_transform"], "fallback_nonuniform")
        self.assertEqual(
            {item["code"] for item in audit["warnings"]},
            {
                "anisotropic_stroke_transform_approximated",
                "anisotropic_dash_transform_not_representable",
            },
        )


if __name__ == "__main__":
    unittest.main()
