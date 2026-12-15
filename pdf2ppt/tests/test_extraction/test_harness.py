from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import fitz


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pdf2pptx_harness.extraction import case_data as data  # noqa: E402
from pdf2pptx_harness.extraction import pdf_core as core  # noqa: E402


def make_sample(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=240, height=160)
    page.draw_rect(fitz.Rect(20, 20, 100, 70), color=(0, 0, 0), fill=(0.9, 0.9, 1), width=1)
    page.draw_line(fitz.Point(100, 45), fitz.Point(180, 45), color=(0, 0, 0), width=2)
    shape = page.new_shape()
    shape.draw_polyline([fitz.Point(180, 40), fitz.Point(195, 45), fitz.Point(180, 50), fitz.Point(180, 40)])
    shape.finish(fill=(0, 0, 0))
    shape.commit()
    # A filled vector primitive stands in for one outlined formula glyph.
    page.draw_circle(fitz.Point(145, 110), 18, color=None, fill=(0, 0, 0))
    page.insert_text(fitz.Point(15, 145), "native text", fontsize=9)
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False)
    pixmap.clear_with(0xFFCC00)
    page.insert_image(fitz.Rect(200, 100, 230, 130), pixmap=pixmap)
    document.save(path)
    document.close()


def make_clip_sample(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=200, height=100)
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(
        xref,
        b"q\n20 20 m 40 20 l 40 40 l 20 40 l h W n\n0 0 200 100 re f\nQ\n",
    )
    page.set_contents(xref)
    document.save(path)
    document.close()


def make_shared_form_sample(path: Path, temporary_root: Path) -> None:
    source_path = temporary_root / "form_source.pdf"
    source = fitz.open()
    source_page = source.new_page(width=50, height=50)
    source_page.draw_rect(fitz.Rect(5, 5, 45, 45), color=(0, 0, 0), fill=(1, 0, 0))
    source.save(source_path)
    source.close()

    source = fitz.open(source_path)
    document = fitz.open()
    page = document.new_page(width=200, height=100)
    page.show_pdf_page(fitz.Rect(0, 0, 100, 100), source, 0)
    page.show_pdf_page(fitz.Rect(100, 0, 200, 100), source, 0)
    document.save(path)
    document.close()
    source.close()


def make_embedded_q_path_sample(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=100, height=100)
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(
        xref,
        (
            b"q\n2 0 0 2 0 0 cm\n"
            b"5 5 m 10 5 l 10 10 l 5 10 l h\nq\n1 0 0 rg f\nQ\n"
            b"20 20 m 25 20 l 25 25 l 20 25 l h\n0 0 1 rg f\nQ\n"
        ),
    )
    page.set_contents(xref)
    document.save(path)
    document.close()


class HarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.pdf = self.root / "sample.pdf"
        self.case = self.root / "case"
        make_sample(self.pdf)
        data.initialize_case(self.pdf, self.case)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def mark_case_complete_with_all_shapes(self) -> None:
        state = data.read_json(self.case / "selection_state.json")
        state["shape_ids"] = sorted(data.target_ids(self.case))
        state["formula_confirmed_ids"] = []
        state["unreviewed_ids"] = []
        state["unresolved"] = []
        state["clean_review_streak"] = 2
        state["status"] = "complete"
        data.write_json(self.case / "selection_state.json", state)

    def test_inventory_has_stable_target_paths_and_svg(self) -> None:
        inventory = data.read_json(self.case / "elements.json")
        self.assertEqual(inventory["target_count"], 4)
        self.assertEqual(inventory["drawing_match"]["pymupdf_target_count"], 4)
        self.assertFalse(inventory["drawing_match"]["unmatched_element_ids"])
        self.assertFalse(inventory["drawing_match"]["unmatched_pymupdf_drawings"])
        self.assertEqual(set(inventory["target_types"]), {"f", "s", "fs"})
        targets = [element for element in inventory["elements"] if element["target"]]
        self.assertEqual([item["element_id"] for item in targets], [f"E{index:06d}" for index in range(1, 5)])
        self.assertTrue(all(item["raw_content_base64"] for item in targets))
        self.assertTrue(all(item["instances"][0]["svg_path"] for item in targets))
        document = fitz.open(self.case / "input.pdf")
        try:
            records = core.collect_records(document)
            self.assertEqual(sum(record.path.drawing_type in data.TARGET_TYPES for record in records.values()), 4)
        finally:
            document.close()

    def test_removing_path_preserves_embedded_graphics_state_operator(self) -> None:
        source = self.root / "embedded-q.pdf"
        output = self.root / "embedded-q-rewritten.pdf"
        make_embedded_q_path_sample(source)
        with fitz.open(source) as document:
            records = core.collect_records(document)
            ordered = sorted(records.values(), key=lambda item: item.path.start)
            self.assertEqual(len(ordered), 2)
            retained_bbox = list(ordered[1].instances[0].bbox)
            removed_id = ordered[0].path.path_id

        core.save_rewritten(source, output, {removed_id})

        with fitz.open(output) as document:
            drawings = document[0].get_drawings()
            self.assertEqual(len(drawings), 1)
            self.assertEqual(
                [round(float(value), 4) for value in drawings[0]["rect"]],
                [round(float(value), 4) for value in retained_bbox],
            )

    def test_all_paint_operators_are_neutralized_at_equal_length_inside_nested_q(self) -> None:
        for paint in sorted(core.PAINT_OPERATORS):
            with self.subTest(paint=paint):
                source = (
                    b"q\n"
                    b"5 5 m 10 5 l 10 10 l 5 10 l h\n"
                    b"q\n0 0 0 rg 1 w\n"
                    + paint
                    + b"\nQ\nQ\n"
                )
                parsed = core.parse_stream(source, 17)
                self.assertEqual(len(parsed.paths), 1)
                rewritten = bytearray(source)
                core._neutralize_path_paint(rewritten, parsed.paths[0])
                self.assertEqual(len(rewritten), len(source))
                self.assertTrue(core._graphics_state_balance([(17, bytes(rewritten))])["balanced"])
                reparsed = core.parse_stream(bytes(rewritten), 17)
                self.assertEqual(reparsed.paths[0].paint, "n")
                self.assertEqual(rewritten.count(b"q"), source.count(b"q"))
                self.assertEqual(rewritten.count(b"Q"), source.count(b"Q"))

    def test_graphics_state_balance_is_token_aware_and_order_sensitive(self) -> None:
        balanced = core._graphics_state_balance(
            [
                (1, b"q\n(q Q) /q /Q <7151> % Q is a comment\n"),
                (2, b"Q\n"),
            ]
        )
        self.assertTrue(balanced["balanced"])
        self.assertEqual((balanced["q_count"], balanced["Q_count"]), (1, 1))

        underflow = core._graphics_state_balance([(3, b"Q q")])
        self.assertFalse(underflow["balanced"])
        self.assertEqual(underflow["final_depth"], 0)
        self.assertEqual(underflow["minimum_depth"], -1)
        self.assertEqual(underflow["underflows"], [{"xref": 3, "offset": 0}])

    def test_graphics_state_audit_covers_only_reachable_forms(self) -> None:
        source = self.root / "forms.pdf"
        document = fitz.open()
        page = document.new_page(width=100, height=100)

        reached = document.get_new_xref()
        document.update_object(
            reached,
            "<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] /Resources << >> >>",
        )
        document.update_stream(reached, b"Q\n0 0 5 5 re f\n")
        unreachable = document.get_new_xref()
        document.update_object(
            unreachable,
            "<< /Type /XObject /Subtype /Form /BBox [0 0 10 10] /Resources << >> >>",
        )
        document.update_stream(unreachable, b"Q\n")
        contents = document.get_new_xref()
        document.update_object(contents, "<<>>")
        document.update_stream(contents, b"q\n/FmReached Do\nQ\n")
        page.set_contents(contents)
        document.xref_set_key(
            page.xref,
            "Resources",
            f"<< /XObject << /FmReached {reached} 0 R >> >>",
        )
        document.save(source)
        document.close()

        with fitz.open(source) as reopened:
            audit = core.graphics_state_audit(reopened)
        self.assertFalse(audit["ok"])
        self.assertEqual([item["xref"] for item in audit["forms"]], [reached])
        self.assertFalse(audit["forms"][0]["balanced"])
        self.assertTrue(audit["pages"][0]["balanced"])

    def test_clip_covering_fill_uses_effective_visible_bbox(self) -> None:
        clip_pdf = self.root / "clip.pdf"
        clip_case = self.root / "clip_case"
        make_clip_sample(clip_pdf)
        data.initialize_case(clip_pdf, clip_case)
        elements = data.elements_index(clip_case)
        clip = next(item for item in elements.values() if item["drawing_type"] == "clip")
        supply = elements[clip["clip_companion_element_ids"][0]]
        instance = supply["instances"][0]
        self.assertEqual(supply["clip_owner_element_ids"], [clip["element_id"]])
        self.assertEqual(instance["effective_geometry"], "clip_outline")
        self.assertLess(instance["area"], 1000)
        self.assertGreater(data.rect_area(instance["raw_paint_bbox"]), 10000)
        group = data.create_group(clip_case, 0, [15, 55, 45, 85], "intersecting", {"f"}, None)
        self.assertIn(supply["element_id"], group["element_ids"])

    def test_shared_form_partial_bbox_is_reported_unresolved(self) -> None:
        shared_pdf = self.root / "shared.pdf"
        shared_case = self.root / "shared_case"
        make_shared_form_sample(shared_pdf, self.root)
        data.initialize_case(shared_pdf, shared_case)
        elements = data.elements_index(shared_case)
        element = next(item for item in elements.values() if item["target"])
        self.assertEqual(len(element["instances"]), 2)
        group = data.create_group(shared_case, 0, [0, 0, 100, 100], "contained", {"fs"}, None)
        self.assertEqual(group["element_ids"], [element["element_id"]])
        self.assertFalse(group["matches"][0]["all_instances_matched"])
        regions = [{"page": 0, "bbox": [0, 0, 100, 100], "mode": "contained", "tolerance": 0, "types": ["fs"]}]
        mapped, unresolved = data.map_regions(regions, elements)
        self.assertFalse(mapped)
        self.assertEqual(unresolved[0]["element_id"], element["element_id"])

    def test_drawing_match_is_diagnostic_by_default_and_strict_on_request(self) -> None:
        self.mark_case_complete_with_all_shapes()
        inventory = data.read_json(self.case / "elements.json")
        drawing_match = inventory["drawing_match"]
        drawing_match["pymupdf_target_count"] -= 1
        drawing_match["unmatched_element_ids"] = [
            next(element["element_id"] for element in inventory["elements"] if element["target"])
        ]
        drawing_match["unmatched_pymupdf_drawings"] = []
        data.write_json(self.case / "elements.json", inventory)

        report = data.validate_case(self.case)
        self.assertTrue(report["valid"], report)
        self.assertFalse(report["enforcement"]["enforce_pymupdf_drawing_match"])
        self.assertTrue(report["drawing_diagnostics"]["count_mismatch"])
        self.assertTrue(report["drawing_diagnostics"]["unmatched_element_ids"])
        self.assertTrue(any("diagnostic only" in warning for warning in report["warnings"]))
        self.assertEqual(data.read_json(self.case / "validation.json")["drawing_diagnostics"], report["drawing_diagnostics"])

        strict_report = data.validate_case(self.case, enforce_pymupdf_drawing_match=True)
        self.assertFalse(strict_report["valid"])
        self.assertTrue(strict_report["enforcement"]["enforce_pymupdf_drawing_match"])
        self.assertTrue(any("target instance count" in error for error in strict_report["errors"]))
        self.assertTrue(any("one-to-one" in error for error in strict_report["errors"]))

    def test_shape_passthrough_is_warning_by_default_and_can_be_strict(self) -> None:
        self.mark_case_complete_with_all_shapes()
        document = data.read_json(self.case / "document.json")
        document["source_content"]["native_text_chars"] += 1
        document["source_content"]["visible_image_blocks"] += 1
        data.write_json(self.case / "document.json", document)

        report = data.validate_case(self.case)
        self.assertTrue(report["valid"], report)
        self.assertTrue(report["enforcement"]["passthrough_errors_are_warnings"])
        self.assertEqual(sum("shape_only did not preserve source" in item for item in report["warnings"]), 2)

        strict_report = data.validate_case(self.case, passthrough_errors_are_warnings=False)
        self.assertFalse(strict_report["valid"])
        self.assertFalse(strict_report["enforcement"]["passthrough_errors_are_warnings"])
        self.assertEqual(sum("shape_only did not preserve source" in item for item in strict_report["errors"]), 2)


if __name__ == "__main__":
    unittest.main()
