"""Bounded, isolated source-paint rendering, retaining nested definitions.

This is a local fallback for unsupported PDF masks/clips, never a whole-page
replacement. Ordinary vector shapes and text continue to be exported natively.
"""
from copy import deepcopy
import ctypes
import math
from pathlib import Path

from lxml import etree
from PIL import Image


DEFINITION_TAGS = {"defs", "mask", "clipPath", "pattern", "linearGradient",
                   "radialGradient", "filter", "symbol"}


def isolated_svg(root, element):
    """Keep one paint leaf and its ancestors, plus ALL definition contexts."""
    keep = {element, *element.iterancestors()}
    for node in root.iter():
        if etree.QName(node).localname in DEFINITION_TAGS:
            keep.add(node)
            keep.update(node.iterancestors())
    isolated = deepcopy(root)
    counterparts = dict(zip(isolated.iter(), root.iter()))

    def prune(node):
        if (counterparts[node] is element
                or etree.QName(node).localname in DEFINITION_TAGS):
            return
        for child in list(node):
            if counterparts[child] not in keep:
                node.remove(child)
            else:
                prune(child)

    prune(isolated)
    return etree.tostring(isolated)


def render_svg(data: bytes, path: Path, width_pt: float, height_pt: float,
               scale: float = 6.0, max_pixels: int = 24_000_000):
    """Render with librsvg; return the alpha-cropped page bbox, or None.

    Size is bounded even for oversized PDFs. Missing optional native libraries
    raise OSError; the caller records this and retains the original objects.
    """
    if not all(math.isfinite(v) and v > 0 for v in (width_pt, height_pt, scale)):
        raise ValueError("Invalid source-paint viewport")
    scale = min(scale, math.sqrt(max_pixels / (width_pt * height_pt)))
    width, height = math.ceil(width_pt * scale), math.ceil(height_pt * scale)
    rsvg = ctypes.CDLL("librsvg-2.so.2")
    cairo = ctypes.CDLL("libcairo.so.2")
    gobject = ctypes.CDLL("libgobject-2.0.so.0")
    rsvg.rsvg_handle_new_from_data.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    rsvg.rsvg_handle_new_from_data.restype = ctypes.c_void_p
    rsvg.rsvg_handle_render_cairo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    rsvg.rsvg_handle_render_cairo.restype = ctypes.c_int
    cairo.cairo_image_surface_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    cairo.cairo_image_surface_create.restype = ctypes.c_void_p
    cairo.cairo_create.argtypes = [ctypes.c_void_p]
    cairo.cairo_create.restype = ctypes.c_void_p
    cairo.cairo_scale.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_double]
    cairo.cairo_surface_write_to_png.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    cairo.cairo_surface_write_to_png.restype = ctypes.c_int
    cairo.cairo_destroy.argtypes = [ctypes.c_void_p]
    cairo.cairo_surface_destroy.argtypes = [ctypes.c_void_p]
    gobject.g_object_unref.argtypes = [ctypes.c_void_p]
    buffer = ctypes.create_string_buffer(data)
    handle = rsvg.rsvg_handle_new_from_data(buffer, len(data), None)
    if not handle:
        raise ValueError("Cannot parse isolated SVG paint")
    surface = context = None
    try:
        surface = cairo.cairo_image_surface_create(0, width, height)
        context = cairo.cairo_create(surface)
        # MuPDF's unitless SVG pixels are numerically equal to PDF points.
        cairo.cairo_scale(context, scale, scale)
        if not rsvg.rsvg_handle_render_cairo(handle, context):
            raise RuntimeError("Cannot render isolated SVG paint")
        path.parent.mkdir(parents=True, exist_ok=True)
        if cairo.cairo_surface_write_to_png(surface, str(path).encode()):
            raise RuntimeError("Cannot save isolated SVG paint")
    finally:
        if context:
            cairo.cairo_destroy(context)
        if surface:
            cairo.cairo_surface_destroy(surface)
        gobject.g_object_unref(handle)
    with Image.open(path) as image:
        rgba = image.convert("RGBA")
    bbox = rgba.getchannel("A").getbbox()
    if bbox is None:
        path.unlink(missing_ok=True)  # Only our newly generated empty fallback.
        return None
    rgba.crop(bbox).save(path)
    return [value / scale for value in bbox]
