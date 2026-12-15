"""Render audited source text using PDF glyph outlines, not decoded Unicode.

Raw span IDs determine ownership. Exact character origins bind those spans to
MuPDF's glyph uses; all ancestor clips/transforms and referenced definitions
are retained. No page crop, OCR, system font or neighboring paint is substituted.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
import base64
from copy import deepcopy
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
import re
import unicodedata
import xml.etree.ElementTree as ET

import fitz
import numpy as np
from PIL import Image

SVG = 'http://www.w3.org/2000/svg'
XLINK = 'http://www.w3.org/1999/xlink'
# MuPDF's SVG reader expects unprefixed SVG tags and the literal xlink prefix.
# ElementTree's automatic ns0/ns1 serialization can silently lose glyph uses.
ET.register_namespace('', SVG)
ET.register_namespace('xlink', XLINK)
SCHEMA = 'source-pdf-text-glyphs-v1'
TOLERANCE = 0.002  # PDF points, only exporter floating-point roundoff.


def _tag(element):
    return element.tag.rsplit('}', 1)[-1]


def _matrix(value):
    if not value:
        return fitz.Matrix(1, 0, 0, 1, 0, 0)
    match = re.fullmatch(r'matrix\(([^)]+)\)', value.strip())
    if not match:
        raise ValueError(f'unsupported PDF SVG transform: {value}')
    return fitz.Matrix(*map(float, re.split(r'[,\s]+', match[1].strip())))


def _parse_glyph_svg(svg):
    """Repair XML-invalid *data-text metadata* only, never painted geometry."""
    replacements = 0

    def legal(code):
        return (code in (9, 10, 13) or 0x20 <= code <= 0xD7FF
                or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF)

    def attribute(match):
        nonlocal replacements

        def entity(item):
            nonlocal replacements
            code = int(item[1], 16) if item[1] else int(item[2])
            if legal(code):
                return item[0]
            replacements += 1
            return '\ufffd'

        body = re.sub(r'&#(?:x([0-9a-fA-F]+)|([0-9]+));', entity, match[2])
        clean = []
        for char in body:
            if not legal(ord(char)):
                replacements += 1
                char = '\ufffd'
            clean.append(char)
        return 'data-text=' + match[1] + ''.join(clean) + match[1]

    normalized = re.sub(r'\bdata-text=([\"\'])(.*?)\1', attribute, svg, flags=re.DOTALL)
    return ET.fromstring(normalized), replacements


def _glyph_index(root, metrics=None):
    index = defaultdict(list)

    def visit(element, parent, parent_fill='#000000'):
        if _tag(element) == 'defs':
            return
        matrix = _matrix(element.get('transform')) * parent
        fill = element.get('fill', parent_fill)
        if _tag(element) == 'use' and 'data-text' in element.attrib:
            origin = fitz.Point(float(element.get('x', 0)), float(element.get('y', 0))) * matrix
            key = (element.get('data-text'), math.floor(origin.x / TOLERANCE),
                   math.floor(origin.y / TOLERANCE))
            index[key].append((element, origin))
            if metrics is not None:
                metrics[element] = {'matrix': matrix, 'fill': fill}
        for child in element:
            visit(child, matrix, fill)

    visit(root, fitz.Matrix(1, 0, 0, 1, 0, 0))
    return index


def _find_glyphs(index, char, span=None, metrics=None):
    x, y = char['origin']
    bx, by = math.floor(x / TOLERANCE), math.floor(y / TOLERANCE)
    candidates = [(element, origin) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
            for element, origin in index.get((char['c'], bx + dx, by + dy), [])
            if abs(origin.x - x) <= TOLERANCE and abs(origin.y - y) <= TOLERANCE]
    nearest = _nearest(candidates, x, y)
    if len(nearest) > 1 and span is not None and metrics is not None:
        colors = {metrics[el]['fill'].lower() for el in nearest}
        expected = f'#{span["color"]:06x}'
        # Same-position overprints can be distinguished by their actual paint,
        # but identical-color repeats stay ambiguous rather than being guessed.
        if len(colors) > 1 and expected in colors:
            nearest = [el for el in nearest if metrics[el]['fill'].lower() == expected]
    return nearest


def _nearest(candidates, x, y):
    if not candidates:
        return []
    distance = lambda p: (p.x - x) ** 2 + (p.y - y) ** 2
    best = min(distance(origin) for _, origin in candidates)
    # Distinct replays 0.001 pt apart are distinct source glyphs, not ties.
    return [element for element, origin in candidates if distance(origin) <= best + 1e-10]


def _trace_binding(glyph_positions, trace_positions, char, span, metrics=None):
    """Bind by the PDF's painted glyph ID when Unicode differs or is expanded."""
    x, y = char['origin']
    bx, by = math.floor(x / TOLERANCE), math.floor(y / TOLERANCE)
    traces, candidates = [], []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            key = bx + dx, by + dy
            traces.extend(t for t in trace_positions.get(key, [])
                          if t['font'] == span['font']
                          and abs(t['origin'][0] - x) <= TOLERANCE
                          and abs(t['origin'][1] - y) <= TOLERANCE)
            candidates.extend((el, origin) for el, origin in glyph_positions.get(key, [])
                              if abs(origin.x - x) <= TOLERANCE and abs(origin.y - y) <= TOLERANCE)
    if not traces:
        return []
    closest = min((t['origin'][0] - x) ** 2 + (t['origin'][1] - y) ** 2 for t in traces)
    gids = {t['gid'] for t in traces
            if (t['origin'][0] - x) ** 2 + (t['origin'][1] - y) ** 2 <= closest + 1e-10}
    matches = []
    for el, origin in candidates:
        href = el.get(f'{{{XLINK}}}href') or el.get('href', '')
        suffix = re.search(r'_(\d+)$', href)
        matrix = metrics[el]['matrix'] if metrics is not None else _matrix(el.get('transform'))
        # rawdict measures sqrt(abs(det(text_matrix))), whereas texttrace uses
        # baseline scale. They legitimately differ under anisotropic scaling.
        raw_size = math.sqrt(abs(matrix.a * matrix.d - matrix.b * matrix.c))
        trace_size = math.hypot(matrix.a, matrix.b)
        if (suffix and int(suffix[1]) in gids and abs(raw_size - span['size']) < 0.002
                and any(t['gid'] == int(suffix[1]) and abs(t['size'] - trace_size) < 0.002
                        for t in traces)):
            matches.append((el, origin))
    return _nearest(matches, x, y)


