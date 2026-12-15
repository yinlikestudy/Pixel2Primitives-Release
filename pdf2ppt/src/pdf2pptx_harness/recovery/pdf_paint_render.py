"""Render isolated image/shading paint with MuPDF's actual PDF mask engine.

Only an in-memory DERIVED document is rewritten. Stable source bytes, graphics
state, clips, Form resources and soft-mask programs remain intact. Other body
paints are neutralized through the harness's operator-level rewrite primitive.
"""
from collections import OrderedDict
import math
import re

import fitz
import numpy as np
from PIL import Image

from ..extraction import pdf_core


def _soft_masks(document, xref):
    """Find soft masks inside direct resource/ExtGState dictionaries too.

    xref_get_key(xref, 'SMask') alone misses /Resources/ExtGState inline
    dictionaries. Tokenization avoids treating strings/comments as resources.
    """
    tokens = list(pdf_core.iter_tokens(document.xref_object(xref).encode('latin-1')))
    for index, token in enumerate(tokens[:-1]):
        if token.kind != 'name' or token.value != b'/SMask':
            continue
        value = tokens[index + 1]
        if value.value == b'<<':
            depth, end = 1, index + 2
            while end < len(tokens) and depth:
                depth += (tokens[end].value == b'<<') - (tokens[end].value == b'>>')
                end += 1
            if depth:
                raise ValueError('Unbalanced soft-mask dictionary')
            yield 'dict', tokens[index + 1:end]
        elif (index + 3 < len(tokens) and value.kind == 'word'
              and value.value.isdigit() and tokens[index + 3].value == b'R'):
            mask = int(value.value)
            if pdf_core.subtype(document, mask) == '/Image':
                yield 'image', mask
            else:
                yield 'dict', list(pdf_core.iter_tokens(document.xref_object(mask).encode('latin-1')))


def _mask_programs(document):
    protected, pending = set(), []
    for xref in range(1, document.xref_length()):
        for kind, value in _soft_masks(document, xref):
            if kind == 'image':
                protected.add(value)
                continue
            for index, token in enumerate(value[:-3]):
                if (token.kind == 'name' and token.value == b'/G'
                        and value[index + 1].value.isdigit() and value[index + 3].value == b'R'):
                    pending.append(int(value[index + 1].value))
    while pending:
        xref = pending.pop()
        if xref in protected:
            continue
        protected.add(xref)
        if pdf_core.subtype(document, xref) == "/Form":
            pending.extend(pdf_core.resource_references(document, xref, "XObject").values())
    return protected


