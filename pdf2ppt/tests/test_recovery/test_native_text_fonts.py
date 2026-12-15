from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fitz
import fontTools

from pdf2pptx_harness.orchestration.reconstruct import _recovery_warnings
from pdf2pptx_harness.recovery.native_text import (
    _audit_and_repair_span,
    _canonical_font_name,
    _family_from_embedded_name,
    _family_from_postscript_name,
    _native_text_layout,
    _resolve_font_records,
    _resolved_powerpoint_family,
    _trace_bucket,
    rasterize_unreliable_text_spans,
)


class _FakeEmbeddedFont:
    def __init__(self, glyphs: dict[int, int] | None = None) -> None:
        self._glyphs = glyphs or {}

    def has_glyph(self, codepoint: int) -> int:
        return self._glyphs.get(codepoint, 0)


def _font_record(
    xref: int,
    pdf_font: str,
    *,
    glyphs: dict[int, int] | None = None,
    reverse_cmap: dict[int, int] | None = None,
    family: str | None = "Embedded Family",
    standard: bool = False,
) -> dict[str, object]:
    return {
        "xref": xref,
        "pdf_font": pdf_font,
        "powerpoint_family": family,
        "standard_font_exempt": standard,
        "_font": _FakeEmbeddedFont(glyphs),
        "_reverse_cmap": reverse_cmap or {},
    }


def _span(character: str, *, font: str = "CustomSubset") -> dict[str, object]:
    return {
        "font": font,
        "size": 12.0,
        "bbox": [10.0, 10.0, 20.0, 24.0],
        "chars": [
            {
                "c": character,
                "origin": [10.0, 20.0],
                "bbox": [10.0, 10.0, 16.0, 24.0],
            }
        ],
    }


def _trace_index(*, font: str = "CustomSubset", glyph_id: int = 89):
    origin = [10.0, 20.0]
    return {
        _trace_bucket(origin): [
            {
                "font": font,
                "size": 12.0,
                "unicode": 0xFFFD,
                "glyph_id": glyph_id,
                "origin": origin,
                "bbox": [10.0, 10.0, 16.0, 24.0],
                "seqno": 7,
            }
        ]
    }


