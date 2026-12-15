#!/usr/bin/env python3
"""Generate a deterministic, single-page PDF2PPTX harness fixture.

The generated PDF is intentionally small but exercises the source constructs
that the harness must keep separate: editable vector shapes, custom dashes,
filled and line-plus-head arrows, independent text spans, repeated image
placements, an axis-aligned image clip, and path-only formula-like geometry.
No generated artifact is meant to be committed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any, Sequence

import fitz
from PIL import Image, ImageDraw


FORMAT = "pdf2pptx-synthetic-suite-v1"
PDF_NAME = "mixed_features.pdf"
MANIFEST_NAME = "synthetic_manifest.json"
PAGE_SIZE_PT = (720.0, 405.0)


FEATURES: list[dict[str, Any]] = [
    {
        "id": "basic-shapes",
        "kind": "shape",
        "bbox_pt": [24.0, 35.0, 215.0, 185.0],
        "expect": "fill-only, stroke-only, fill+stroke, curve, and even-odd compound paths",
    },
    {
        "id": "custom-dashes",
        "kind": "dash",
        "bbox_pt": [245.0, 55.0, 440.0, 135.0],
        "expect": "even and odd dash arrays, non-zero phase, butt and round caps",
    },
    {
        "id": "editable-arrows",
        "kind": "arrow",
        "bbox_pt": [470.0, 55.0, 700.0, 165.0],
        "expect": "compound filled shaft+head and separate line+triangle arrow",
    },
    {
        "id": "native-text-spans",
        "kind": "text",
        "bbox_pt": [24.0, 220.0, 215.0, 385.0],
        "expect": "separate regular, bold, italic, colored, and 90-degree spans",
    },
    {
        "id": "path-formulas",
        "kind": "formula",
        "bbox_pt": [245.0, 235.0, 440.0, 365.0],
        "expect": "adjacent path-only fraction, radical, superscript, and integral-like clusters",
    },
    {
        "id": "embedded-image-placements",
        "kind": "image",
        "bbox_pt": [470.0, 215.0, 700.0, 385.0],
        "expect": "two placements of one embedded image with foreground and background vectors",
    },
    {
        "id": "axis-aligned-image-crop",
        "kind": "crop",
        "bbox_pt": [525.0, 298.0, 660.0, 360.0],
        "source_bbox_pt": [495.0, 282.0, 690.0, 377.0],
        "crop_fraction": {
            "left": 0.153846,
            "top": 0.168421,
            "right": 0.153846,
            "bottom": 0.178947,
        },
        "expect": "rectangular PDF clip represented as PowerPoint a:srcRect",
    },
]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_bytes() -> bytes:
    """Return a metadata-free PNG with crop-identifying colors and grid lines."""

    image = Image.new("RGB", (156, 76), (255, 255, 255))
    drawing = ImageDraw.Draw(image)
    bands = (
        (0, 38, (230, 57, 70)),
        (39, 77, (255, 196, 61)),
        (78, 116, (64, 174, 111)),
        (117, 155, (58, 111, 196)),
    )
    for left, right, color in bands:
        drawing.rectangle((left, 0, right, 75), fill=color)
    for x in range(0, 157, 13):
        drawing.line((x, 0, x, 75), fill=(30, 30, 30), width=1)
    for y in range(0, 77, 19):
        drawing.line((0, y, 155, y), fill=(30, 30, 30), width=1)
    drawing.rectangle((1, 1, 154, 74), outline=(0, 0, 0), width=2)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=False, compress_level=9)
    return output.getvalue()


def _draw_section_label(page: fitz.Page, point: Sequence[float], text: str) -> None:
    page.insert_text(
        fitz.Point(float(point[0]), float(point[1])),
        text,
        fontsize=8,
        fontname="helv",
        color=(0.35, 0.35, 0.35),
        overlay=True,
    )


def _draw_shapes(page: fitz.Page) -> None:
    _draw_section_label(page, (28, 29), "SHAPES")
    page.draw_rect(
        fitz.Rect(35, 50, 105, 95),
        color=(0.12, 0.26, 0.55),
        fill=(0.82, 0.89, 1.0),
        width=2.0,
        overlay=True,
    )
    page.draw_circle(
        fitz.Point(150, 72),
        24,
        color=None,
        fill=(0.96, 0.48, 0.20),
        overlay=True,
    )
    page.draw_line(
        fitz.Point(35, 120),
        fitz.Point(105, 150),
        color=(0.10, 0.55, 0.35),
        width=3.0,
        lineCap=1,
        overlay=True,
    )
    curve = page.new_shape()
    curve.draw_bezier(
        fitz.Point(125, 145),
        fitz.Point(145, 105),
        fitz.Point(180, 175),
        fitz.Point(205, 125),
    )
    curve.finish(color=(0.50, 0.18, 0.62), width=2.2, closePath=False)
    curve.commit(overlay=True)

    # A compound even-odd path exercises PDF / DrawingML fill-rule handling.
    ring = page.new_shape()
    ring.draw_rect(fitz.Rect(35, 158, 88, 181))
    ring.draw_rect(fitz.Rect(49, 164, 74, 175))
    ring.finish(color=None, fill=(0.20, 0.58, 0.72), even_odd=True)
    ring.commit(overlay=True)


def _draw_dashes(page: fitz.Page) -> None:
    _draw_section_label(page, (249, 29), "DASHES")
    page.draw_line(
        fitz.Point(260, 66),
        fitz.Point(425, 66),
        color=(0.10, 0.10, 0.10),
        width=2.4,
        dashes="[7 3] 0",
        lineCap=0,
        overlay=True,
    )
    page.draw_line(
        fitz.Point(260, 101),
        fitz.Point(425, 101),
        color=(0.70, 0.18, 0.16),
        width=3.0,
        dashes="[5 2 1] 2",
        lineCap=1,
        overlay=True,
    )
    page.draw_line(
        fitz.Point(260, 133),
        fitz.Point(425, 133),
        color=(0.14, 0.35, 0.70),
        width=1.5,
        dashes="[1 2] 0",
        lineCap=2,
        overlay=True,
    )


def _draw_arrows(page: fitz.Page) -> None:
    _draw_section_label(page, (474, 29), "ARROWS")

    # One filled path with a four-sided shaft and triangular head. Repeated
    # start points make both subpaths explicitly closed before PDF fill.
    compound = page.new_shape()
    compound.draw_polyline(
        [
            fitz.Point(482, 62),
            fitz.Point(570, 62),
            fitz.Point(570, 76),
            fitz.Point(482, 76),
            fitz.Point(482, 62),
        ]
    )
    compound.draw_polyline(
        [
            fitz.Point(570, 51),
            fitz.Point(603, 69),
            fitz.Point(570, 87),
            fitz.Point(570, 51),
        ]
    )
    compound.finish(color=None, fill=(0.16, 0.38, 0.70), closePath=True)
    compound.commit(overlay=True)

    # A separate connector and triangle head exercises the native connector
    # candidate path without tying the fixture to a PDF-specific marker type.
    page.draw_line(
        fitz.Point(488, 126),
        fitz.Point(632, 126),
        color=(0.18, 0.18, 0.18),
        width=3.0,
        lineCap=1,
        overlay=True,
    )
    head = page.new_shape()
    head.draw_polyline(
        [
            fitz.Point(632, 113),
            fitz.Point(657, 126),
            fitz.Point(632, 139),
            fitz.Point(632, 113),
        ]
    )
    head.finish(color=None, fill=(0.18, 0.18, 0.18), closePath=True)
    head.commit(overlay=True)


def _draw_text(page: fitz.Page) -> None:
    _draw_section_label(page, (28, 214), "TEXT")
    page.insert_text(
        fitz.Point(38, 250),
        "independent span",
        fontsize=13,
        fontname="helv",
        color=(0.05, 0.05, 0.05),
        overlay=True,
    )
    page.insert_text(
        fitz.Point(38, 279),
        "Bold 17 pt",
        fontsize=17,
        fontname="hebo",
        color=(0.10, 0.30, 0.68),
        overlay=True,
    )
    page.insert_text(
        fitz.Point(38, 307),
        "italic baseline",
        fontsize=12,
        fontname="tiit",
        color=(0.58, 0.14, 0.16),
        overlay=True,
    )
    page.insert_text(
        fitz.Point(198, 376),
        "ROTATED",
        fontsize=10,
        fontname="helv",
        color=(0.12, 0.45, 0.28),
        rotate=90,
        overlay=True,
    )


def _draw_formula_paths(page: fitz.Page) -> None:
    _draw_section_label(page, (249, 214), "PATH FORMULAS")

    # Integral-like cubic stroke plus upper/lower bound path marks.
    integral = page.new_shape()
    integral.draw_bezier(
        fitz.Point(274, 273),
        fitz.Point(253, 255),
        fitz.Point(304, 338),
        fitz.Point(277, 355),
    )
    integral.finish(color=(0.08, 0.08, 0.08), width=3.0, lineCap=1, closePath=False)
    integral.commit(overlay=True)
    page.draw_rect(fitz.Rect(286, 250, 292, 256), color=None, fill=(0.08, 0.08, 0.08), overlay=True)
    page.draw_rect(fitz.Rect(262, 358, 269, 364), color=None, fill=(0.08, 0.08, 0.08), overlay=True)

    # Fraction-like group with a superscript. Everything here is a PDF path,
    # not native text, so the extraction reviewer can classify it as formula.
    page.draw_rect(fitz.Rect(316, 273, 339, 292), color=(0.05, 0.05, 0.05), width=1.6, overlay=True)
    page.draw_line(fitz.Point(307, 307), fitz.Point(352, 307), color=(0.05, 0.05, 0.05), width=2.0, overlay=True)
    page.draw_circle(fitz.Point(330, 330), 12, color=(0.05, 0.05, 0.05), width=1.8, overlay=True)
    page.draw_rect(fitz.Rect(342, 263, 350, 271), color=None, fill=(0.05, 0.05, 0.05), overlay=True)

    # An adjacent radical-like cluster gives padding/cluster merge tests a
    # reproducible near-neighbour while remaining visually distinct.
    radical = page.new_shape()
    radical.draw_polyline(
        [
            fitz.Point(370, 315),
            fitz.Point(378, 326),
            fitz.Point(388, 285),
            fitz.Point(425, 285),
        ]
    )
    radical.finish(color=(0.13, 0.13, 0.13), width=2.2, lineJoin=1, closePath=False)
    radical.commit(overlay=True)
    page.draw_circle(fitz.Point(406, 311), 12, color=(0.13, 0.13, 0.13), width=1.6, overlay=True)


def _clip_last_content_stream(
    document: fitz.Document,
    page: fitz.Page,
    prior_contents: set[int],
    clip_bbox: Sequence[float],
) -> None:
    added = [xref for xref in page.get_contents() if xref not in prior_contents]
    if len(added) != 1:
        raise RuntimeError(f"expected one image placement stream, got {added}")
    x0, y0, x1, y1 = [float(value) for value in clip_bbox]
    page_height = float(page.rect.height)
    pdf_y = page_height - y1
    clip_command = f"q\n{x0:.6f} {pdf_y:.6f} {x1 - x0:.6f} {y1 - y0:.6f} re W n\n".encode("ascii")
    content_xref = added[0]
    source = document.xref_stream(content_xref)
    document.update_stream(content_xref, clip_command + source + b"\nQ\n")


def _draw_images(document: fitz.Document, page: fitz.Page) -> None:
    _draw_section_label(page, (474, 214), "IMAGES + RECT CROP")
    page.draw_rect(
        fitz.Rect(475, 222, 705, 386),
        color=(0.72, 0.76, 0.82),
        fill=(0.95, 0.96, 0.98),
        width=1.0,
        overlay=True,
    )
    image_data = _image_bytes()
    image_xref = page.insert_image(
        fitz.Rect(488, 235, 566, 273),
        stream=image_data,
        keep_proportion=False,
        overlay=True,
    )
    prior_contents = set(page.get_contents())
    page.insert_image(
        fitz.Rect(495, 282, 690, 377),
        xref=image_xref,
        keep_proportion=False,
        overlay=True,
    )
    _clip_last_content_stream(document, page, prior_contents, (525, 298, 660, 360))

    # A foreground vector crosses the clipped image; this makes z-order errors
    # immediately visible in the final comparison.
    page.draw_line(
        fitz.Point(514, 368),
        fitz.Point(672, 291),
        color=(0.55, 0.06, 0.12),
        width=2.5,
        overlay=True,
    )


def _build_pdf(path: Path) -> None:
    document = fitz.open()
    try:
        page = document.new_page(width=PAGE_SIZE_PT[0], height=PAGE_SIZE_PT[1])
        _draw_shapes(page)
        _draw_dashes(page)
        _draw_arrows(page)
        _draw_text(page)
        _draw_formula_paths(page)
        _draw_images(document, page)
        document.set_metadata(
            {
                "title": "PDF2PPTX deterministic mixed-feature fixture",
                "author": "pdf2pptx-rule-repair-harness",
                "subject": "Synthetic one-page integration input",
                "keywords": "shape,dash,arrow,text,image,crop,formula",
                "creator": "scripts/generate_synthetic_cases.py",
                "producer": "PyMuPDF deterministic fixture generator",
            }
        )
        document.save(
            path,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            no_new_id=True,
        )
    finally:
        document.close()


def generate(output_dir: Path, *, force: bool = False) -> dict[str, Any]:
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    targets = (output_dir / PDF_NAME, output_dir / MANIFEST_NAME)
    existing = [path.name for path in targets if path.exists()]
    if existing and not force:
        raise FileExistsError(
            f"refusing to overwrite generated files {existing}; pass --force to rebuild"
        )

    with tempfile.TemporaryDirectory(prefix=".pdf2pptx-synthetic-", dir=output_dir) as raw_temp:
        temporary = Path(raw_temp)
        temporary_pdf = temporary / PDF_NAME
        _build_pdf(temporary_pdf)
        pdf_sha256 = _sha256(temporary_pdf)
        manifest = {
            "format": FORMAT,
            "generator_version": 1,
            "files": [
                {
                    "path": PDF_NAME,
                    "sha256": pdf_sha256,
                    "page_count": 1,
                    "page_size_pt": list(PAGE_SIZE_PT),
                    "encrypted": False,
                }
            ],
            "features": FEATURES,
            "notes": [
                "Generated files are test artifacts and must not be committed.",
                "Formula marks are vector paths by design; labels elsewhere are native PDF text.",
                "The crop clip is axis-aligned and strictly inside the second image placement.",
            ],
        }
        temporary_manifest = temporary / MANIFEST_NAME
        temporary_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary_pdf.replace(targets[0])
        temporary_manifest.replace(targets[1])

    return {
        "ok": True,
        "format": FORMAT,
        "output_dir": str(output_dir),
        "pdf": str(targets[0]),
        "manifest": str(targets[1]),
        "sha256": pdf_sha256,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="directory for generated, Git-ignored artifacts",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="atomically replace files previously produced by this generator",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = generate(args.output_dir, force=args.force)
    except (FileExistsError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
