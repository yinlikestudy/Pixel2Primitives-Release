"""Contour evidence and conservative vector transparency-group recovery."""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def _segment(kind, points):
    points = tuple(tuple(float(v) for v in point) for point in points)
    reverse = tuple(reversed(points))
    # Rounding is used only for ordering, never for the measured coordinates.
    key = lambda ps: tuple(round(v, 3) for p in ps for v in p)
    return kind, min((points, reverse), key=key)


def _ordered(segments):
    return sorted(segments, key=lambda s: (s[0], tuple(
        round(v, 3) for p in s[1] for v in p)))


def command_segments(commands, *, filled=False):
    """Normalize absolute recovery commands; retain cubic control points."""
    # A segment bag loses the relative winding of compound fill contours.
    # Do not certify holes/nonzero fills from this evidence alone.
    if filled and sum(c["op"] == "move" for c in commands) > 1:
        return []
    segments = []
    start = current = None

    def close():
        if current is not None and start is not None:
            if max(abs(a - b) for a, b in zip(current, start)) > 1e-4:
                segments.append(_segment("l", (current, start)))

    for command in commands:
        op = command["op"]
        if op == "move":
            if filled:
                close()
            current = start = command["point"]
        elif op in {"line", "cubic"} and current is not None:
            end = command["to"]
            if op == "cubic":
                segments.append(_segment("c", (current, command["control1"],
                                                command["control2"], end)))
            elif max(abs(a - b) for a, b in zip(current, end)) > 1e-4:
                segments.append(_segment("l", (current, end)))
            current = end
        elif op == "close":
            close()
            current = start
    if filled:
        close()
    return _ordered(segments)


def drawing_segments(drawing):
    commands = []
    current = start = None
    filled = "f" in str(drawing.get("type", ""))
    for item in drawing.get("items", []):
        kind = item[0]
        if kind in {"l", "c"}:
            origin, end = tuple(item[1]), tuple(item[-1])
            if current is None or max(abs(a - b) for a, b in zip(current, origin)) > 1e-4:
                commands.append({"op": "move", "point": origin})
                start = origin
            if kind == "l":
                commands.append({"op": "line", "to": end})
            else:
                commands.append({"op": "cubic", "control1": item[2],
                                 "control2": item[3], "to": end})
            current = end
        elif kind in {"re", "qu"}:
            shape = item[1]
            points = ([shape.tl, shape.tr, shape.br, shape.bl] if kind == "re"
                      else [shape.ul, shape.ur, shape.lr, shape.ll])
            commands.append({"op": "move", "point": points[0]})
            commands.extend({"op": "line", "to": p} for p in points[1:])
            commands.append({"op": "close"})
            current = start = tuple(points[0])
        else:
            return []  # Unknown geometry must not count as positive evidence.
    if drawing.get("closePath") and current is not None and start is not None:
        commands.append({"op": "close"})
    return command_segments(commands, filled=filled)


def contour_error(first, second):
    """Return a max coordinate error only for the same segment topology."""
    if not first or len(first) != len(second):
        return None
    if any(a[0] != b[0] for a, b in zip(first, second)):
        return None
    return max(abs(x - y) for a, b in zip(first, second)
               for p, q in zip(a[1], b[1]) for x, y in zip(p, q))


def recover_group_opacity(
    extended: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recover isolated Normal groups containing one vector drawing.

    MuPDF child alpha excludes enclosing group alpha. Do not distribute group
    alpha across multiple independent drawings: that changes their overlaps.
    A single fs drawing uses component alpha, with an explicit approximation
    warning for its fill/stroke overlap. Arbitrary group compositing (including
    images, text, soft masks, non-Normal blending) is not implemented here.
    """
    stack = []
    groups = []
    drawings = []
    memberships = []
    for record in extended:
        level = int(record.get("level", 0))
        while stack and level <= stack[-1]["level"]:
            stack.pop()
        if record.get("type") == "group":
            group = {"index": len(groups), "level": level,
                     "opacity": float(record.get("opacity", 1.0)),
                     "isolated": bool(record.get("isolated", False)),
                     "knockout": bool(record.get("knockout", False)),
                     "blendmode": record.get("blendmode", "Normal"),
                     "drawing_indices": []}
            groups.append(group)
            stack.append(group)
        elif record.get("type") in {"f", "s", "fs"}:
            for group in stack:
                group["drawing_indices"].append(len(drawings))
            drawings.append(dict(record))
            memberships.append(list(stack))

    records = []
    for group in groups:
        if group["opacity"] == 1.0 and group["blendmode"] == "Normal":
            continue
        reason = None
        if group["blendmode"] != "Normal" or not group["isolated"] or group["knockout"]:
            reason = "unsupported_group_compositing"
        elif len(group["drawing_indices"]) != 1:
            reason = "group_requires_multi_drawing_compositing"
        group["status"] = "unsupported" if reason else "applied"
        record = {k: v for k, v in group.items() if k != "drawing_indices"}
        record["drawing_seqnos"] = [drawings[i].get("seqno") for i in group["drawing_indices"]]
        record["reason"] = reason
        record["method"] = None if reason else "single_vector_component_alpha"
        record["warnings"] = []
        if not reason and drawings[group["drawing_indices"][0]]["type"] == "fs":
            record["warnings"].append("fill_stroke_overlap_alpha_is_approximate")
        records.append(record)

    for drawing, parents in zip(drawings, memberships):
        applied = [g for g in parents if g.get("status") == "applied"]
        if not applied:
            continue
        factor = 1.0
        for group in applied:
            factor *= group["opacity"]
        evidence = {"group_indices": [g["index"] for g in applied],
                    "opacity_factor": factor,
                    "method": "single_vector_component_alpha"}
        for key in ("fill_opacity", "stroke_opacity"):
            if drawing.get(key) is not None:
                evidence["original_" + key] = drawing[key]
                drawing[key] = float(drawing[key]) * factor
        drawing["group_opacity_evidence"] = evidence
    return drawings, {"format": "pdf-vector-group-opacity-v1",
                      "scope": "vector_component_alpha_not_general_group_compositing",
                      "applied_count": sum(r["status"] == "applied" for r in records),
                      "unsupported_count": sum(r["status"] == "unsupported" for r in records),
                      "records": records}
