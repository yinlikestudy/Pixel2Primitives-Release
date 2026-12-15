from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fitz


REPOSITORY = Path(__file__).resolve().parents[1]
GENERATOR = REPOSITORY / "scripts" / "generate_synthetic_cases.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SyntheticGeneratorTests(unittest.TestCase):
    def _generate(self, output: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(GENERATOR), "--output-dir", str(output), *extra],
            cwd=REPOSITORY,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_fixture_is_deterministic_single_page_and_covers_contract(self) -> None:
        with tempfile.TemporaryDirectory() as raw_temp:
            root = Path(raw_temp)
            first = root / "first"
            second = root / "second"
            first_result = self._generate(first)
            second_result = self._generate(second)
            self.assertEqual(first_result.returncode, 0, first_result.stdout + first_result.stderr)
            self.assertEqual(second_result.returncode, 0, second_result.stdout + second_result.stderr)

            first_pdf = first / "mixed_features.pdf"
            second_pdf = second / "mixed_features.pdf"
            first_manifest = json.loads((first / "synthetic_manifest.json").read_text(encoding="utf-8"))
            second_manifest = json.loads((second / "synthetic_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(first_pdf.read_bytes(), second_pdf.read_bytes())
            self.assertEqual(first_manifest, second_manifest)
            self.assertEqual(first_manifest["files"][0]["sha256"], _sha256(first_pdf))
            self.assertNotIn(str(root), json.dumps(first_manifest))

            feature_kinds = {item["kind"] for item in first_manifest["features"]}
            self.assertEqual(
                feature_kinds,
                {"shape", "dash", "arrow", "text", "image", "crop", "formula"},
            )

            with fitz.open(first_pdf) as document:
                self.assertEqual(document.page_count, 1)
                self.assertFalse(document.needs_pass)
                page = document[0]
                self.assertEqual([page.rect.width, page.rect.height], [720.0, 405.0])
                text = page.get_text()
                for expected in ("independent span", "Bold 17 pt", "italic baseline", "ROTATED"):
                    self.assertIn(expected, text)

                drawings = page.get_drawings()
                dash_records = [item for item in drawings if item.get("dashes") not in {None, "[] 0"}]
                self.assertGreaterEqual(len(dash_records), 3)
                self.assertTrue(any("7" in str(item["dashes"]) for item in dash_records))
                self.assertTrue(any("5" in str(item["dashes"]) and "1" in str(item["dashes"]) for item in dash_records))
                self.assertTrue(any(item.get("fill") is not None for item in drawings))
                self.assertTrue(any(item.get("color") is not None for item in drawings))

                image_placements = page.get_image_info()
                self.assertGreaterEqual(len(image_placements), 2)
                svg = page.get_svg_image(text_as_path=False)
                self.assertIn("clip-path=", svg)
                self.assertIn("<image", svg)

    def test_existing_outputs_require_explicit_force(self) -> None:
        with tempfile.TemporaryDirectory() as raw_temp:
            output = Path(raw_temp) / "suite"
            first = self._generate(output)
            before = _sha256(output / "mixed_features.pdf")
            refused = self._generate(output)
            rebuilt = self._generate(output, "--force")

            self.assertEqual(first.returncode, 0)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("refusing to overwrite", refused.stdout)
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stdout + rebuilt.stderr)
            self.assertEqual(before, _sha256(output / "mixed_features.pdf"))


if __name__ == "__main__":
    unittest.main()