class NativeTextFontTests(unittest.TestCase):
    def test_fonttools_is_a_declared_runtime_dependency(self) -> None:
        self.assertTrue(fontTools.__version__)

    def test_pdf_baseline_and_advance_are_compensated(self) -> None:
        span = {
            "size": 12.0,
            "bbox": [10.0, 10.0, 20.0, 24.0],
            "origin": [10.0, 20.0],
            "ascender": 0.7,
            "descender": -0.2,
        }
        face = {
            "family": "Compatible Face",
            "units_per_em": 1000.0,
            "ascender": 0.95,
            "descender": -0.25,
            "cmap": {ord("A"): "A", ord("B"): "B"},
            "metrics": {"A": (500, 0), "B": (500, 0)},
        }

        with patch(
            "pdf2pptx_harness.recovery.native_text._local_font_face",
            return_value=face,
        ):
            bbox, layout = _native_text_layout(
                span,
                "AB",
                family="Source Family",
                bold=False,
                italic=False,
                direction=[1.0, 0.0],
            )

        self.assertAlmostEqual(bbox[1], 20.0 - 0.95 * 12.0)
        self.assertAlmostEqual(bbox[3], 20.0 + 0.25 * 12.0 + 0.48)
        self.assertAlmostEqual(layout["character_spacing_pt"], -2.0)
        self.assertTrue(layout["baseline_compensated"])

    def test_unreliable_math_crop_replaces_text_and_retains_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "input.pdf"
            document = fitz.open()
            page = document.new_page(width=100, height=50)
            page.insert_text((10, 20), "x=1", fontsize=12)
            document.save(pdf_path)
            document.close()
            objects = [
                {
                    "id": "NATIVE_TEXT_0000",
                    "type": "text",
                    "bbox": [10.0, 8.0, 30.0, 22.0],
                    "text": "x=1",
                    "source_text_raw": "x=1",
                    "text_style": {
                        "source_pdf_font": "CambriaMath",
                        "pdf_text_layout": {
                            "source_bbox": [10.0, 8.0, 30.0, 22.0]
                        },
                    },
                }
            ]
            report = {
                "glyph_audit": {
                    "unreliable_mapping_records": [
                        {"object_id": "NATIVE_TEXT_0000"}
                    ]
                }
            }

            remaining, layers, audit = rasterize_unreliable_text_spans(
                pdf_path,
                objects,
                report,
                root / "assets" / "text_fallback",
                run_dir=root,
            )

            self.assertEqual(remaining, [])
            self.assertEqual(layers[0]["source_object_ids"], [objects[0]["id"]])
            self.assertEqual(layers[0]["source_text_objects"][0]["text"], "x=1")
            self.assertTrue((root / layers[0]["path"]).is_file())
            self.assertEqual(audit["retained_text_object_count"], 0)
            self.assertEqual(audit["removed_text_object_count"], 1)
            self.assertEqual(objects[0]["text"], "x=1")

    def test_font_resolution_prefers_exact_then_unique_longest_prefix(self) -> None:
        records = [
            _font_record(11, "Cambria"),
            _font_record(85, "TimesNewRomanPS-BoldItalicMT"),
        ]

        exact = _resolve_font_records("Cambria", records)
        truncated = _resolve_font_records("TimesNewRomanPS-BoldItal", records)

        self.assertEqual(exact["status"], "exact_unique")
        self.assertEqual(exact["selected_xref"], 11)
        self.assertEqual(truncated["status"], "longest_prefix_unique")
        self.assertEqual(truncated["selected_xref"], 85)
        self.assertEqual(
            _canonical_font_name("TimesNewRomanPS-BoldItal"), "Times New Roman"
        )

    def test_styled_postscript_names_resolve_to_office_families(self) -> None:
        cases = {
            "XAMWPM+CascadiaCodeRoman-Bold": "Cascadia Code",
            "AptosDisplay-BoldItalic": "Aptos Display",
            "SourceSans3-Regular": "Source Sans 3",
            "IBM-Plex-Sans-SemiBold": "IBM Plex Sans",
        }
        for postscript_name, expected in cases.items():
            with self.subTest(postscript_name=postscript_name):
                self.assertEqual(
                    _family_from_postscript_name(postscript_name), expected
                )
                self.assertEqual(_canonical_font_name(postscript_name), expected)

    def test_duplicate_exact_font_programs_remain_ambiguous(self) -> None:
        records = [_font_record(21, "Cambria"), _font_record(32, "Cambria")]

        resolution = _resolve_font_records("Cambria", records)

        self.assertEqual(resolution["status"], "exact_ambiguous")
        self.assertEqual(resolution["candidate_xrefs"], [21, 32])
        self.assertIsNone(resolution["selected_xref"])

    def test_embedded_family_resolution_is_not_cairo_specific(self) -> None:
        record = _font_record(
            9,
            "OpaqueSubset-9",
            family="Nimbus Roman No9 L",
        )
        resolution = _resolve_font_records("OpaqueSubset-9", [record])

        self.assertEqual(
            _resolved_powerpoint_family("OpaqueSubset-9", resolution),
            "Nimbus Roman No9 L",
        )
        self.assertEqual(
            _family_from_embedded_name("Nimbus Roman No9 L Bold Italic"),
            "Nimbus Roman No9 L",
        )
        self.assertEqual(
            _family_from_embedded_name("Times New Roman Regular"),
            "Times New Roman",
        )

    def test_unique_reverse_cmap_repairs_wrong_raw_unicode(self) -> None:
        record = _font_record(
            18,
            "CustomSubset",
            glyphs={ord("v"): 89},
            reverse_cmap={89: ord("v")},
        )

        text, audit = _audit_and_repair_span(
            _span("Y"),
            object_id="NATIVE_TEXT_0001",
            source_span_index=0,
            font_records=[record],
            trace_index=_trace_index(glyph_id=89),
        )

        self.assertEqual(text, "v")
        self.assertEqual(len(audit["auto_repairs"]), 1)
        self.assertEqual(audit["auto_repairs"][0]["raw_codepoint"], "U+0059")
        self.assertEqual(audit["auto_repairs"][0]["recovered_codepoint"], "U+0076")
        self.assertFalse(audit["unreliable_characters"])

    def test_missing_or_nonunique_reverse_mapping_is_never_guessed(self) -> None:
        raw = "\u0ddc"
        records = [
            _font_record(21, "CustomSubset"),
            _font_record(32, "CustomSubset", reverse_cmap={3548: ord("x")}),
        ]

        text, audit = _audit_and_repair_span(
            _span(raw),
            object_id="NATIVE_TEXT_0001",
            source_span_index=0,
            font_records=records,
            trace_index=_trace_index(glyph_id=3548),
        )

        self.assertEqual(text, raw)
        self.assertFalse(audit["auto_repairs"])
        self.assertEqual(len(audit["unreliable_characters"]), 1)
        self.assertEqual(audit["font_resolution"]["status"], "exact_ambiguous")

    def test_standard_times_font_is_exempt_from_subset_cmap_alarm(self) -> None:
        record = _font_record(
            85,
            "TimesNewRomanPS-BoldItalicMT",
            family="Times New Roman",
            standard=True,
        )

        text, audit = _audit_and_repair_span(
            _span("T", font="TimesNewRomanPS-BoldItal"),
            object_id="NATIVE_TEXT_0001",
            source_span_index=0,
            font_records=[record],
            trace_index=_trace_index(
                font="TimesNewRomanPS-BoldItalicMT", glyph_id=55
            ),
        )

        self.assertEqual(text, "T")
        self.assertTrue(audit["standard_font_exempt"])
        self.assertFalse(audit["auto_repairs"])
        self.assertFalse(audit["unreliable_characters"])
        self.assertEqual(audit["powerpoint_family"], "Times New Roman")

    def test_unpainted_space_does_not_create_a_false_glyph_alarm(self) -> None:
        record = _font_record(18, "CustomSubset")

        text, audit = _audit_and_repair_span(
            _span(" "),
            object_id="NATIVE_TEXT_0001",
            source_span_index=0,
            font_records=[record],
            trace_index={},
        )

        self.assertEqual(text, " ")
        self.assertEqual(audit["trace_miss_count"], 1)
        self.assertFalse(audit["unreliable_characters"])

    def test_multi_codepoint_raw_character_is_preserved_and_audited(self) -> None:
        record = _font_record(18, "CustomSubset")

        text, audit = _audit_and_repair_span(
            _span("fi"),
            object_id="NATIVE_TEXT_0001",
            source_span_index=0,
            font_records=[record],
            trace_index={},
        )

        self.assertEqual(text, "fi")
        self.assertEqual(len(audit["unreliable_characters"]), 1)
        self.assertEqual(
            audit["unreliable_characters"][0]["reason"],
            "raw_character_is_not_one_codepoint",
        )

    def test_unreliable_mapping_requires_explicit_review_acceptance(self) -> None:
        warnings = _recovery_warnings(
            {
                "native_text": {
                    "glyph_audit": {
                        "unreliable_mapping_span_count": 17,
                        "unreliable_mapping_character_count": 22,
                    }
                }
            }
        )

        self.assertEqual(len(warnings), 1)
        self.assertEqual(
            warnings[0]["code"], "native_text_unreliable_embedded_mapping"
        )
        self.assertFalse(warnings[0]["requires_acceptance"])
        self.assertIn("17 visible", warnings[0]["message"])
        self.assertIn("22 character", warnings[0]["message"])

    def test_raster_fallback_warning_preserves_semantic_review_signal(self) -> None:
        warnings = _recovery_warnings(
            {
                "native_text": {
                    "glyph_audit": {
                        "unreliable_mapping_span_count": 4,
                        "unreliable_mapping_character_count": 12,
                    },
                    "raster_fallback": {
                        "rasterized_object_count": 4,
                        "removed_text_object_count": 4,
                    },
                }
            }
        )

        self.assertEqual(len(warnings), 1)
        self.assertIn("4 source-PDF crop(s)", warnings[0]["message"])
        self.assertIn("4 replaced source-text object(s)", warnings[0]["message"])
        self.assertFalse(warnings[0]["requires_acceptance"])


if __name__ == "__main__":
    unittest.main()