def _references(element):
    refs = set()
    for node in element.iter():
        for key, value in node.attrib.items():
            if key in ('href', f'{{{XLINK}}}href') and value.startswith('#'):
                refs.add(value[1:])
            refs.update(re.findall(r'url\(#([^)]*)\)', value))
    return refs


def _paint_order(root):
    paints = []

    def visit(element):
        if _tag(element) == 'defs':
            return
        if _tag(element) in {'path', 'image', 'use'}:
            paints.append(element)
        else:
            for child in element:
                visit(child)

    visit(root)
    nontext, suffix_at = [], {}
    for node in paints:
        if _tag(node) == 'use' and 'data-text' in node.attrib:
            suffix_at[node] = len(nontext)
        else:
            nontext.append(node)
    return nontext, suffix_at


def _raster_svg(svg, size):
    root = ET.fromstring(svg)
    root.set('width', str(size[0]))
    root.set('height', str(size[1]))
    with fitz.open(stream=ET.tostring(root), filetype='svg') as document:
        pixmap = document[0].get_pixmap(alpha=True)
        return Image.open(io.BytesIO(pixmap.tobytes('png'))).convert('RGBA')


def _visible_svg(root, selected, definitions, prefix, width, height, scale, offset,
                 nontext, suffix_at, cover_cache, raster_scale):
    """Preserve later non-text occlusion instead of resurrecting covered ink.

    Unoccluded text stays pure glyph paths. Only affected paint runs use a
    transparent, tightly bounded original-glyph tile, never a composite crop.
    The alpha of later PDF paint attenuates ink, including translucent covers.
    """
    size = (max(1, round(width * raster_scale)), max(1, round(height * raster_scale)))
    runs = defaultdict(set)
    for glyph in selected:
        runs[suffix_at[glyph]].add(glyph)
    fragments, affected, visible = [], False, False
    for suffix, glyphs in sorted(runs.items()):
        run_prefix = prefix + str(suffix) + '_'
        source_svg = _isolated_svg(root, glyphs, definitions, run_prefix,
                                   width, height, [1, 1], [0, 0])
        rgba = _raster_svg(source_svg, size)
        alpha = np.asarray(rgba.getchannel('A')).astype(np.uint16)
        if suffix not in cover_cache:
            if len(cover_cache) >= 4:
                cover_cache.popitem(last=False)
            suffix_svg = _isolated_svg(root, set(nontext[suffix:]), definitions,
                                      'cover_', width, height, [1, 1], [0, 0])
            cover_cache[suffix] = np.asarray(_raster_svg(suffix_svg, size).getchannel('A'))
        cover_cache.move_to_end(suffix)
        cover = cover_cache[suffix]
        if not np.any((alpha > 0) & (cover > 0)):
            visible |= bool(alpha.any())
            fragments.append(_isolated_svg(root, glyphs, definitions, run_prefix,
                                           width, height, scale, offset))
            continue
        affected = True
        remaining = ((alpha * (255 - cover.astype(np.uint16)) + 127) // 255).astype('uint8')
        visible |= bool(remaining.any())
        rgba.putalpha(Image.fromarray(remaining))
        box = rgba.getbbox()
        if box is None:
            continue
        tile = io.BytesIO()
        rgba.crop(box).save(tile, format='PNG')
        href = 'data:image/png;base64,' + base64.b64encode(tile.getvalue()).decode('ascii')
        sx, sy = width / size[0] * scale[0], height / size[1] * scale[1]
        fragments.append(f'<image x="{offset[0] + box[0] * sx}" y="{offset[1] + box[1] * sy}" '
                         f'width="{(box[2] - box[0]) * sx}" height="{(box[3] - box[1]) * sy}" '
                         f'href="{href}" preserveAspectRatio="none"/>')
    return '<g>' + ''.join(fragments) + '</g>', affected, visible


def _isolated_svg(root, selected, definitions, prefix, width, height, scale, offset):
    """Prune paint, not clip/transform ancestors; copy only required defs."""
    def prune(element):
        if _tag(element) == 'defs':
            return None
        if element in selected:
            return deepcopy(element)
        children = [kept for child in element if (kept := prune(child)) is not None]
        if not children:
            return None
        result = ET.Element(element.tag, element.attrib)
        result.extend(children)
        return result

    content = prune(root)
    result = ET.Element(f'{{{SVG}}}svg', {
        'width': str(width), 'height': str(height),
        'viewBox': f'0 0 {width} {height}', 'preserveAspectRatio': 'none'})
    if content is None:  # A whitespace-only source object has no visible ink.
        return ET.tostring(result, encoding='unicode')
    pending, included = _references(content), set()
    defs = ET.SubElement(result, f'{{{SVG}}}defs')
    while pending:
        key = min(pending)
        pending.remove(key)
        if key in included:
            continue
        if key not in definitions:
            raise ValueError(f'PDF glyph SVG has an unresolved reference: {key}')
        node = deepcopy(definitions[key])
        defs.append(node)
        included.add(key)
        pending.update(_references(node) - included)
    result.extend(list(content))
    # Each object is a standalone snippet. Namespace IDs before snippets are
    # combined in one selected SVG to avoid clip/font collisions.
    for node in result.iter():
        if 'id' in node.attrib:
            node.set('id', prefix + node.get('id'))
        for key, value in list(node.attrib.items()):
            if key in ('href', f'{{{XLINK}}}href') and value.startswith('#'):
                node.set(key, '#' + prefix + value[1:])
            elif 'url(#' in value:
                node.set(key, re.sub(r'url\(#([^)]*)\)',
                                    lambda m: f'url(#{prefix}{m[1]})', value))
    if list(scale) != [1, 1] or list(offset) != [0, 0]:
        wrapper = ET.Element(f'{{{SVG}}}g', {
            'transform': f'matrix({scale[0]},0,0,{scale[1]},{offset[0]},{offset[1]})'})
        wrapper.append(result)
        result = wrapper
    return ET.tostring(result, encoding='unicode')


def prepare_source_text_glyphs(scene, source_pdf, output, *, raster_scale=4):
    """Attach a portable rendering asset without changing text or ownership.

    Unsupported / ambiguous glyph bindings fail explicitly; they must never
    quietly become a screenshot crop or a different font. Source files remain
    read-only. The asset contains only retained source text, never other paint.
    """
    from scene_render import _objects

    result = deepcopy(scene)
    objects = [o for o in _objects(result) if o.get('type') == 'text'
               and (o.get('provenance') or {}).get('source_native_text_id')]
    if not objects:
        return result, {'status': 'not_needed', 'object_count': 0}
    source_pdf, output = Path(source_pdf), Path(output)
    digest = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
    if any(o['provenance'].get('source_pdf_sha256') != digest for o in objects):
        raise ValueError('source text glyphs: source PDF hash mismatch')
    with fitz.open(source_pdf) as document:
        if not document.is_pdf or document.is_encrypted or document.page_count != 1:
            raise ValueError('source glyphs require an unencrypted one-page PDF')
        page = document[0]
        if page.rotation:
            raise ValueError('source glyphs require an unrotated source PDF')
        width, height = page.rect.width, page.rect.height
        root, sanitized_metadata = _parse_glyph_svg(page.get_svg_image(text_as_path=True))
        spans = [span for block in page.get_text('rawdict').get('blocks', [])
                 if block.get('type') == 0 for line in block['lines'] for span in line['spans']]
        traces = page.get_texttrace()
    glyph_metrics = {}
    index = _glyph_index(root, glyph_metrics)
    glyph_positions, trace_positions = defaultdict(list), defaultdict(list)
    for entries in index.values():
        for element, origin in entries:
            glyph_positions[(math.floor(origin.x / TOLERANCE),
                             math.floor(origin.y / TOLERANCE))].append((element, origin))
    for trace in traces:
        if trace['type'] == 3 or trace.get('opacity', 1) <= 0:
            continue
        for _, gid, origin, _ in trace['chars']:
            if gid < 0:  # Unicode continuation: not a separately painted glyph.
                continue
            trace_positions[(math.floor(origin[0] / TOLERANCE),
                             math.floor(origin[1] / TOLERANCE))].append(
                {'font': trace['font'], 'size': trace['size'], 'gid': gid, 'origin': origin})
    definitions = {el.get('id'): el for el in root.iter() if el.get('id')}
    nontext, suffix_at = _paint_order(root)
    cover_cache, hidden, partial = OrderedDict(), [], []
    atlas, bindings, owners, missing = {}, {}, {}, []
    trace_matched, continuations = 0, 0
    for obj in objects:
        ids = obj.get('source_text_object_ids') or [obj['provenance']['source_native_text_id']]
        selected = set()
        for sid in ids:
            match = re.fullmatch(r'NATIVE_TEXT_(\d+)', sid)
            if not match or int(match[1]) >= len(spans):
                raise ValueError(f'invalid source span identity for {obj["id"]}: {sid}')
            span = spans[int(match[1])]
            previous_char, previous_glyphs = None, []
            for char in span['chars']:
                found = _find_glyphs(index, char, span, glyph_metrics)
                bbox = char['bbox']
                continuation = previous_char and previous_glyphs and (
                    char['c'] == previous_char['c'] or any(
                        unicodedata.normalize('NFKD', el.get('data-text', '')).endswith(
                            previous_char['c'] + char['c']) for el in previous_glyphs))
                if (not found and continuation
                        and (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]) <= 1e-10):
                    # rawdict expands ligatures and supplementary mappings into
                    # zero-ink continuation characters; get_texttrace uses gid=-1.
                    continuations += 1
                    continue
                if not found:
                    found = _trace_binding(glyph_positions, trace_positions, char, span, glyph_metrics)
                    trace_matched += bool(found)
                if not found and not char['c'].isspace() and not char.get('synthetic'):
                    missing.append({'object_id': obj['id'], 'span_id': sid,
                                    'origin': list(char['origin'])})
                selected.update(found)
                previous_char, previous_glyphs = char, found
        for glyph in selected:
            owner = owners.setdefault(glyph, obj['id'])
            if owner != obj['id']:
                raise ValueError(f'ambiguous PDF glyph ownership: {owner}, {obj["id"]}')
        provenance = obj['provenance']
        atlas[obj['id']], affected, visible = _visible_svg(
            root, selected, definitions, 'gt_' + hashlib.sha256(obj['id'].encode()).hexdigest()[:16] + '_',
            width, height, provenance['coordinate_scale'], provenance['coordinate_offset'],
            nontext, suffix_at, cover_cache, raster_scale)
        if affected:
            (partial if visible else hidden).append(obj['id'])
        bindings[obj['id']] = {'source_span_ids': ids, 'glyph_uses': len(selected)}
    if missing:
        raise ValueError(f'cannot bind {len(missing)} PDF glyphs to original outlines; '
                         f'first unmatched: {missing[:3]}')
    relative = Path('assets/source_text_glyphs.json')
    payload = json.dumps({'schema': SCHEMA, 'source_pdf_sha256': digest,
                          'objects': atlas, 'bindings': bindings}, ensure_ascii=False)
    asset = output / relative
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text(payload + '\n', encoding='utf-8')
    for obj in objects:
        obj['source_glyph_render'] = {'path': relative.as_posix(), 'key': obj['id'],
                                    'source_pdf_sha256': digest}
    return result, {'status': 'complete', 'method': 'source_pdf_glyph_outlines',
                    'source_pdf_sha256': digest, 'asset': relative.as_posix(),
                    'object_count': len(objects), 'glyph_uses': len(owners),
                    'text_content_changed': False, 'classification_changed': False,
                    'system_fonts_used': False, 'bindings': bindings,
                    'glyph_id_bindings': trace_matched, 'nonpainted_continuations': continuations,
                    'sanitized_svg_text_metadata': sanitized_metadata,
                    'fully_occluded_objects': hidden, 'partially_occluded_objects': partial,
                    'occlusion_policy': 'multiply original glyph alpha by transmittance of later PDF nontext paint',
                    'occlusion_raster_scale': raster_scale}


@lru_cache(maxsize=16)
def _read_atlas(path, mtime_ns, size):
    result = json.loads(Path(path).read_text(encoding='utf-8'))
    if result.get('schema') != SCHEMA:
        raise ValueError('unsupported source glyph atlas schema')
    return result


def source_glyph_svg(obj, scene_path):
    reference = obj['source_glyph_render']
    path = (Path(scene_path).parent / reference['path']).resolve()
    stat = path.stat()
    atlas = _read_atlas(str(path), stat.st_mtime_ns, stat.st_size)
    if atlas['source_pdf_sha256'] != reference['source_pdf_sha256']:
        raise ValueError('source glyph atlas identity mismatch')
    return atlas['objects'][reference['key']]
