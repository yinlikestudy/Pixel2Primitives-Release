"""Scene rendering and asset plumbing for the semantic pipeline.

Merged from scene_pdf_renderer (the SVG/PyMuPDF analysis renderer), scene_assets
(portable asset staging), pdf_image_assets (PDF soft-mask restoration) and
render_semantic_quadrants (the four-quadrant inspection artifact).  The
analysis renderer deliberately does not create or rasterize a PPTX; every
retained Scene object is emitted as SVG geometry and rasterized by fitz.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import json
import math
import mimetypes
import re
import shutil
import xml.etree.ElementTree as ET
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import fitz
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont


# --- shared Scene helpers ---------------------------------------------------

def _objects(scene: dict[str, Any]) -> list[dict[str, Any]]:
    objects = list(scene.get("objects", []))
    for component in scene.get("components", []):
        objects.extend(component.get("objects", []))
    return objects


def _bbox(obj: dict[str, Any]) -> list[float] | None:
    for key in ("paint_bbox_page", "bbox_page", "geometry_bbox_page", "bbox"):
        value = obj.get(key)
        if isinstance(value, list) and len(value) >= 4:
            box = [float(item) for item in value[:4]]
            if box[2] >= box[0] and box[3] >= box[1]:
                return box
    return None


def semantic_bbox(obj: dict[str, Any]) -> list[float] | None:
    """Page-space annotation bounds; text placement may be pre-rotation.

    Keep the local PPT placement box available to the text renderer. Audited
    PDF text separately records its already-rotated footprint in source_bbox.
    Never rotate that page-space footprint a second time.
    """
    if obj.get('type') == 'text':
        layout = (obj.get('text_style') or {}).get('pdf_text_layout') or {}
        source = layout.get('source_bbox')
        if isinstance(source, (list, tuple)) and len(source) == 4:
            box = [float(value) for value in source]
            if all(math.isfinite(value) for value in box) and box[2] >= box[0] and box[3] >= box[1]:
                return box
    return _bbox(obj)


def _rgb(value: Any, default: str = "#000000") -> str:
    raw = str(value or default).strip()
    if raw.lower() in {"none", "transparent"}:
        return "none"
    if raw.startswith("#") and len(raw) in {4, 7, 9}:
        return raw[:7]
    return default


def _style(obj: dict[str, Any]) -> tuple[str, float, str, float, float, str]:
    style = obj.get("style") if isinstance(obj.get("style"), dict) else {}
    canonical = obj.get("canonical_style") if isinstance(obj.get("canonical_style"), dict) else {}
    fill_info = canonical.get("fill") if isinstance(canonical.get("fill"), dict) else {}
    stroke_info = canonical.get("stroke") if isinstance(canonical.get("stroke"), dict) else {}
    fill = _rgb(style.get("fill") or fill_info.get("rgb"), "none")
    fill_alpha = float(style.get("fill_alpha", fill_info.get("alpha", 0.0)) or 0.0)
    line = style.get("line") if isinstance(style.get("line"), dict) else {}
    stroke = _rgb(line.get("color") or stroke_info.get("rgb"), "none")
    stroke_alpha = float(line.get("alpha", stroke_info.get("alpha", 0.0)) or 0.0)
    width = float(line.get("width_pt", stroke_info.get("width", 0.0)) or 0.0)
    dash = str(line.get("dash", "solid"))
    # Native connectors carry the stroke flat (style.color/width_pt/alpha,
    # no style.line and no canonical stroke record).  Without this fallback
    # they look invisible and drop out of the analysis as background noise.
    if (str(obj.get("type")) == "connector" and not line
            and style.get("color") is not None):
        stroke = _rgb(style.get("color"), "none")
        stroke_alpha = float(style.get("alpha", 1.0) or 0.0)
        width = float(style.get("width_pt", 0.0) or 0.0)
        dash = str(style.get("dash", "solid"))
    return fill, fill_alpha, stroke, stroke_alpha, max(0.0, width), dash


def _pdf_dash(obj, width, fallback):
    """Prefer exact PDF lengths/phase over lossy PowerPoint dash presets."""
    canonical = obj.get('canonical_style') or {}
    source = canonical.get('source_style') or {}
    value = str(source.get('dashes', ''))
    match = re.fullmatch(r'\s*\[([^]]*)\]\s*([-+\d.eE]+)\s*', value)
    if match:
        lengths = [float(n) for n in match[1].split()]
        phase = float(match[2])
    else:
        raw = (canonical.get('stroke') or {}).get('dash')
        if isinstance(raw, (list, tuple)):
            lengths, phase = list(map(float, raw)), 0.0
        else:
            ratios = {'dash': [3, 2], 'dashed': [3, 2], 'long_dash': [8, 3],
                      'round_dot': [0, 2], 'square_dot': [1, 1], 'dot': [1, 2],
                      'dash_dot': [3, 2, 1, 2], 'long_dash_dot': [8, 3, 1, 3],
                      'long_dash_dot_dot': [8, 3, 1, 3, 1, 3]}
            lengths = [n*width for n in ratios.get(fallback.lower(), [])]
            phase = 0.0
    if not lengths:
        return None
    if not all(math.isfinite(n) for n in [*lengths, phase]) or min(lengths) < 0 or max(lengths) <= 0:
        raise ValueError(f'invalid dash pattern for {obj.get("id")}')
    return '[' + ' '.join(f'{n:.9g}' for n in lengths) + f'] {phase:.9g}'


@lru_cache(maxsize=128)
def _dashed_stroke_svg(path, box, color, opacity, width, dash, cap, join):
    """Rasterize only this exact stroke via PDF (SVG import drops dashes).

    The PDF painter handles dash phase, odd arrays, caps and curve arc length.
    No source geometry or semantic membership is changed; the transparent
    stroke tile is an analysis-render asset, just like the gradient fill tile.
    """
    pad = max(1.0, width*5)
    x0, y0, x1, y1 = box[0]-pad, box[1]-pad, box[2]+pad, box[3]+pad
    tokens = re.findall(r'[MLCQZ]|[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?', path)
    with fitz.open() as document:
        page = document.new_page(width=x1-x0, height=y1-y0)
        shape = page.new_shape()
        rgb = tuple(int(color.lstrip('#')[i:i+2], 16)/255 for i in (0, 2, 4))
        current = None
        subpath_start = None

        def finish(closed=False):
            shape.finish(color=rgb, fill=None, width=width, dashes=dash,
                         lineCap={'butt': 0, 'round': 1, 'square': 2}[cap],
                         lineJoin={'miter': 0, 'round': 1, 'bevel': 2}[join],
                         stroke_opacity=opacity, closePath=closed)

        index = 0
        while index < len(tokens):
            op = tokens[index]
            count = {'M': 2, 'L': 2, 'C': 6, 'Q': 4, 'Z': 0}[op]
            values = [float(v) for v in tokens[index+1:index+1+count]]
            points = [fitz.Point(values[i]-x0, values[i+1]-y0) for i in range(0, count, 2)]
            index += count+1
            if op == 'M':
                finish()
                current = subpath_start = points[0]
            elif op == 'L':
                shape.draw_line(current, points[0])
                current = points[0]
            elif op == 'C':
                shape.draw_bezier(current, *points)
                current = points[-1]
            elif op == 'Q':
                control, end = points
                shape.draw_bezier(current, current+(control-current)*(2/3), end+(control-end)*(2/3), end)
                current = end
            elif op == 'Z':
                finish(True)
                current = subpath_start
        finish()
        shape.commit()
        payload = page.get_pixmap(matrix=fitz.Matrix(4, 4), alpha=True).tobytes('png')
    href = 'data:image/png;base64,' + base64.b64encode(payload).decode('ascii')
    return (f'<image href="{href}" x="{x0}" y="{y0}" width="{x1-x0}" '
            f'height="{y1-y0}" preserveAspectRatio="none"/>')


# --- portable asset staging (was scene_assets) ------------------------------

def _containers(scene: dict[str, Any]) -> Iterable[list[dict[str, Any]]]:
    yield scene.setdefault("objects", [])
    for component in scene.get("components", []):
        yield component.setdefault("objects", [])


def make_scene_portable(
    scene: dict[str, Any], source_base: Path, destination_base: Path
) -> dict[str, Any]:
    """Return a copy with portable image and source-glyph rendering assets."""
    output = deepcopy(scene)
    source_base = source_base.resolve()
    destination_base = destination_base.resolve()
    asset_dir = destination_base / "assets" / "semantic_scene"
    asset_dir.mkdir(parents=True, exist_ok=True)
    glyph_assets = {}
    for container in _containers(output):
        for obj in container:
            glyph = obj.get('source_glyph_render')
            if glyph:
                source = (source_base / glyph['path']).resolve()
                if source not in glyph_assets:
                    digest = hashlib.sha256(source.read_bytes()).hexdigest()
                    destination = asset_dir / f'glyphs_{digest[:24]}.json'
                    if source != destination and not destination.is_file():
                        shutil.copy2(source, destination)
                    glyph_assets[source] = destination.relative_to(destination_base).as_posix()
                glyph['path'] = glyph_assets[source]
            if obj.get("type") != "image" or not obj.get("path"):
                continue
            raw_path = Path(str(obj["path"]))
            source = raw_path.resolve() if raw_path.is_absolute() else (source_base / raw_path).resolve()
            if not source.is_file():
                raise FileNotFoundError(f"image asset not found while staging Scene: {source}")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            suffix = source.suffix.lower() or ".png"
            destination = asset_dir / f"{digest[:24]}{suffix}"
            if source != destination and not destination.is_file():
                shutil.copy2(source, destination)
            obj["path"] = destination.relative_to(destination_base).as_posix()
            obj["asset_sha256"] = digest
    return output


# --- PDF soft-mask restoration (was pdf_image_assets) -----------------------

def restore_soft_masks(scene, pdf_path, output):
    """Restore PDF soft masks in run-local image assets, never in source files."""
    result = deepcopy(scene)
    if pdf_path is None:
        return result, []
    objects = result.get('objects', []) + [o for c in result.get('components', []) for o in c.get('objects', [])]
    audit = []
    with fitz.open(pdf_path) as doc:
        images = {item[0]: item[1] for page in doc for item in page.get_images(full=True)}
        for obj in objects:
            if obj.get('type') != 'image':
                continue
            xref = ((obj.get('geometry') or {}).get('asset') or {}).get('xref')
            smask = images.get(xref, 0)
            if not smask:
                continue
            pixmap = fitz.Pixmap(doc, xref)
            if pixmap.alpha:
                pixmap = fitz.Pixmap(pixmap, 0)
            if pixmap.colorspace and pixmap.colorspace.n != 3:
                pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
            merged = fitz.Pixmap(pixmap, fitz.Pixmap(doc, smask))
            output.mkdir(parents=True, exist_ok=True)
            destination = output / f'xref_{xref}_smask_{smask}.png'
            merged.save(destination)
            audit.append({'id': obj['id'], 'xref': xref, 'smask': smask,
                          'original_path': obj.get('path'), 'path': str(destination.resolve()),
                          'visible': any(merged.samples[merged.n-1::merged.n])})
            obj['path'] = str(destination.resolve())
            if not audit[-1]['visible']:
                result.setdefault('nonvisual_object_ids', []).append(str(obj['id']))
    return result, audit


# --- SVG analysis renderer (was scene_pdf_renderer) -------------------------

# PPT line-arrowhead size tokens in points; "sm" matches the 2.65pt heads the
# upstream connector recognizers emit.
_ARROWHEAD_PT = {"sm": 2.65, "med": 4.0, "lg": 5.3}


def _arrowhead_size(value: Any, default: float) -> float:
    if isinstance(value, (int, float)) and float(value) > 0:
        return float(value)
    if value is None:
        return default
    return _ARROWHEAD_PT.get(str(value).lower(), default)


def _arrowhead_svg(obj: dict[str, Any], commands: list[dict[str, Any]],
                   color: str, opacity: float) -> str:
    """Filled triangle heads for style end_arrow/start_arrow metadata.

    The head geometry lives only in the arrow style (the head is not a
    separate path), so without this the analysis renders show headless
    shafts wherever a native arrow connector or compound arrow appears.
    """
    style = obj.get("style") if isinstance(obj.get("style"), dict) else {}
    line = style.get("line") if isinstance(style.get("line"), dict) else {}
    specs = []
    for key, tip_index in (("start_arrow", 0), ("end_arrow", -1)):
        arrow = line.get(key)
        if arrow is None and str(obj.get("type")) == "connector":
            arrow = style.get(key)
        if isinstance(arrow, dict):
            specs.append((arrow, tip_index))
    if not specs or color == "none":
        return ""
    points = [(float(c["p"][0]), float(c["p"][1])) for c in commands
              if str(c.get("op", "")).upper() in {"M", "L"}
              and isinstance(c.get("p"), list) and len(c["p"]) >= 2]
    if len(points) < 2:
        return ""
    parts = []
    for arrow, tip_index in specs:
        tip = np.array(points[tip_index])
        other = np.array(points[1] if tip_index == 0 else points[-2])
        direction = tip - other
        norm = float(np.linalg.norm(direction))
        if norm < 1e-6:
            continue
        direction /= norm
        normal = np.array([-direction[1], direction[0]])
        width = _arrowhead_size(arrow.get("width"), _ARROWHEAD_PT["sm"])
        length = _arrowhead_size(arrow.get("length"), _ARROWHEAD_PT["sm"])
        base = tip - direction * length
        first = base + normal * (width / 2.0)
        second = base - normal * (width / 2.0)
        data = (f"M {tip[0]:.5f} {tip[1]:.5f} L {first[0]:.5f} {first[1]:.5f} "
                f"L {second[0]:.5f} {second[1]:.5f} Z")
        parts.append(f'<path d="{html.escape(data)}" fill="{color}" '
                     f'fill-opacity="{opacity:.5f}" stroke="none"/>')
    return "".join(parts)


def _commands(obj: dict[str, Any]) -> list[dict[str, Any]]:
    geometry = obj.get("geometry") if isinstance(obj.get("geometry"), dict) else {}
    exact = geometry.get("exact_path") if isinstance(geometry.get("exact_path"), dict) else {}
    commands = exact.get("commands") if isinstance(exact.get("commands"), list) else None
    if commands:
        return commands
    raw = obj.get("commands")
    if isinstance(raw, list):
        converted = []
        for command in raw:
            op = str(command.get("op", "")).upper()
            points = command.get("points", [])
            if op == "M" and points:
                converted.append({"op": op, "p": points[0]})
            elif op == "L" and points:
                converted.append({"op": op, "p": points[0]})
            elif op == "C" and len(points) >= 3:
                converted.append({"op": op, "c1": points[0], "c2": points[1], "p": points[2]})
            elif op == "Q" and len(points) >= 2:
                converted.append({"op": op, "c": points[0], "p": points[1]})
            elif op == "Z":
                converted.append({"op": op})
        return converted
    vertices = geometry.get("vertices_page")
    if isinstance(vertices, list) and len(vertices) >= 2:
        return [{"op": "M", "p": vertices[0]}, *({"op": "L", "p": point} for point in vertices[1:])]
    points = obj.get("points")
    if isinstance(points, list) and len(points) >= 2:
        return [{"op": "M", "p": points[0]}, *({"op": "L", "p": point} for point in points[1:])]
    return []


def _path_data(obj: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for command in _commands(obj):
        op = str(command.get("op", "")).upper()
        point = command.get("p")
        if op in {"M", "L"} and isinstance(point, list) and len(point) >= 2:
            parts.append(f"{op} {float(point[0]):.5f} {float(point[1]):.5f}")
        elif op == "C":
            c1, c2 = command.get("c1"), command.get("c2")
            if all(isinstance(item, list) and len(item) >= 2 for item in (c1, c2, point)):
                parts.append(
                    f"C {float(c1[0]):.5f} {float(c1[1]):.5f} "
                    f"{float(c2[0]):.5f} {float(c2[1]):.5f} "
                    f"{float(point[0]):.5f} {float(point[1]):.5f}"
                )
        elif op == "Q":
            control = command.get("c") or command.get("c1")
            if isinstance(control, list) and len(control) >= 2 and isinstance(point, list) and len(point) >= 2:
                parts.append(f"Q {float(control[0]):.5f} {float(control[1]):.5f} {float(point[0]):.5f} {float(point[1]):.5f}")
        elif op == "Z":
            parts.append("Z")
    return " ".join(parts) if parts else None


def _preset_path(obj: dict[str, Any]) -> str | None:
    """Small SVG preview for native presets lacking extracted path data."""
    box = _bbox(obj)
    if not box:
        return None
    x0, y0, x1, y1 = box
    preset = str(obj.get("preset", "")).upper()
    if preset in {"RECTANGLE", "RECT"}:
        return f"M {x0} {y0} L {x1} {y0} L {x1} {y1} L {x0} {y1} Z"
    if preset in {"ROUNDED_RECTANGLE", "ROUND_RECTANGLE"}:
        radius = min((x1-x0), (y1-y0)) * 0.12
        return (f"M {x0+radius} {y0} L {x1-radius} {y0} Q {x1} {y0} {x1} {y0+radius} "
                f"L {x1} {y1-radius} Q {x1} {y1} {x1-radius} {y1} "
                f"L {x0+radius} {y1} Q {x0} {y1} {x0} {y1-radius} "
                f"L {x0} {y0+radius} Q {x0} {y0} {x0+radius} {y0} Z")
    if preset in {"OVAL", "ELLIPSE"}:
        k = 0.5522847498; cx, cy = (x0+x1)/2, (y0+y1)/2; rx, ry = (x1-x0)/2, (y1-y0)/2
        return (f"M {cx+rx} {cy} C {cx+rx} {cy+k*ry} {cx+k*rx} {cy+ry} {cx} {cy+ry} "
                f"C {cx-k*rx} {cy+ry} {cx-rx} {cy+k*ry} {cx-rx} {cy} "
                f"C {cx-rx} {cy-k*ry} {cx-k*rx} {cy-ry} {cx} {cy-ry} "
                f"C {cx+k*rx} {cy-ry} {cx+rx} {cy-k*ry} {cx+rx} {cy} Z")
    if preset == "DIAMOND":
        cx, cy = (x0+x1)/2, (y0+y1)/2
        return f"M {cx} {y0} L {x1} {cy} L {cx} {y1} L {x0} {cy} Z"
    if preset in {"ISOSCELES_TRIANGLE", "TRIANGLE"}:
        return f"M {(x0+x1)/2} {y0} L {x1} {y1} L {x0} {y1} Z"
    return None


def _image_href(scene_path: Path, obj: dict[str, Any]) -> str | None:
    raw = obj.get("path")
    if not raw:
        return None
    raw_path = Path(str(raw))
    candidates = [raw_path] if raw_path.is_absolute() else [
        scene_path.parent / raw_path,
        scene_path.parent.parent / raw_path,
        scene_path.parent.parent / "source_graph" / raw_path,
    ]
    source = next((candidate.resolve() for candidate in candidates if candidate.is_file()), None)
    if source is None:
        return None
    mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    payload = base64.b64encode(source.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{payload}"


def _is_page_background(obj: dict[str, Any], view_box: tuple[float, float, float, float]) -> bool:
    """Ignore the extracted page-sized white backdrop.

    The source Scene already gets a white canvas from this renderer.  Keeping
    the equivalent PDF object in the paint list would let it cover objects
    whose extracted z-order is below it.
    """
    if str(obj.get("type", "")) not in {"preset_shape", "freeform"}:
        return False
    box = _bbox(obj)
    if box is None:
        return False
    x0, y0, x1, y1 = view_box
    page_area = max(1.0, (x1 - x0) * (y1 - y0))
    overlap = max(0.0, min(box[2], x1) - max(box[0], x0)) * max(
        0.0, min(box[3], y1) - max(box[1], y0)
    )
    fill = obj.get("canonical_style", {}).get("fill", {})
    rgb = str(fill.get("rgb") or "").upper()
    alpha = float(fill.get("alpha", 0.0) or 0.0)
    return rgb in {"#FFFFFF", "#FFF"} and alpha > 0.95 and overlap / page_area > 0.90


def _rotate_transform(rotation: float, box: list[float]) -> str:
    """SVG transform rotating `box` about its own center."""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return f' transform="rotate({rotation:.5f} {cx:.5f} {cy:.5f})"'


def _rotated_box(box: list[float], degrees: float) -> list[float]:
    """Axis-aligned box of `box` rotated `degrees` about its center."""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    angle = math.radians(degrees)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    corners = [
        (cx + (px - cx) * cos_a - (py - cy) * sin_a,
         cy + (px - cx) * sin_a + (py - cy) * cos_a)
        for px, py in [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
    ]
    return [min(p[0] for p in corners), min(p[1] for p in corners),
            max(p[0] for p in corners), max(p[1] for p in corners)]


def _image_placement(obj: dict[str, Any], box: list[float]) -> tuple[list[float], str]:
    """Pre-rotation placement box plus the transform that paints `box`.

    Scene images carry the painted footprint in `paint_bbox_page`/
    `bbox_page` (rotation already folded in) and the pre-rotation placement
    in `bbox`: the PDF placed the raster into the placement box and rotated
    it about that box's center. Emitting the element at the placement box
    with the rotate transform lands it exactly on the footprint with
    correctly rotated content; emitting it at the footprint without the
    transform squeezes the content into the wrong aspect.
    """
    rotation = float(obj.get("rotation", 0.0) or 0.0) % 360.0
    if not rotation:
        return box, ""
    raw = obj.get("bbox")
    placement = None
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            candidate = [float(value) for value in raw[:4]]
        except (TypeError, ValueError):
            candidate = None
        if candidate and candidate[2] >= candidate[0] and candidate[3] >= candidate[1]:
            rotated = _rotated_box(candidate, rotation)
            if all(abs(a - b) <= 0.5 for a, b in zip(rotated, box)):
                placement = candidate
    if placement is None:
        # No recorded placement box consistent with the footprint: un-rotate
        # the footprint instead (same center, inverse angle).
        placement = _rotated_box(box, -rotation)
    return placement, _rotate_transform(rotation, placement)


def _object_svg(obj: dict[str, Any], scene_path: Path) -> str | None:
    object_type = str(obj.get("type", ""))
    box = _bbox(obj)
    if object_type == "image" and box:
        crop = obj.get("crop") if isinstance(obj.get("crop"), dict) else None
        full_bbox = obj.get("full_bbox")
        has_native_crop = (
            bool(crop)
            and isinstance(full_bbox, (list, tuple))
            and len(full_bbox) >= 4
            and not float(obj.get("rotation", 0.0) or 0.0) % 360.0
        )
        placement, transform = _image_placement(obj, box)
        raw_path = Path(str(obj.get("path", "")))
        asset = raw_path if raw_path.is_absolute() else scene_path.parent / raw_path
        if asset.suffix.lower() == ".svg" and asset.is_file():
            root = ET.fromstring(asset.read_text())
            root.set("x", str(placement[0]))
            root.set("y", str(placement[1]))
            root.set("width", str(placement[2]-placement[0]))
            root.set("height", str(placement[3]-placement[1]))
            root.set("preserveAspectRatio", "none")
            if transform:
                root.set("transform", transform.strip())
            return ET.tostring(root, encoding="unicode")
        if has_native_crop and asset.is_file():
            # The semantic Scene stores PDF crop fractions rather than a
            # second, lossy asset.  Bake only the requested source rectangle
            # into the transient SVG data URI so the analysis renderer cannot
            # stretch clipped-away source pixels back into view.
            with Image.open(asset) as source_image:
                source_image = source_image.convert("RGBA")
                source_width, source_height = source_image.size
                left = max(0, min(source_width - 1,
                    round(float(crop.get("left", 0.0)) * source_width)))
                top = max(0, min(source_height - 1,
                    round(float(crop.get("top", 0.0)) * source_height)))
                right = max(left + 1, min(source_width,
                    round((1.0 - float(crop.get("right", 0.0))) * source_width)))
                bottom = max(top + 1, min(source_height,
                    round((1.0 - float(crop.get("bottom", 0.0))) * source_height)))
                cropped = source_image.crop((left, top, right, bottom))
                payload = io.BytesIO()
                cropped.save(payload, format="PNG")
            href = "data:image/png;base64," + base64.b64encode(payload.getvalue()).decode("ascii")
            x, y, right, bottom = box
            return (f'<image href="{href}" x="{x:.5f}" y="{y:.5f}" '
                    f'width="{right-x:.5f}" height="{bottom-y:.5f}" '
                    'preserveAspectRatio="none"/>')
        href = _image_href(scene_path, obj)
        if href:
            x, y, right, bottom = placement
            image = (f'<image href="{href}" x="{x:.5f}" y="{y:.5f}" '
                     f'width="{right-x:.5f}" height="{bottom-y:.5f}" '
                     f'preserveAspectRatio="none"{transform}/>')
            return image
        return None
    if object_type == "text" and box:
        if obj.get('source_glyph_render'):
            from source_text_render import source_glyph_svg
            return source_glyph_svg(obj, scene_path)
        text = html.escape(str(obj.get("text", "")))
        text_style = obj.get("text_style") if isinstance(obj.get("text_style"), dict) else {}
        font = html.escape(str(text_style.get("font") or "Arial"), quote=True)
        size = float(text_style.get("size_pt", max(1.0, box[3] - box[1])) or 1.0)
        color = _rgb(text_style.get("color"), "#000000")
        baseline = obj.get("text_style", {}).get("pdf_text_layout", {}).get("baseline_origin")
        baseline_y = float(baseline[1]) if isinstance(baseline, list) and len(baseline) >= 2 else box[1] + size
        baseline_x = box[0]
        ink_offset = text_style.get('ink_baseline_offset')
        if ink_offset:
            baseline_x, baseline_y = box[0] + ink_offset[0], box[1] + ink_offset[1]
        weight = "bold" if text_style.get("bold") else "normal"
        italic = "italic" if text_style.get("italic") else "normal"
        rotation = float(obj.get("rotation", 0.0) or 0.0) % 360.0
        if rotation and isinstance(baseline, list) and len(baseline) >= 2 and not ink_offset:
            # baseline_origin anchors the text as painted in the page (the
            # rotated footprint), but this element is painted in the
            # pre-rotation frame and rotated afterwards.  Counter-rotate the
            # page-space anchor about the box center, or the string lands
            # beside its true footprint by roughly (length - glyph height).
            baseline_x, baseline_y = float(baseline[0]), float(baseline[1])
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            angle = math.radians(-rotation)
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            dx, dy = baseline_x - cx, baseline_y - cy
            baseline_x = cx + dx * cos_a - dy * sin_a
            baseline_y = cy + dx * sin_a + dy * cos_a
        transform = _rotate_transform(rotation, box) if rotation else ""
        return f'<text x="{baseline_x:.5f}" y="{baseline_y:.5f}" font-family="{font}" font-size="{size:.5f}" fill="{color}" font-weight="{weight}" font-style="{italic}"{transform}>{text}</text>'
    if object_type not in {"preset_shape", "freeform", "connector"}:
        return None
    path = _path_data(obj)
    if not path and object_type == "preset_shape":
        path = _preset_path(obj)
    if not path and box:
        x, y, right, bottom = box
        path = f"M {x:.5f} {y:.5f} L {right:.5f} {y:.5f} L {right:.5f} {bottom:.5f} L {x:.5f} {bottom:.5f} Z"
    if not path:
        return None
    fill, fill_alpha, stroke, stroke_alpha, width, dash = _style(obj)
    canonical = obj.get("canonical_style") or {}
    gradient = (obj.get('style') or {}).get('gradient') or canonical.get('gradient')
    definitions = ''
    if gradient:
        if gradient.get('type') not in {'linear_gradient', 'linear'} or not gradient.get('stops'):
            raise ValueError(f"unsupported gradient type for {obj.get('id')}: {gradient.get('type')}")
        start, end = gradient.get('start_page'), gradient.get('end_page')
        if not start or not end:
            angle = math.radians(float(gradient.get('angle_deg', 0)))
            cx, cy = (box[0]+box[2])/2, (box[1]+box[3])/2
            length = abs((box[2]-box[0])*math.cos(angle)) + abs((box[3]-box[1])*math.sin(angle))
            dx, dy = math.cos(angle)*length/2, math.sin(angle)*length/2
            start, end = [cx-dx, cy-dy], [cx+dx, cy+dy]
        # MuPDF's SVG importer ignores gradient paint servers. Rasterize just
        # this fill inside its exact source path; keep source geometry intact.
        w, h = max(1, round((box[2]-box[0])*4)), max(1, round((box[3]-box[1])*4))
        mask_svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
                    f'viewBox="{box[0]} {box[1]} {box[2]-box[0]} {box[3]-box[1]}">'
                    f'<path d="{html.escape(path)}" fill="white" fill-rule="{canonical.get("fill_rule","nonzero")}"/></svg>')
        with fitz.open(stream=mask_svg.encode(), filetype='svg') as doc:
            mask = Image.open(io.BytesIO(doc[0].get_pixmap(alpha=True).tobytes('png'))).getchannel('A')
        xx = box[0] + (np.arange(w)+0.5)*(box[2]-box[0])/w
        yy = box[1] + (np.arange(h)+0.5)*(box[3]-box[1])/h
        plane = gradient.get('position_plane_page')
        if plane is not None:
            t = xx[None, :]*float(plane[0]) + yy[:, None]*float(plane[1]) + float(plane[2])
        else:
            delta = np.asarray(end)-np.asarray(start)
            t = ((xx[None,:]-start[0])*delta[0] + (yy[:,None]-start[1])*delta[1]) / max(float(delta@delta), 1e-12)
            interval = (gradient.get('source') or {}).get('projected_t_range')
            if interval and float(interval[1]) > float(interval[0]):
                t = (t-float(interval[0]))/(float(interval[1])-float(interval[0]))
        stops = sorted(gradient['stops'], key=lambda s: float(s['position']))
        colors = [tuple(int(_rgb(s['color'], '#000000').lstrip('#')[i:i+2], 16) for i in (0, 2, 4)) for s in stops]
        positions = [float(s['position']) for s in stops]
        pixels = np.zeros((h, w, 4), dtype='uint8')
        for channel in range(3):
            pixels[:, :, channel] = np.interp(t, positions, [c[channel] for c in colors]).astype('uint8')
        opacity = np.interp(t, positions, [float(s.get('alpha', gradient.get('alpha', 1))) for s in stops])
        pixels[:, :, 3] = np.clip(np.asarray(mask)*opacity*float(canonical.get('overall_alpha', 1)), 0, 255).astype('uint8')
        buffer = io.BytesIO(); Image.fromarray(pixels).save(buffer, format='PNG')
        href = 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
        definitions = (f'<image href="{href}" x="{box[0]}" y="{box[1]}" width="{box[2]-box[0]}" '
                       f'height="{box[3]-box[1]}" preserveAspectRatio="none"/>')
        fill, fill_alpha = 'none', 0
    stroke_info = canonical.get("stroke") or {}
    fill_rule = canonical.get("fill_rule", "nonzero")
    cap = stroke_info.get("line_cap", 1)
    if isinstance(cap, list):
        cap = max(cap, default=1)
    cap = {0: "butt", 1: "round", 2: "square"}.get(cap, "round")
    join = {0: "miter", 1: "round", 2: "bevel"}.get(stroke_info.get("line_join"), "round")
    arrows = _arrowhead_svg(obj, _commands(obj), stroke, stroke_alpha)
    dash_spec = _pdf_dash(obj, width, dash)
    dashed_stroke = ''
    if dash_spec and stroke != 'none' and width > 0 and stroke_alpha > 0:
        dashed_stroke = _dashed_stroke_svg(
            path, tuple(box), stroke, stroke_alpha*float(canonical.get('overall_alpha', 1)),
            width, dash_spec, cap, join)
        stroke = 'none'
    return (
        definitions + f'<path d="{html.escape(path)}" fill="{fill}" fill-opacity="{fill_alpha:.5f}" '
        f'stroke="{stroke}" stroke-opacity="{stroke_alpha:.5f}" stroke-width="{width:.5f}" '
        f'fill-rule="{fill_rule}" opacity="{float(canonical.get("overall_alpha", 1.0))}" '
        f'stroke-linejoin="{join}" stroke-linecap="{cap}"/>' + dashed_stroke + arrows
    )


def selected_svg(scene, scene_path, object_ids, size):
    """Emit selected objects, not pixels sampled from a composite render."""
    selected = set(object_ids)
    objects = [o for o in _objects(scene) if str(o.get("id")) in selected]
    if {str(o.get("id")) for o in objects} != selected:
        raise ValueError("selected render contains unknown source IDs")
    x0, y0, x1, y1 = scene["canvas"]["view_box"]
    elements = []
    for obj in sorted(objects, key=lambda o: float(o.get("z", 0))):
        if obj.get("type") in {"freeform", "preset_shape", "connector"} and not _path_data(obj):
            if obj.get("type") != "preset_shape" or _preset_path(obj) is None:
                raise ValueError(f"selected vector {obj.get('id')} has no supported source geometry")
        element = _object_svg(obj, scene_path)
        if not element:
            raise ValueError(f"cannot render selected object {obj.get('id')}")
        elements.append(element)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size[0]}" height="{size[1]}" '
            f'viewBox="{x0} {y0} {x1-x0} {y1-y0}">' + "".join(elements) + "</svg>")


def render_selected(scene, scene_path, object_ids, size, output_dir=None):
    """Transparent RGBA in page coordinates; white paint remains foreground."""
    svg = selected_svg(scene, scene_path, object_ids, size)
    with fitz.open(stream=svg.encode(), filetype="svg") as document:
        pixmap = document[0].get_pixmap(alpha=True)
        rgba = Image.open(io.BytesIO(pixmap.tobytes("png"))).convert("RGBA")
    if rgba.size != tuple(size):
        raise ValueError(f"renderer coordinate mismatch: {rgba.size} != {size}")
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "scene.svg").write_text(svg, encoding="utf-8")
        rgba.save(output_dir / "scene_rgba.png")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        rgb.save(output_dir / "scene.png")
    return rgba


def fully_occluded_image_ids(
    scene: dict[str, Any], scene_path: Path, size: tuple[int, int], *, alpha_floor: int = 2
) -> tuple[set[str], dict[str, Any]]:
    """Find image atoms whose paint is completely hidden by later objects.

    This uses the Scene's PDF display-list order and alpha compositing rather
    than bbox overlap alone.  A hidden image is excluded conservatively only
    when no pixel retains more than ``alpha_floor`` contribution after all
    later overlapping objects are painted.
    """

    ordered = sorted(enumerate(_objects(scene)), key=lambda item: float(item[1].get("z", 0)))
    already_nonvisual = set(str(value) for value in scene.get("nonvisual_object_ids", []))
    hidden: set[str] = set()
    records: list[dict[str, Any]] = []

    def overlaps(first: list[float] | None, second: list[float] | None) -> bool:
        return bool(first and second and min(first[2], second[2]) > max(first[0], second[0])
                    and min(first[3], second[3]) > max(first[1], second[1]))

    for position, (_, obj) in enumerate(ordered):
        object_id = str(obj.get("id", ""))
        if obj.get("type") != "image" or not object_id or object_id in already_nonvisual:
            continue
        target_box = _bbox(obj)
        try:
            target = np.asarray(
                render_selected(scene, scene_path, [object_id], size).getchannel("A"),
                dtype=np.float32,
            )
            later_ids = [
                str(candidate.get("id"))
                for _, candidate in ordered[position + 1:]
                if candidate.get("id") and overlaps(target_box, _bbox(candidate))
            ]
            if later_ids:
                cover = np.asarray(
                    render_selected(scene, scene_path, later_ids, size).getchannel("A"),
                    dtype=np.float32,
                )
                visible = target * (1.0 - cover / 255.0)
            else:
                visible = target
        except (OSError, ValueError, fitz.FileDataError) as exc:
            records.append({"id": object_id, "status": "unknown", "reason": str(exc)})
            continue
        source_opacity = float(target.sum())
        visible_opacity = float(visible.sum())
        visible_pixels = int(np.count_nonzero(visible > alpha_floor))
        status = "fully_occluded" if source_opacity <= alpha_floor or visible_pixels == 0 else "visible"
        if status == "fully_occluded":
            hidden.add(object_id)
        records.append({
            "id": object_id,
            "status": status,
            "visible_pixel_count": visible_pixels,
            "visible_opacity_ratio": (
                visible_opacity / source_opacity if source_opacity > 0 else 0.0
            ),
        })
    return hidden, {
        "format": "anything2fig-image-visibility-v1",
        "image_count": len(records),
        "fully_occluded_ids": sorted(hidden),
        "records": records,
    }


def render_scene(scene: dict[str, Any], scene_path: Path, output_dir: Path, scale: float = 4.0) -> dict[str, Any]:
    canvas = scene["canvas"]
    x0, y0, x1, y1 = [float(value) for value in canvas["view_box"]]
    width = max(1, round((x1 - x0) * scale))
    height = max(1, round((y1 - y0) * scale))
    output_dir.mkdir(parents=True, exist_ok=True)
    elements = [f'<rect x="{x0}" y="{y0}" width="{x1-x0}" height="{y1-y0}" fill="white"/>']
    # Scene z values are painted from low to high.  The page-sized white
    # object is skipped because the SVG canvas already supplies that backdrop.
    view_box = (x0, y0, x1, y1)
    for obj in sorted(_objects(scene), key=lambda item: float(item.get("z", 0))):
        if _is_page_background(obj, view_box):
            continue
        rendered = _object_svg(obj, scene_path)
        if rendered:
            elements.append(rendered)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{width}" height="{height}" viewBox="{x0} {y0} {x1-x0} {y1-y0}">' + "".join(elements) + "</svg>"
    )
    svg_path = output_dir / "scene.svg"
    png_path = output_dir / "scene.png"
    svg_path.write_text(svg, encoding="utf-8")
    document = fitz.open(stream=svg.encode("utf-8"), filetype="svg")
    try:
        pixmap = document[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
        pixmap.save(png_path)
    finally:
        document.close()
    return {
        "provider": "pymupdf_svg",
        "authoritative": False,
        "scene": str(scene_path.resolve()),
        "svg": str(svg_path.resolve()),
        "png": str(png_path.resolve()),
        "size": [pixmap.width, pixmap.height],
        "object_count": len(_objects(scene)),
    }


# --- four-quadrant inspection artifact (was render_semantic_quadrants) ------

CATEGORIES = ("text", "line", "shape", "image")
COLORS = {
    "text": "#E34A4A",
    "line": "#D95F02",
    "shape": "#377EB8",
    "image": "#4DAF4A",
}


def _category(obj: dict[str, Any]) -> str | None:
    semantic = obj.get("semantic") if isinstance(obj.get("semantic"), dict) else {}
    layer = str(semantic.get("layer", "")).lower()
    representation = str(semantic.get("representation", "")).lower()
    if representation == "pending" or layer == "unresolved":
        return None
    if layer in {"text", "formula_pending", "formula"} or representation in {"text", "formula", "native_text"}:
        return "text"
    if representation in {"line", "connector", "native_line"}:
        return "line"
    if representation in {"shape", "native_shape"}:
        return "shape"
    if representation in {"image", "svg"}:
        return "image"
    object_type = str(obj.get("type", ""))
    if object_type == "text":
        return "text"
    if object_type == "image":
        return "image"
    if object_type == "connector":
        return "line"
    if object_type == "preset_shape":
        return "shape"
    if object_type == "freeform":
        commands = obj.get("geometry", {}).get("exact_path", {}).get("commands", [])
        closed = any(str(command.get("op", "")).upper() == "Z" for command in commands)
        return "shape" if closed else "line"
    return None


def _is_background_object(obj: dict[str, Any], view_box: list[float]) -> bool:
    """Drop page-sized white rectangles from inspection masks."""
    if str(obj.get("type", "")) not in {"preset_shape", "freeform"}:
        return False
    box = _bbox(obj)
    if box is None:
        return False
    x0, y0, x1, y1 = view_box
    page_area = max(1.0, (x1 - x0) * (y1 - y0))
    overlap = max(0.0, min(box[2], x1) - max(box[0], x0)) * max(0.0, min(box[3], y1) - max(box[1], y0))
    fill = obj.get("canonical_style", {}).get("fill", {})
    rgb = str(fill.get("rgb") or "").upper()
    alpha = float(fill.get("alpha", 0.0) or 0.0)
    return rgb in {"#FFFFFF", "#FFF"} and alpha > 0.95 and overlap / page_area > 0.90


def _mask_path_data(obj: dict[str, Any]) -> str | None:
    geometry = obj.get("geometry", {})
    exact_path = geometry.get("exact_path", {})
    commands = exact_path.get("commands", []) if isinstance(exact_path, dict) else []
    parts: list[str] = []
    for command in commands:
        op = str(command.get("op", "")).upper()
        point = command.get("p")
        if op in {"M", "L"} and isinstance(point, list) and len(point) >= 2:
            parts.append(f"{op} {float(point[0]):.5f} {float(point[1]):.5f}")
        elif op == "C":
            c1, c2 = command.get("c1"), command.get("c2")
            if all(isinstance(item, list) and len(item) >= 2 for item in (c1, c2, point)):
                parts.append(
                    "C "
                    f"{float(c1[0]):.5f} {float(c1[1]):.5f} "
                    f"{float(c2[0]):.5f} {float(c2[1]):.5f} "
                    f"{float(point[0]):.5f} {float(point[1]):.5f}"
                )
        elif op == "Q":
            control = command.get("c") or command.get("c1")
            if isinstance(control, list) and len(control) >= 2 and isinstance(point, list) and len(point) >= 2:
                parts.append(
                    f"Q {float(control[0]):.5f} {float(control[1]):.5f} "
                    f"{float(point[0]):.5f} {float(point[1]):.5f}"
                )
        elif op == "Z":
            parts.append("Z")
    if parts:
        return " ".join(parts)

    vertices = geometry.get("vertices_page")
    if isinstance(vertices, list) and len(vertices) >= 2:
        return "M " + " L ".join(f"{float(p[0]):.5f} {float(p[1]):.5f}" for p in vertices if len(p) >= 2)
    points = obj.get("points")
    if isinstance(points, list) and len(points) >= 2:
        return "M " + " L ".join(f"{float(p[0]):.5f} {float(p[1]):.5f}" for p in points if len(p) >= 2)
    return None


def _svg_layer(scene: dict[str, Any], category: str, width: int, height: int) -> str:
    canvas = scene["canvas"]
    view_box = [float(value) for value in canvas["view_box"]]
    x0, y0, x1, y1 = view_box
    color = COLORS[category]
    elements: list[str] = []
    for obj in sorted(_objects(scene), key=lambda item: float(item.get("z", 0))):
        if _category(obj) != category:
            continue
        if _is_background_object(obj, view_box):
            continue
        if category in {"text", "image"}:
            box = _bbox(obj)
            if box is None:
                continue
            x, y, right, bottom = box
            elements.append(
                f'<rect x="{x:.5f}" y="{y:.5f}" width="{max(0.01, right-x):.5f}" '
                f'height="{max(0.01, bottom-y):.5f}" fill="{color}" fill-opacity="0.82"/>'
            )
            continue
        path = _mask_path_data(obj)
        if not path:
            box = _bbox(obj)
            if box is None:
                continue
            x, y, right, bottom = box
            path = f"M {x:.5f} {y:.5f} L {right:.5f} {y:.5f} L {right:.5f} {bottom:.5f} L {x:.5f} {bottom:.5f} Z"
        closed = path.endswith("Z") or category == "shape"
        if category == "line":
            elements.append(
                f'<path d="{html.escape(path)}" fill="none" stroke="{color}" '
                'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>'
            )
        else:
            elements.append(
                f'<path d="{html.escape(path)}" fill="{color if closed else "none"}" '
                f'fill-opacity="0.55" stroke="{color}" stroke-width="1.2" '
                'stroke-linejoin="round"/>'
            )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="{x0:.5f} {y0:.5f} {x1-x0:.5f} {y1-y0:.5f}">' + "".join(elements) + "</svg>"
    )


def _render_svg(svg: str, scale: float) -> Image.Image:
    document = fitz.open(stream=svg.encode("utf-8"), filetype="svg")
    try:
        page = document[0]
        pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=True)
        return Image.frombytes("RGBA", (pixmap.width, pixmap.height), pixmap.samples)
    finally:
        document.close()


def _load_background(
    background_path: Path | None,
    source_pdf: Path | None,
    width: int,
    height: int,
) -> Image.Image:
    if background_path is not None:
        return Image.open(background_path).convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
    if source_pdf is not None:
        document = fitz.open(source_pdf)
        try:
            page = document[0]
            matrix = fitz.Matrix(width / page.rect.width, height / page.rect.height)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples).convert("RGBA")
        finally:
            document.close()
    return Image.new("RGBA", (width, height), "white")


def render(
    scene_path: Path,
    output_dir: Path,
    scale: float,
    background_path: Path | None = None,
    source_pdf: Path | None = None,
) -> dict[str, Any]:
    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    canvas = scene["canvas"]
    view_box = [float(value) for value in canvas["view_box"]]
    width = max(1, round((view_box[2] - view_box[0]) * scale))
    height = max(1, round((view_box[3] - view_box[1]) * scale))
    output_dir.mkdir(parents=True, exist_ok=True)
    background = _load_background(background_path, source_pdf, width, height)

    layers: dict[str, Image.Image] = {}
    objects = _objects(scene)
    inventory = (scene.get('semantic_annotations') or {}).get('instances')
    if inventory is not None:
        member_ids = {sid for unit in inventory['instances'] for sid in unit['member_ids']}
        objects = [obj for obj in objects if str(obj['id']) in member_ids]
    counts: dict[str, int] = {category: 0 for category in CATEGORIES}
    for obj in objects:
        category = _category(obj)
        if category and not _is_background_object(obj, view_box):
            counts[category] += 1
    object_counts = dict(counts)
    if inventory is not None:
        counts = {category: sum(unit['category'] == category for unit in inventory['instances'])
                  for category in CATEGORIES}
    for category in CATEGORIES:
        mask = Image.new("L", (width, height))
        for obj in objects:
            if _category(obj) != category or _is_background_object(obj, view_box):
                continue
            rgba = render_selected(scene, scene_path, [str(obj["id"])], (width, height))
            mask = ImageChops.lighter(mask, rgba.getchannel("A"))
        image = Image.new("RGBA", (width, height), COLORS[category])
        image.putalpha(mask.point(lambda value: round(value * 0.35)))
        image.save(output_dir / f"{category}_mask.png")
        layers[category] = image

    quadrant = Image.new("RGBA", (width * 2, height * 2), "#EDEDED")
    labels = {"text": "TEXT", "line": "LINE", "shape": "SHAPE", "image": "IMAGE"}
    positions = {"text": (0, 0), "line": (width, 0), "shape": (0, height), "image": (width, height)}
    draw = ImageDraw.Draw(quadrant)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", max(16, width // 35))
    except OSError:
        font = ImageFont.load_default()
    for category in CATEGORIES:
        x, y = positions[category]
        panel = background.copy()
        panel.alpha_composite(layers[category])
        quadrant.alpha_composite(panel, (x, y))
        suffix = ' units' if inventory is not None else ''
        draw.text((x + 12, y + 10), f"{labels[category]} ({counts[category]}{suffix})", fill="#202020", font=font)
    quadrant_path = output_dir / "semantic_four_quadrants.png"
    quadrant.convert("RGB").save(quadrant_path)
    manifest = {
        "format": "anything2fig-semantic-four-quadrants-v1",
        "scene": str(scene_path.resolve()),
        "output": str(quadrant_path.resolve()),
        "scale": scale,
        "background": str(background_path.resolve()) if background_path else (str(source_pdf.resolve()) if source_pdf else None),
        "panel_size": [width, height],
        "counts": counts,
        "count_unit": 'semantic_instance' if inventory is not None else 'source_atom',
        "object_counts": object_counts,
        "unresolved_count": sum(_category(obj) is None for obj in objects),
        "layers": {category: str((output_dir / f"{category}_mask.png").resolve()) for category in CATEGORIES},
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Render scene semantic layers as a four-quadrant PNG")
    parser.add_argument("--scene", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--background", type=Path, help="original rendered PNG to keep behind each mask")
    parser.add_argument("--source-pdf", type=Path, help="source PDF to render with PyMuPDF when --background is omitted")
    parser.add_argument("--scale", type=float, default=4.0)
    args = parser.parse_args()
    print(json.dumps(render(
        args.scene.resolve(), args.output_dir.resolve(), args.scale,
        args.background.resolve() if args.background else None,
        args.source_pdf.resolve() if args.source_pdf else None,
    ), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
