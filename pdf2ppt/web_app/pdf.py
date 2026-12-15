"""Map normalized preview rectangles to a single vector PDF in page coordinates."""

import math
from pathlib import Path
from threading import RLock

import pymupdf as pdf
from PIL import Image, ImageChops, ImageStat


# PyMuPDF is not thread-safe. All access in the HTTP process uses this lock.
PDF_LOCK = RLock()
MAX_PAGES = 500
MIN_POINTS = 6
MAX_POINTS = 2400


class InvalidPDF(ValueError):
    """Public error codes, localized in the browser."""


def inspect_pdf(source: Path) -> int:
    try:
        with PDF_LOCK, pdf.open(source) as doc:
            if not doc.is_pdf:
                raise InvalidPDF("invalid_pdf")
            if doc.needs_pass or doc.is_encrypted or doc.metadata.get("encryption"):
                raise InvalidPDF("encrypted")
            if not 0 < doc.page_count <= MAX_PAGES:
                raise InvalidPDF("page_count")
            if not valid_page(doc[0]):
                raise InvalidPDF("page_size")
            return doc.page_count
    except InvalidPDF:
        raise
    except Exception as exc:
        raise InvalidPDF("invalid_pdf") from exc


def valid_page(page):
    return all(1 <= side <= 50000 for side in (page.rect.width, page.rect.height))


def preview(source: Path, index: int, thumbnail: bool) -> tuple[bytes, float, float]:
    with PDF_LOCK, pdf.open(source) as doc:
        page = doc[index]
        if not valid_page(page):
            raise InvalidPDF("page_size")
        width, height = page.rect.width, page.rect.height
        zoom = (220 if thumbnail else 2400) / max(width, height)
        pix = page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False, annots=False)
        return pix.tobytes("png"), width, height


def validate_bounds(bbox):
    if not isinstance(bbox, list) or len(bbox) != 4 or not all(
        type(n) in (int, float) and 0 <= n <= 1 and math.isfinite(n) for n in bbox
    ):
        raise InvalidPDF("bounds")
    if bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
        raise InvalidPDF("bounds")


def validate_selection(bbox, width, height):
    validate_bounds(bbox)
    x0, y0, x1, y1 = bbox
    w, h = (x1 - x0) * width, (y1 - y0) * height
    if min(w, h) < MIN_POINTS or max(w, h) / min(w, h) > 55:
        raise InvalidPDF("bounds")
    if max(w, h) > MAX_POINTS or w * h > 2_000_000:
        raise InvalidPDF("too_large")
    return pdf.Rect(x0 * width, y0 * height, x1 * width, y1 * height)


def _selection(source, index, bbox, cleanup):
    """Place the visible fragment on a clean page without links or annotations."""
    with pdf.open(source) as doc, pdf.open() as result:
        page = doc[index]
        visible = validate_selection(bbox, page.rect.width, page.rect.height)
        rotation = page.rotation
        clip = visible * page.derotation_matrix
        page.set_rotation(0)
        if cleanup == "clip":
            page.clip_to_rect(clip)
        elif cleanup == "margins":
            # Some nested forms lose repeated images with clip_to_rect.
            # Remove ink outside the four edges on a temporary page instead.
            for annot in list(page.annots(types=[pdf.PDF_ANNOT_REDACT])):
                page.delete_annot(annot)
            w, h = page.rect.width, page.rect.height
            for margin in (
                pdf.Rect(0, 0, w, clip.y0),
                pdf.Rect(0, clip.y1, w, h),
                pdf.Rect(0, clip.y0, clip.x0, clip.y1),
                pdf.Rect(clip.x1, clip.y0, w, clip.y1),
            ):
                if not margin.is_empty:
                    page.add_redact_annot(margin, fill=False, cross_out=False)
            page.apply_redactions(images=pdf.PDF_REDACT_IMAGE_PIXELS,
                                  graphics=pdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
        target = result.new_page(width=visible.width, height=visible.height)
        target.show_pdf_page(
            target.rect, doc, index, clip=clip, rotate=-rotation, keep_proportion=False
        )
        data = result.tobytes(garbage=4, deflate=True)
        zoom = min(4, 1600 / max(visible.width, visible.height))
        pix = target.get_pixmap(matrix=pdf.Matrix(zoom, zoom), annots=False)
        return data, Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def crop(source: Path, destination: Path, index: int, bbox: list[float]):
    """Use the displayed PDF fragment as a reference when pruning off-page ink."""
    with PDF_LOCK:
        original, reference = _selection(source, index, bbox, None)
        if bbox == [0, 0, 1, 1]:
            destination.write_bytes(original)
            return
        selected, pixels = _selection(source, index, bbox, "clip")
        if pixels != reference:
            alternate, other = _selection(source, index, bbox, "margins")

            def difference(image):
                delta = ImageChops.difference(reference, image)
                return sum(ImageStat.Stat(delta).sum)

            if other == reference or difference(other) < difference(pixels):
                selected = alternate
        destination.write_bytes(selected)
