"""Reconcile native objects with source paint, not auxiliary mask resources.

Identity requires actual control points (vectors) or decoded unmasked pixels
AND placement corners (images). Unknown evidence is reported, not deleted.
The only raster fallback is one isolated unsupported paint with its original
clip/mask ancestors; no source-page overlay and no dataset-specific rules.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import io
import math
from pathlib import Path

import fitz
from lxml import etree
import numpy as np
from PIL import Image

from . import image_clip_restore as svg_geometry
from .svg_paint_render import DEFINITION_TAGS, isolated_svg, render_svg
from .pdf_paint_render import PdfPaintRenderer


def _cloud(drawing):
    points = []
    for item in drawing.get("items", []):
        if item[0] in {"l", "c"}:
            points.extend(tuple(point) for point in item[1:])
        elif item[0] == "re":
            rect = item[1]
            points.extend(tuple(p) for p in (rect.tl, rect.tr, rect.br, rect.bl))
        elif item[0] == "qu":
            quad = item[1]
            points.extend(tuple(p) for p in (quad.ul, quad.ur, quad.lr, quad.ll))
    return np.asarray(points, dtype=float).reshape(-1, 2)


def _object_cloud(obj):
    commands = obj.get("geometry", {}).get("exact_path", {}).get("commands", [])
    points = [c[k] for c in commands for k in ("p", "c1", "c2") if k in c]
    return np.asarray(points, dtype=float).reshape(-1, 2)


def _cloud_error(first, second):
    """Control-point identity evidence, NOT a winding/topology classifier."""
    if not len(first) or not len(second):
        return math.inf
    def directed(a, b):
        worst = 0.0
        for start in range(0, len(a), 64):
            distances = np.sum((a[start:start + 64, None] - b[None]) ** 2, axis=-1)
            worst = max(worst, float(np.max(np.min(distances, axis=1))))
        return math.sqrt(worst)
    return max(directed(first, second), directed(second, first))


def _close_cloud(first, second, tolerance=0.05):
    # The cheap bounds test is on CONTROL points, not Bezier extrema/MuPDF rect.
    if not len(first) or not len(second):
        return False
    if max(np.max(abs(np.min(first, axis=0) - np.min(second, axis=0))),
           np.max(abs(np.max(first, axis=0) - np.max(second, axis=0)))) > tolerance:
        return False
    return _cloud_error(first, second) <= tolerance


def _bare_svg(root, node, matrix):
    bare = etree.Element(root.tag, nsmap=root.nsmap, attrib=dict(root.attrib))
    child = deepcopy(node)
    child.set("transform", "matrix(" + ",".join(str(v) for v in matrix) + ")")
    bare.append(child)
    return etree.tostring(bare)


def _svg_drawing(root, node, matrix):
    with fitz.open(stream=_bare_svg(root, node, matrix), filetype="svg") as svg:
        with fitz.open(stream=svg.convert_to_pdf(), filetype="pdf") as pdf:
            return pdf[0].get_drawings()


def _equivalent_native_path(root, leaf, destination, bbox, bounds, page_rect):
    """Keep editable vectors when their mask context has no visible effect.

    Compare native PDF contextual pixels with the same verified path rendered
    without ancestors. Match premultiplied RGB AND alpha over the full original
    bounds, so a cropped/partly transparent mask cannot pass by matching only
    its remaining fragment. This never changes alpha vs luminosity semantics.
    """
    bounds = fitz.Rect(bounds) & page_rect
    scale = min(6.0, math.sqrt(24_000_000 / (bounds.width*bounds.height)))
    with fitz.open(stream=_bare_svg(root, leaf['node'], leaf['matrix']), filetype='svg') as svg:
        with fitz.open(stream=svg.convert_to_pdf(), filetype='pdf') as pdf:
            pixmap = pdf[0].get_pixmap(matrix=fitz.Matrix(scale, scale), clip=bounds, alpha=True)
    expected = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, 4)
    with Image.open(destination) as im:
        observed = np.asarray(im.convert('RGBA'), dtype=np.float32)
    x, y = round(bbox[0]*scale)-pixmap.x, round(bbox[1]*scale)-pixmap.y
    h, w = observed.shape[:2]
    if x < 0 or y < 0 or x+w > pixmap.width or y+h > pixmap.height:
        return False
    canvas = np.zeros(expected.shape, dtype=np.float32)
    observed[:, :, :3] *= observed[:, :, 3:4]/255
    canvas[y:y+h, x:x+w] = observed
    delta = np.abs(expected.astype(np.float32)-canvas)
    # PDF real-valued colors versus SVG's 8-bit encoding can differ by one
    # byte across an otherwise identical flat fill.
    return float(delta.mean()) <= 1.0 and float((delta.max(axis=2)>12).mean()) <= .002


def _pixel_evidence(data):
    with Image.open(io.BytesIO(data)) as image:
        rgb = image.convert("RGB")
        digest = (rgb.size, hashlib.sha256(rgb.tobytes()).hexdigest())
        thumbnail = np.asarray(rgb.resize((48, 48)), dtype=np.float32)
    return digest, thumbnail


def _active_scissors(page):
    stack, result = [], {}
    for drawing in page.get_drawings(extended=True):
        level = int(drawing.get("level", 0))
        stack = [d for d in stack if int(d.get("level", 0)) < level]
        if drawing.get("type") == "clip":
            stack.append(drawing)
        if drawing.get("seqno") is not None:
            visible = fitz.Rect(page.rect)
            for clip in stack:
                visible &= clip["scissor"]
            result[int(drawing["seqno"])] = visible
    return result


def _fallback_object(identifier, destination, bbox, z, work_dir, source_ids, method):
    relative = destination.relative_to(work_dir).as_posix()
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return {
        "id": identifier, "type": "image", "space": "page", "bbox": bbox,
        "bbox_page": bbox, "geometry_bbox_page": bbox, "paint_bbox_page": bbox,
        "z": z, "path": relative, "asset_sha256": digest,
        "source_atom_ids": source_ids, "canonical_kind": "image", "semantic": [],
        "geometry": {"model": "image", "asset": {"path": relative, "sha256": digest}},
        "export_policy": "native_image", "provenance": {"method": method},
    }


def _confirmed_repeated_image(page, target, templates, work_dir, reference_cache):
    """Conservative fallback when SVG misreports a repeated image as empty.

    Require the SAME positive image xref and linear transform, bounded local
    alignment, matching opaque colors and a distinctive dark silhouette. A
    blank background or a nearby unrelated icon cannot certify an occurrence.
    """
    asset = target.get("geometry", {}).get("asset", {})
    xref = int(asset.get("xref", 0) or 0)
    matrix = target.get("geometry", {}).get("source_transform", [])
    if not xref or len(matrix) != 6:
        return None
    import cv2
    for template in templates:
        geometry = template.get("geometry", {})
        base = geometry.get("source_transform", [])
        if (template["id"] == target["id"] or geometry.get("asset", {}).get("xref") != xref
                or len(base) != 6 or max(abs(a - b) for a, b in zip(base[:4], matrix[:4])) > .001
                or template.get("provenance", {}).get("method") != "isolated_source_clip_mask_or_shading"):
            continue
        dx, dy = matrix[4] - base[4], matrix[5] - base[5]
        box = [template["bbox"][0] + dx, template["bbox"][1] + dy,
               template["bbox"][2] + dx, template["bbox"][3] + dy]
        if not page.rect.contains(fitz.Rect(box)):
            continue
        if not reference_cache:
            scale = min(6.0, math.sqrt(24_000_000 / (page.rect.width * page.rect.height)))
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            reference_cache.update(scale=scale, pixels=np.asarray(Image.frombytes(
                "RGB", (pixmap.width, pixmap.height), pixmap.samples)))
        scale, reference = reference_cache["scale"], reference_cache["pixels"]
        x0, y0, x1, y1 = [round(value * scale) for value in box]
        if x1 <= x0 or y1 <= y0:
            continue
        with Image.open(work_dir / template["path"]) as image:
            proposed = np.asarray(image.convert("RGBA").resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS))
        mask = (proposed[:, :, 3] > 240).astype(np.uint8) * 255
        distinctive = (mask > 0) & (np.min(proposed[:, :, :3], axis=-1) < 180)
        if np.sum(distinctive) < 30:
            continue
        radius = min(128, max(2, round(min(x1 - x0, y1 - y0) * .25)))
        if x0 - radius < 1 or y0 - radius < 1 or x1 + radius >= reference.shape[1] or y1 + radius >= reference.shape[0]:
            continue
        region = reference[y0 - radius:y1 + radius, x0 - radius:x1 + radius]
        scores = cv2.matchTemplate(region, proposed[:, :, :3], cv2.TM_SQDIFF, mask=mask)
        _, _, position, _ = cv2.minMaxLoc(scores)
        sx, sy = position[0] - radius, position[1] - radius
        crop = reference[y0 + sy:y1 + sy, x0 + sx:x1 + sx]
        color_error = float(np.mean(abs(crop.astype(float) - proposed[:, :, :3])[mask > 0]))
        outline = np.zeros(distinctive.shape, dtype=bool)
        for oy in (-1, 0, 1):
            for ox in (-1, 0, 1):
                neighborhood = reference[y0 + sy + oy:y1 + sy + oy, x0 + sx + ox:x1 + sx + ox]
                outline |= np.min(neighborhood, axis=-1) < 230
        agreement = float(np.mean(outline[distinctive]))
        if color_error > 6 or agreement < .95:
            continue
        box = [box[0] + sx / scale, box[1] + sy / scale,
               box[2] + sx / scale, box[3] + sy / scale]
        result = deepcopy(template)
        result.update(id=target["id"], bbox=box, bbox_page=box,
                      geometry_bbox_page=box, paint_bbox_page=box,
                      source_atom_ids=target.get("source_atom_ids", [target["id"]]))
        result["geometry"]["source_transform"] = matrix
        result["provenance"].update(method="repeated_xref_confirmed_by_source_pixels",
                                    template_id=template["id"], color_mae=color_error,
                                    silhouette_agreement=agreement)
        return result
    return None


def reconcile_source_paints(pdf_path: Path, shape_scene, image_scene, work_dir: Path,
                            image_clip_report=None):
    """Return repaired copies and an auditable report; inputs remain immutable."""
    shapes, images = deepcopy(shape_scene), deepcopy(image_scene)
    report = {"format": "pdf-source-paint-v1", "records": [], "warnings": []}
    records = report["records"]
    diagnoses = {r["object_id"]: r.get("reason")
                 for r in (image_clip_report or {}).get("records", [])}
    with fitz.open(pdf_path) as document:
        page = document[0]
        try:
            xml, _ = svg_geometry._sanitize_svg_xml(page.get_svg_image(text_as_path=True))
            root = etree.fromstring(xml.encode(), parser=etree.XMLParser(
                resolve_entities=False, no_network=True))
        except (ValueError, etree.XMLSyntaxError, RuntimeError) as error:
            report["warnings"].append({"reason": "source_svg_unavailable", "message": str(error)})
            return shapes, images, report
        by_id = {node.get("id"): node for node in root.iter() if node.get("id")}
        source_drawings = page.get_drawings()
        clouds = {d["seqno"]: _cloud(d) for d in source_drawings}
        cloud_bounds = {seq: (np.min(c, axis=0), np.max(c, axis=0))
                        for seq, c in clouds.items() if len(c)}
        scissors = _active_scissors(page)
        bboxlog = page.get_bboxlog()
        try:
            native_renderer = PdfPaintRenderer(document)
        except (ValueError, RuntimeError) as error:
            native_renderer = None
            report["warnings"].append({"reason": "native_paint_renderer_unavailable", "message": str(error)})
        original_images = images.get("objects", [])
        retained_images, image_infos = [], None
        for obj in original_images:
            matrix = obj.get('geometry', {}).get('source_transform', [])
            xref = obj.get('geometry', {}).get('asset', {}).get('xref', 0)
            outside = (len(matrix) == 6 and (fitz.Rect(svg_geometry._bbox(
                svg_geometry._transform_corners(matrix))) & page.rect).is_empty)
            if outside and xref:
                if image_infos is None:
                    image_infos = page.get_image_info(xrefs=True)
                verified = any(info.get('xref') == xref
                               and svg_geometry._transform_corner_error(info['transform'], matrix) < .05
                               for info in image_infos)
                if verified:
                    records.append({'object_id': obj['id'], 'reason': 'outside_source_page'})
                    continue
            retained_images.append(obj)
        original_images = retained_images
        # A rawdict xref=0 bitmap can be an auxiliary soft-mask/shading buffer.
        # If the complete reachable paint inventory contains NO BI/EI image,
        # it cannot be a real inline image. Geometry overlap with an SVG
        # shading raster is not evidence of an independent image occurrence.
        no_inline_paints = (native_renderer is not None and not any(
            parsed.inline_images for parsed in native_renderer.inventory.parses.values()))
        if no_inline_paints:
            retained_images = []
            for obj in original_images:
                asset = obj.get('geometry', {}).get('asset', {})
                if asset.get('xref') == 0:
                    records.append({'object_id': obj['id'],
                                    'reason': 'auxiliary_mask_buffer_without_inline_paint'})
                else:
                    retained_images.append(obj)
            original_images = retained_images
        fingerprints = {}
        for obj in original_images:
            xref = int(obj.get("geometry", {}).get("asset", {}).get("xref", 0) or 0)
            try:
                data = (document.extract_image(xref)["image"] if xref > 0
                        else (work_dir / obj["path"]).read_bytes())
                fingerprints[obj["id"]] = _pixel_evidence(data)
            except (OSError, ValueError, KeyError) as error:
                report["warnings"].append({"object_id": obj["id"], "reason": "image_identity_unavailable",
                                           "message": str(error)})

        leaves, clip_clouds, used_images, used_slots = [], [], set(), set()
        last_seq = -1
        # Collect geometric clip evidence separately; definitions are NOT paint.
        for clip in root.iter():
            if etree.QName(clip).localname != "clipPath":
                continue
            for node in clip.iter():
                if etree.QName(node).localname != "path":
                    continue
                chain = list(node.iterancestors())[::-1] + [node]
                matrix = svg_geometry._composed_transform(chain[chain.index(clip):])
                if matrix is not None:
                    clip_clouds.extend(_cloud(d) for d in _svg_drawing(root, node, matrix))
        for node in root.iter():
            tag = etree.QName(node).localname
            if tag not in {"path", "image", "use"}:
                continue
            chain = list(node.iterancestors())[::-1] + [node]
            if any(etree.QName(p).localname in DEFINITION_TAGS for p in chain[:-1]):
                continue
            matrix = svg_geometry._composed_transform(chain)
            if matrix is None:
                report["warnings"].append({"reason": "unsupported_svg_transform"})
                continue
            leaf = {"node": node, "matrix": matrix, "kind": tag, "seq": None,
                    "masked": any(p.get("mask") for p in chain), "matches": [], "clouds": [],
                    "geometric_image_ids": [], "ambiguous": False}
            if tag == "path":
                ds = _svg_drawing(root, node, matrix)
                leaf["clouds"] = [_cloud(d) for d in ds]
                candidates = set()
                for sd, cloud in zip(ds, leaf["clouds"]):
                    if not len(cloud):
                        continue
                    lower, upper = np.min(cloud, axis=0), np.max(cloud, axis=0)
                    for drawing in source_drawings:
                        seq = drawing["seqno"]
                        if seq not in cloud_bounds or not all(m in drawing["type"] for m in sd["type"]):
                            continue
                        # Coincident geometry can have different colors and
                        # occurrence order. Check the actual painted component.
                        if any(
                            sd.get(key) is not None and drawing.get(key) is not None
                            and max(abs(a - b) for a, b in zip(sd[key], drawing[key])) > .012
                            for mode, key in (("f", "fill"), ("s", "color"))
                            if mode in sd["type"]):
                            continue
                        bounds = cloud_bounds[seq]
                        if max(np.max(abs(lower - bounds[0])), np.max(abs(upper - bounds[1]))) > .05:
                            continue
                        if _close_cloud(cloud, clouds[seq]):
                            candidates.add(seq)
                candidates = sorted(candidates)
                following = [seq for seq in candidates if seq > last_seq]
                leaf["seq"] = min(following) if following else (min(candidates) if candidates else None)
            else:
                reference = (by_id.get(node.get("{http://www.w3.org/1999/xlink}href", "")[1:])
                             if tag == "use" else node)
                if reference is None or etree.QName(reference).localname != "image":
                    continue  # e.g. text glyph uses: handled by native text.
                href = reference.get("{http://www.w3.org/1999/xlink}href", "")
                if not href.startswith("data:"):
                    continue
                unit = svg_geometry._unit_image_transform(matrix, x=float(node.get("x", 0)),
                    y=float(node.get("y", 0)), width=float(reference.get("width", 0)),
                    height=float(reference.get("height", 0)))
                leaf["unit"] = unit
                fingerprint, thumbnail = _pixel_evidence(base64.b64decode(href.split(",", 1)[1]))
                geometric = [o for o in original_images if o["id"] not in used_images
                    and o["id"] in fingerprints
                    and svg_geometry._transform_corner_error(
                        o.get("geometry", {}).get("source_transform", []), unit) < .05]
                leaf["geometric_image_ids"] = [o["id"] for o in geometric]
                matches = [o for o in geometric if fingerprints[o["id"]][0] == fingerprint]
                exact_pixel_match = bool(matches)
                if not matches and geometric:
                    scores = [(float(np.mean((fingerprints[o["id"]][1] - thumbnail) ** 2)), o)
                              for o in geometric]
                    best = min(score for score, _ in scores)
                    if best < 25:
                        matches = [o for score, o in scores if score <= best + .01]
                # Never choose between different resources just by nearest bbox.
                if len(matches) > 1 and exact_pixel_match:
                    # Same decoded unmasked pixels AND placement transform:
                    # the source leaf's own context defines the visible alpha.
                    # Consume equivalent resources, preferring a proved paint
                    # slot/positive xref over an auxiliary buffer. Do not make
                    # this equivalence claim for approximate thumbnail matches.
                    matches.sort(key=lambda o: (
                        o.get("geometry", {}).get("paint_order_evidence", {}).get("matched_bboxlog_seqno") is None,
                        not bool(o.get("geometry", {}).get("asset", {}).get("xref")), o["id"]))
                    records.append({"object_id": matches[0]["id"], "reason": "equivalent_image_pixels_and_transform",
                                    "candidate_ids": [o["id"] for o in matches]})
                    matches = matches[:1]
                if len(matches) == 1:
                    leaf["matches"] = [matches[0]["id"]]
                    used_images.add(matches[0]["id"])
                elif matches:
                    leaf["ambiguous"] = True
                    report["warnings"].append({"reason": "ambiguous_image_occurrence",
                                              "object_ids": [o["id"] for o in matches]})
                box = svg_geometry._bbox(svg_geometry._transform_corners(unit))
                slots = [seq for seq, row in enumerate(bboxlog)
                         if row[0] == "fill-image" and seq not in used_slots
                         and max(abs(a - b) for a, b in zip(box, row[1])) < .05]
                if leaf["matches"] and slots:
                    following = [seq for seq in slots if seq > last_seq]
                    leaf["seq"] = min(following) if following else min(slots)
                    used_slots.add(leaf["seq"])
            if leaf["seq"] is not None:
                last_seq = max(last_seq, leaf["seq"])
            leaves.append(leaf)

        visible_clouds = [cloud for leaf in leaves for cloud in leaf["clouds"]]
        retained_shapes = []
        for obj in shapes.get("objects", []):
            cloud = _object_cloud(obj)
            seq = math.floor(float(obj.get("z", 0)) + 1e-7)
            actual = clouds.get(seq, np.empty((0, 2)))
            verified = _close_cloud(cloud, actual)
            if (verified and (fitz.Rect(obj.get('paint_bbox_page', obj['bbox']))
                              & page.rect).is_empty):
                records.append({'object_id': obj['id'], 'reason': 'outside_source_page', 'seqno': seq})
                continue
            if verified and seq in scissors and scissors[seq].is_empty:
                records.append({"object_id": obj["id"], "reason": "outside_active_pdf_clip", "seqno": seq})
                continue
            # A contour used ONLY as a clip does not have its own fill paint.
            # This is positive structural evidence, not a size/preset heuristic.
            clip_only = (bool(cloud.size) and not verified
                         and not obj.get("provenance", {}).get("is_clip_color_supply")
                         and any(_close_cloud(cloud, c) for c in clip_clouds)
                         and not any(_close_cloud(cloud, c) for c in visible_clouds))
            if clip_only:
                records.append({"object_id": obj["id"], "reason": "clip_definition_not_independent_paint"})
                continue
            obj.setdefault("provenance", {})["source_paint_verified"] = verified
            retained_shapes.append(obj)
        shapes["objects"] = retained_shapes

        # MuPDF drawings can include paints executed inside a soft mask before
        # the visible body paint with identical geometry. A greedy extraction
        # style match can therefore borrow the mask's black fill and paint slot.
        # Correct only orphan slots, using unique source-path isolation AND a
        # full RGBA match to one visible SVG occurrence, never geometry alone.
        visible_slots = {leaf['seq'] for leaf in leaves if leaf['kind'] == 'path'}
        if native_renderer:
            for ordinal, obj in enumerate(shapes['objects']):
                seq = math.floor(float(obj.get('z', 0)) + 1e-7)
                identity = obj.get('provenance', {}).get('path_id')
                if (seq in visible_slots or not identity
                        or not obj.get('provenance', {}).get('source_paint_verified')
                        or obj.get('style', {}).get('fill') in (None, 'none')):
                    continue
                cloud = _object_cloud(obj)
                candidates = [leaf for leaf in leaves if leaf['kind'] == 'path'
                              and leaf['seq'] is not None
                              and any(_close_cloud(cloud, c) for c in leaf['clouds'])]
                if not candidates:
                    continue
                box = obj.get('paint_bbox_page', obj['bbox'])
                bounds = [box[0]-1, box[1]-1, box[2]+1, box[3]+1]
                destination = work_dir/'assets/source_paint'/f'identity_{ordinal:05d}.png'
                try:
                    bbox = native_renderer.render('path', identity, destination, bounds)
                    confirmed = [leaf for leaf in candidates if bbox is not None
                                 and _equivalent_native_path(root, leaf, destination,
                                                             bbox, bounds, page.rect)]
                except (ValueError, RuntimeError, OSError) as error:
                    report['warnings'].append({'object_id': obj['id'],
                        'reason': 'native_path_style_identity_unavailable', 'message': str(error)})
                    continue
                if len(confirmed) != 1:
                    continue
                leaf = confirmed[0]
                drawings = _svg_drawing(root, leaf['node'], leaf['matrix'])
                if len(drawings) != 1 or drawings[0].get('fill') is None:
                    continue
                drawing = drawings[0]
                color = '#' + ''.join(f'{round(255*max(0, min(1, c))):02X}'
                                      for c in drawing['fill'])
                alpha = drawing.get('fill_opacity', 1.0)
                before = {'z': obj['z'], 'fill': obj['style']['fill'],
                          'fill_alpha': obj['style'].get('fill_alpha', 1.0)}
                obj['style'].update(fill=color, fill_alpha=alpha)
                obj['z'] = float(leaf['seq']) + .0001
                canonical = obj.get('canonical_style', {})
                canonical.setdefault('fill', {}).update(type='solid', rgb=color, alpha=alpha,
                                                        raw=list(drawing['fill']))
                canonical.setdefault('source_style', {}).update(fill=list(drawing['fill']),
                                                                fill_opacity=alpha)
                obj['provenance']['source_style_identity'] = 'unique_native_path_rgba_and_svg'
                records.append({'object_id': obj['id'], 'reason': 'mask_program_style_collision',
                                'before': before, 'after': {'z': obj['z'], 'fill': color,
                                                           'fill_alpha': alpha}})

        # Resolve missing shading order in the gap between verified anchors.
        # Exact fill-shade slots are preferred; interpolation is disclosed.
        for index, leaf in enumerate(leaves):
            if leaf["seq"] is not None:
                leaf["z"] = float(leaf["seq"]) + .0001
                continue
            before = next((r["seq"] for r in reversed(leaves[:index]) if r["seq"] is not None), -1)
            after = next((r["seq"] for r in leaves[index + 1:] if r["seq"] is not None), len(bboxlog))
            start = next((i + 1 for i in range(index - 1, -1, -1) if leaves[i]["seq"] is not None), 0)
            stop = next((i for i in range(index + 1, len(leaves)) if leaves[i]["seq"] is not None), len(leaves))
            missing = [r for r in leaves[start:stop] if r["kind"] != "path"]
            slots = [s for s in range(max(before + 1, 0), after) if bboxlog[s][0] == "fill-shade"]
            if leaf["kind"] != "path" and len(slots) == len(missing) and slots:
                leaf["z"] = float(slots[missing.index(leaf)]) + .0001
            elif after > before:
                leaf["z"] = before + (after - before) * (index - start + 1) / (stop - start + 1)
                leaf["order_approximate"] = True

        render_failures, empty_renders, confirmed_empty_images = set(), set(), set()
        by_shape_id = {o['id']: o for o in shapes.get('objects', [])}
        def render_leaf(index, leaf, source_ids):
            if "z" not in leaf:
                report["warnings"].append({"reason": "unresolved_source_paint_order", "leaf_index": index})
                render_failures.add(index)
                return None
            destination = work_dir / "assets/source_paint" / f"paint_{index:05d}.png"
            native_identity, native_kind = None, None
            if leaf['kind'] == 'path':
                members = [by_shape_id[identifier] for identifier in source_ids if identifier in by_shape_id]
                paths = {o.get('provenance', {}).get('path_id') for o in members}
                if len(paths) == 1 and None not in paths:
                    native_identity, native_kind = next(iter(paths)), 'path'
            elif leaf["matches"]:
                native_identity = by_image_id[leaf["matches"][0]].get("geometry", {}).get("asset", {}).get("xref")
                native_kind = 'image'
            native_shade = (int(leaf["z"] + 1e-7) if not leaf.get("order_approximate")
                            and bboxlog[int(leaf["z"] + 1e-7)][0] == "fill-shade" else None)
            native_ok = False
            if native_renderer and (native_identity or native_shade is not None):
                try:
                    kind, identity = ((native_kind, native_identity) if native_identity else ("shade", native_shade))
                    bounds = (svg_geometry._bbox(svg_geometry._transform_corners(leaf["unit"]))
                              if "unit" in leaf else list(page.rect))
                    if kind == 'path' and members:
                        boxes = [o.get('paint_bbox_page', o['bbox']) for o in members]
                        bounds = [min(b[0] for b in boxes)-1, min(b[1] for b in boxes)-1,
                                  max(b[2] for b in boxes)+1, max(b[3] for b in boxes)+1]
                    box = native_renderer.render(kind, identity, destination, bounds)
                    native_ok = True
                except (ValueError, RuntimeError) as error:
                    report["warnings"].append({"reason": "native_paint_fallback_to_svg", "leaf_index": index,
                                              "message": str(error)})
            try:
                if not native_ok:
                    box = render_svg(isolated_svg(root, leaf["node"]), destination,
                                     page.rect.width, page.rect.height)
            except (OSError, ValueError, RuntimeError) as error:
                report["warnings"].append({"reason": "source_paint_fallback_failed", "leaf_index": index,
                                          "error_type": type(error).__name__, "message": str(error)})
                render_failures.add(index)
                return None
            if box is None:
                if (native_ok and native_kind == 'image'
                        and native_renderer.proves_empty_image(native_identity, bounds)):
                    confirmed_empty_images.add(index)
                    return None
                # Empty isolated rendering is NOT proof that source paint is
                # invisible: exporter mask semantics or unsupported contexts
                # can turn visible fills/shadows into transparent pixels.
                empty_renders.add(index)
                report['warnings'].append({'reason': 'empty_source_paint_unconfirmed',
                    'leaf_index': index, 'object_ids': source_ids,
                    'paint_engine': 'native_pdf' if native_ok else 'svg'})
                return None
            if native_ok and native_kind == 'path':
                try:
                    leaf['native_path_equivalent'] = _equivalent_native_path(
                        root, leaf, destination, box, bounds, page.rect)
                except (ValueError, RuntimeError, OSError) as error:
                    report['warnings'].append({'reason': 'native_path_equivalence_unavailable',
                        'leaf_index': index, 'message': str(error)})
            identifier = source_ids[0] if len(source_ids) == 1 else f"SOURCE_PAINT_{index:05d}"
            obj = _fallback_object(identifier, destination, box, leaf["z"], work_dir,
                                   source_ids, "isolated_source_clip_mask_or_shading")
            obj["provenance"].update(source_svg_leaf=index, order_approximate=leaf.get("order_approximate", False),
                                     paint_engine="native_pdf" if native_ok else "svg")
            return obj

        by_image_id = {o["id"]: o for o in original_images}
        restored, removed_images, reference_cache = {}, set(), {}
        for index, leaf in enumerate(leaves):
            if leaf["kind"] == "path":
                # Use mask context only for filled vectors. Empty masked SVG
                # strokes are not sufficient proof to delete native PDF lines.
                members = [o for o in shapes["objects"] if leaf["seq"] is not None
                           and math.floor(float(o["z"]) + 1e-7) == leaf["seq"]
                           and o.get("style", {}).get("fill") not in (None, "none")]
                if leaf["masked"] and members:
                    fallback = render_leaf(index, leaf, [o["id"] for o in members])
                    if leaf.get('native_path_equivalent'):
                        records.append({'object_ids': [o['id'] for o in members],
                            'reason': 'masked_vector_equivalent_native_retained', 'applied': False})
                    elif index not in render_failures and index not in empty_renders:
                        ids = {o["id"] for o in members}
                        shapes["objects"] = [o for o in shapes["objects"] if o["id"] not in ids]
                        if fallback:
                            shapes["objects"].append(fallback)
                        records.append({"object_ids": sorted(ids), "reason": "masked_vector_paint_context",
                                        "visible": fallback is not None})
                # Isotropic rotation/reflection has one exact native pen width.
                node, matrix = leaf["node"], leaf["matrix"]
                if node.get("stroke") in (None, "none") or not node.get("stroke-width"):
                    continue
                a, b, c, d = matrix[:4]
                sx, sy = math.hypot(a, b), math.hypot(c, d)
                if not sx or abs(sx - sy) > sx * 1e-4 or abs(a * c + b * d) > sx * sy * 1e-4:
                    continue
                width = float(node.get("stroke-width")) * sx
                if not math.isfinite(width) or width <= 0:
                    # PDF zero-width means a device hairline, not invisible.
                    # Preserve the native-width approximation rather than
                    # replacing it by an unsupported zero-width PPT outline.
                    continue
                for obj in shapes["objects"]:
                    if (leaf["seq"] is None or math.floor(float(obj["z"]) + 1e-7) != leaf["seq"]
                            or not obj.get("provenance", {}).get("source_paint_verified")):
                        continue
                    line = obj.get("style", {}) if obj["type"] == "connector" else obj.get("style", {}).get("line", {})
                    if abs(line.get("width_pt", width) - width) > .01:
                        records.append({"object_id": obj["id"], "reason": "rotation_invariant_stroke_width",
                                        "before": line.get("width_pt"), "after": width})
                        line["width_pt"] = width
                        if "stroke" in obj.get("canonical_style", {}):
                            obj["canonical_style"]["stroke"]["width"] = width
                continue
            identifiers = leaf["matches"]
            if leaf["ambiguous"]:
                continue  # Preserve ambiguous originals; do not add a duplicate fallback.
            # Ordinary, uniquely placed images with no SVG mask stay native.
            # A rectangular crop already recovered natively also stays native.
            needs_context = leaf["masked"] or not identifiers
            if identifiers:
                obj = by_image_id[identifiers[0]]
                if leaf["seq"] is not None:
                    obj["z"] = leaf["z"]
                # Native crop restore may not support arbitrary clip/rotation.
                needs_context |= diagnoses.get(identifiers[0]) in {
                    "transformed_image_with_nontrivial_clip", "non_rectangular_or_unparsed_clip",
                    "empty_clip_intersection", "sheared_image"}
            # An already recovered native gradient at the exact shading slot
            # must not be rendered a second time by the SVG image fallback.
            if not identifiers and any(
                o.get("style", {}).get("gradient")
                and abs(float(o["z"]) - leaf.get("z", -1)) < .001
                for o in shapes["objects"]):
                continue
            if not needs_context:
                restored.update({identifier: by_image_id[identifier] for identifier in identifiers})
                continue
            fallback = render_leaf(index, leaf, identifiers)
            if index in confirmed_empty_images:
                removed_images.update(identifiers)
                records.append({'object_ids': identifiers,
                    'reason': 'native_pdf_empty_image_confirmed', 'visible': False,
                    'evidence': 'zero_native_alpha_over_complete_verified_pdf_placement'})
                continue
            if index in render_failures or index in empty_renders:
                if index in empty_renders:
                    repeated = (_confirmed_repeated_image(page, by_image_id[identifiers[0]],
                        list(restored.values()), work_dir, reference_cache) if identifiers else None)
                    if repeated:
                        repeated['z'] = leaf['z']
                        restored[identifiers[0]] = repeated
                        records.append({'object_id': identifiers[0],
                            'reason': 'repeated_image_confirmed_by_source_pixels',
                            'template_id': repeated['provenance']['template_id']})
                        continue
                restored.update({identifier: by_image_id[identifier] for identifier in identifiers})
                continue
            if fallback:
                if identifiers:
                    original = by_image_id[identifiers[0]]
                    fallback["geometry"]["source_transform"] = original["geometry"].get("source_transform")
                    fallback["geometry"]["asset"]["xref"] = original["geometry"]["asset"].get("xref", 0)
                    restored[identifiers[0]] = fallback
                else:
                    restored[fallback["id"]] = fallback
            records.append({"object_ids": identifiers, "reason": "image_clip_mask_or_shading_context",
                            "visible": fallback is not None, "order_approximate": leaf.get("order_approximate", False)})

        for obj in original_images:
            if obj["id"] in restored or obj['id'] in removed_images:
                continue
            asset = obj.get("geometry", {}).get("asset", {})
            evidence = obj.get("geometry", {}).get("paint_order_evidence", {})
            # MuPDF can expose a vector/shading mask as an xref=0 image even
            # WITH a fill-image bboxlog entry. A real inline image has a visible
            # SVG image occurrence; a definition-only buffer does not. Geometry
            # evidence protects inline images when decoding identity is unsure.
            possible_visible_image = any(obj["id"] in leaf["geometric_image_ids"]
                                         and not leaf["matches"] for leaf in leaves)
            if (asset.get("xref") == 0 and not possible_visible_image
                    and obj["id"] not in used_images
                    and not any(w["reason"] == "unsupported_svg_transform" for w in report["warnings"])):
                records.append({"object_id": obj["id"], "reason": "auxiliary_mask_buffer_not_visible_paint"})
                continue
            restored[obj["id"]] = obj
            if obj["id"] not in used_images:
                report["warnings"].append({"object_id": obj["id"], "reason": "unresolved_image_retained"})
        images["objects"] = sorted(restored.values(), key=lambda o: (o["z"], o["id"]))
        if native_renderer:
            native_renderer.close()
        if render_failures:
            # Do not remove a clip supply while the replacement shading failed
            # to materialize. Roll back this optional stage as one transaction.
            for record in records:
                record["applied"] = False
            report.update(changed_count=0, rolled_back=True)
            return deepcopy(shape_scene), deepcopy(image_scene), report
    report["changed_count"] = sum(r.get('applied') is not False for r in records)
    return shapes, images, report