class PdfPaintRenderer:
    """Bounded cache of isolated native PDF resource programs, not page crops."""
    def __init__(self, document, max_cached=4):
        self.source_bytes = document.tobytes()
        self.inventory = pdf_core.collect_inventory(document)
        self.protected = _mask_programs(document)
        self.max_cached = max_cached
        self.cache = OrderedDict()
        self.last_render = None
        self.image_placements = None
        self.shade_slots = [seq for seq, row in enumerate(document[0].get_bboxlog())
                            if row[0] == "fill-shade"]

    def close(self):
        for document in self.cache.values():
            document.close()
        self.cache.clear()

    def _isolate(self, kind, identity):
        key = kind, identity
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        selected_path, selected_sh = None, None
        if kind == 'path':
            record = self.inventory.records.get(identity)
            if (record is None or record.path.paint not in pdf_core.VISIBLE_PAINTS
                    or len(record.instances) != 1 or record.instances[0].page != 0):
                raise ValueError('Cannot prove a unique native path occurrence')
            selected_path = identity
        elif kind == "shade":
            events = [e for e in self.inventory.shading_events if e[0] == 0]
            if len(events) != len(self.shade_slots) or identity not in self.shade_slots:
                raise ValueError("Cannot prove native shading occurrence order")
            ordinal = self.shade_slots.index(identity)
            selected_path = events[ordinal][1]
            if selected_path is None:
                matches = [e for e in self.inventory.clipped_shadings
                           if e["page"] == 0 and e["shading_event_index"] == ordinal]
                if len(matches) != 1:
                    raise ValueError("Cannot prove explicit shading occurrence")
                selected_sh = matches[0]["stream_xref"], matches[0]["paint"].start
        elif kind != 'image':
            raise ValueError(f'Unsupported isolated paint kind: {kind}')
        document = fitz.open(stream=self.source_bytes, filetype="pdf")
        try:
            for xref, parsed in self.inventory.parses.items():
                if xref in self.protected:
                    # A mask program reused as visible body paint requires
                    # occurrence-level Form cloning; do not guess here.
                    if any(p.paint in pdf_core.VISIBLE_PAINTS for p in parsed.paths):
                        raise ValueError("Mask program also used as visible body paint")
                    continue
                stream = bytearray(document.xref_stream(xref))
                for path in parsed.paths:
                    if path.paint in pdf_core.VISIBLE_PAINTS and path.path_id != selected_path:
                        pdf_core._neutralize_path_paint(stream, path)
                for event in parsed.do_events:
                    resources = {pdf_core.resource_references(document, owner, "XObject").get(event.resource_name)
                                 for owner in self.inventory.resource_owners.get(xref, set())}
                    resources.discard(None)
                    if resources and all(pdf_core.subtype(document, r) == "/Image" for r in resources):
                        if not (kind == "image" and resources == {identity}):
                            stream[event.start:event.end] = b" " * (event.end - event.start)
                for start, end in parsed.inline_images:
                    stream[start:end] = b" " * (end - start)
                for start, end in parsed.shadings:
                    if (xref, start) != selected_sh:
                        stream[start:end] = b" " * (end - start)
                for start, end in parsed.text_blocks:
                    segment = bytes(stream[start:end])
                    if re.search(rb"[4-7]\s+Tr\b", segment):
                        raise ValueError("Unsupported text clipping in isolated PDF paint")
                    # Empty show strings, not whole BT blocks: retain q/Q,
                    # opacity/style operators and text-state side effects.
                    for token in pdf_core.iter_tokens(segment):
                        if token.kind in {"string", "hex"}:
                            empty = b"()" if token.kind == "string" else b"<>"
                            stream[start + token.start:start + token.end] = empty + b" " * (token.end - token.start - 2)
                document.update_stream(xref, bytes(stream))
            self.cache[key] = document
            while len(self.cache) > self.max_cached:
                self.cache.popitem(last=False)[1].close()
            return document
        except Exception:
            document.close()
            raise

    def render(self, kind, identity, path, bbox, scale=6.0, max_pixels=24_000_000):
        self.last_render = None
        document = self._isolate(kind, identity)
        bounds = fitz.Rect(bbox) & document[0].rect
        if bounds.is_empty:
            return None
        scale = min(scale, math.sqrt(max_pixels / (bounds.width * bounds.height)))
        pixmap = document[0].get_pixmap(matrix=fitz.Matrix(scale, scale), clip=bounds, alpha=True)
        pixels = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, 4).copy()
        alpha = pixels[:, :, 3:4].astype(float)
        # MuPDF samples are premultiplied; PNG/PIL expect straight RGB alpha.
        pixels[:, :, :3] = np.clip(np.divide(pixels[:, :, :3].astype(float) * 255,
            alpha, out=np.zeros(pixels[:, :, :3].shape), where=alpha > 0), 0, 255).round().astype(np.uint8)
        image = Image.fromarray(pixels, "RGBA")
        crop = image.getchannel("A").getbbox()
        if crop is None:
            self.last_render = {'kind': kind, 'identity': identity,
                                'bounds': list(bbox), 'rasterized_empty': True}
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        image.crop(crop).save(path)
        return [(pixmap.x + crop[0]) / scale, (pixmap.y + crop[1]) / scale,
                (pixmap.x + crop[2]) / scale, (pixmap.y + crop[3]) / scale]

    def proves_empty_image(self, identity, bounds):
        """Require real native zero-alpha pixels over a complete PDF placement.

        A caller returning None, empty SVG, failed render, or incomplete crop
        is not this evidence. Repeated resources are safe here: the isolated
        PDF retains every occurrence, yet none painted in this full placement.
        """
        evidence = self.last_render
        if (not evidence or evidence['kind'] != 'image'
                or evidence['identity'] != identity
                or max(abs(a-b) for a, b in zip(evidence['bounds'], bounds)) > .001):
            return False
        if self.image_placements is None:
            with fitz.open(stream=self.source_bytes, filetype='pdf') as source:
                self.image_placements = source[0].get_image_info(xrefs=True)
        return any(info.get('xref') == identity
                   and max(abs(a-b) for a, b in zip(info['bbox'], bounds)) < .05
                   for info in self.image_placements)
