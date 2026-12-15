"""Shared geometry and shape-classification helpers for PDF reconstruction.

The former standalone PDF-shape manifest builder was removed. This module now
provides only the geometry, compound-arrow, image-order, and render-scene
helpers reused by the active recovery pipeline.

============================ 中文模块概述 ============================
本模块基于“计算机图形学”的思路，为“PDF -> 可编辑 PPTX”转换提供可复用的
几何与形状分类辅助逻辑。旧的 standalone shape manifest 入口已移除。

* 路径几何命令与精确包围盒计算；
* 复合箭头识别与图片绘制顺序对齐；
* 渲染场景的字体和透明度字段准备。
关键术语：
  - drawing / painting op：PDF 内容流里的一次绘制操作（fill/stroke/both）。
  - subpath（子路径）：一段连续的路径，遇到不连续或显式 close 即断开。
  - bboxlog：PyMuPDF 提供的显示列表（display list）绘制包围盒日志，用于 z 序对齐。
  - fill/stroke pair（填充/描边配对）：同一几何被分别填充和描边两次的常见 PDF 惯例。
"""

from __future__ import annotations

import math
from collections import Counter
from copy import deepcopy
from typing import Any, Iterable, Mapping, Sequence

import numpy as np


ROUND_DIGITS = 6
EPSILON = 1e-7
# 中文：ROUND_DIGITS 为所有坐标统一保留的小数位数（避免浮点噪声）；
# EPSILON 是几何比较的容差（判断两点是否重合、系数是否为零等均用它）。


def _canonical_font_name(value: Any) -> str:
    """Translate common PDF PostScript names to Office family names.

    中文：把常见的 PDF PostScript 字体名归一化为 Office 字体族名。
    例如 TimesNewRomanPSMT / TimesNewRomanPS-BoldMT 等各种变体统一映射为
    "Times New Roman"，Helvetica 系映射为 "Arial"。参数 value 为原始字体名，
    返回归一化后的字体名；若无匹配则原样返回，空值兜底为 "Arial"。
    """

    name = str(value or "").strip()
    aliases = {
        "TimesNewRomanPSMT": "Times New Roman",
        "TimesNewRomanPS-BoldMT": "Times New Roman",
        "TimesNewRomanPS-ItalicMT": "Times New Roman",
        "TimesNewRomanPS-BoldItalicMT": "Times New Roman",
        "ArialMT": "Arial",
        "Arial-BoldMT": "Arial",
        "Arial-ItalicMT": "Arial",
        "Arial-BoldItalicMT": "Arial",
        "Helvetica": "Arial",
        "Helvetica-Bold": "Arial",
    }
    return aliases.get(name, name or "Arial")


def _prepare_render_scene(scene: dict[str, Any]) -> None:
    """Carry canonical alpha/font facts into the constrained renderer schema.

    中文：把“规范化的透明度（alpha）与字体”信息写入受约束的渲染器 schema。
    - 对 preset_shape / freeform：从 canonical_style 里取填充与描边的 alpha，
      写入 style.fill_alpha 与 style.line.alpha；
    - 对 text：保留原始 PDF 字体名到 source_pdf_font，并把 font 归一化为 Office 名。
    直接原地修改 scene，无返回值。
    """

    for item in scene.get("objects", []):
        canonical_style = item.get("canonical_style", {})
        if item.get("type") in {"preset_shape", "freeform"}:
            style = item.setdefault("style", {})
            fill = canonical_style.get("fill", {})
            stroke = canonical_style.get("stroke", {})
            style["fill_alpha"] = _round(fill.get("alpha", 1.0))
            style.setdefault("line", {})["alpha"] = _round(stroke.get("alpha", 1.0))
        elif item.get("type") == "text":
            text_style = item.setdefault("text_style", {})
            source_font = text_style.get("font")
            text_style["source_pdf_font"] = source_font  # 中文：保留原始字体名以便审计
            text_style["font"] = _canonical_font_name(source_font)  # 中文：归一化字体名


def _round(value: Any, digits: int = ROUND_DIGITS) -> float:
    # 中文：统一的四舍五入工具，把任意数值转为固定小数位的 float，消除浮点噪声。
    return round(float(value), digits)


def _point(value: Iterable[float]) -> list[float]:
    # 中文：把一个 (x, y) 坐标规范化为四舍五入后的二元列表。
    x, y = value
    return [_round(x), _round(y)]


def _points_equal(a: Sequence[float] | None, b: Sequence[float] | None) -> bool:
    # 中文：判断两点是否在 EPSILON 容差内重合（用欧氏距离），任一为 None 则视为不等。
    if a is None or b is None:
        return False
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1])) <= EPSILON


def _bbox_distance(a: Sequence[float], b: Sequence[float]) -> float:
    # 中文：两个包围盒之间的最短间隙距离；若在某轴上重叠则该轴间隙为 0，相交时距离为 0。
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def _exact_commands(subpath: Mapping[str, Any]) -> list[dict[str, Any]]:
    # 中文：把一个规范化子路径转成“精确的绘制命令”序列（SVG 风格 M/L/C/Z），
    # 供精确包围盒计算与 exact-freeform 兜底使用。
    # 逻辑：line/cubic 若与当前笔尖不连续则先补一个 M（moveTo）；
    #   rect 展开为 M/L/L/L/Z 四边闭合；polygon 展开为 M + 若干 L（可选 Z）；
    #   close 输出 Z 并把笔尖复位到子路径起点。
    commands: list[dict[str, Any]] = []
    current: list[float] | None = None
    start: list[float] | None = None
    for raw in subpath.get("commands", []):
        operator = str(raw.get("op", "")).lower()
        if operator == "line":
            segment_start = list(raw["from"])
            if current is None or not _points_equal(current, segment_start):
                commands.append({"op": "M", "p": segment_start})  # 中文：不连续则起新笔
                start = segment_start
            commands.append({"op": "L", "p": list(raw["to"])})
            current = list(raw["to"])
        elif operator == "cubic":
            segment_start = list(raw["from"])
            if current is None or not _points_equal(current, segment_start):
                commands.append({"op": "M", "p": segment_start})
                start = segment_start
            commands.append(
                {
                    "op": "C",
                    "c1": list(raw["control1"]),
                    "c2": list(raw["control2"]),
                    "p": list(raw["to"]),
                }
            )
            current = list(raw["to"])
        elif operator == "rect":
            x0, y0, x1, y1 = raw["rect"]
            commands.extend(  # 中文：矩形按四角顺序展开并闭合
                [
                    {"op": "M", "p": [x0, y0]},
                    {"op": "L", "p": [x1, y0]},
                    {"op": "L", "p": [x1, y1]},
                    {"op": "L", "p": [x0, y1]},
                    {"op": "Z"},
                ]
            )
            current = [x0, y0]
            start = current
        elif operator == "polygon":
            points = list(raw.get("points", []))
            if not points:
                continue
            commands.append({"op": "M", "p": list(points[0])})
            commands.extend({"op": "L", "p": list(point)} for point in points[1:])
            if raw.get("closed", True):
                commands.append({"op": "Z"})
            current = list(points[0] if raw.get("closed", True) else points[-1])
            start = list(points[0])
        elif operator == "close":
            commands.append({"op": "Z"})
            current = start  # 中文：闭合后笔尖回到子路径起点
    return commands


def _cubic_point(
    p0: np.ndarray,
    p1: np.ndarray,
    p2: np.ndarray,
    p3: np.ndarray,
    ratio: float,
) -> np.ndarray:
    # 中文：三次贝塞尔曲线在参数 t=ratio 处的点，标准 Bernstein 展开：
    #   B(t) = (1-t)^3 P0 + 3(1-t)^2 t P1 + 3(1-t) t^2 P2 + t^3 P3。
    inverse = 1.0 - ratio
    return (
        inverse**3 * p0
        + 3.0 * inverse**2 * ratio * p1
        + 3.0 * inverse * ratio**2 * p2
        + ratio**3 * p3
    )


def _exact_bbox(commands: Sequence[Mapping[str, Any]]) -> list[float]:
    # 中文：从精确命令序列计算“真实几何包围盒”。关键在于对三次贝塞尔曲线，
    # 不仅取端点，还要解出其在 (0,1) 内的极值参数，把极值点纳入采样，
    # 这样曲线鼓出的部分才不会被漏进包围盒。
    points: list[np.ndarray] = []
    current: np.ndarray | None = None
    start: np.ndarray | None = None
    for raw in commands:
        operator = str(raw.get("op", "")).upper()
        if operator == "M":
            current = np.asarray(raw["p"], dtype=float)
            start = current.copy()
            points.append(current)
        elif operator == "L" and current is not None:
            current = np.asarray(raw["p"], dtype=float)
            points.append(current)
        elif operator == "C" and current is not None:
            p0 = current
            p1 = np.asarray(raw["c1"], dtype=float)
            p2 = np.asarray(raw["c2"], dtype=float)
            p3 = np.asarray(raw["p"], dtype=float)
            points.extend([p0, p3])  # 中文：端点必然是候选极值
            for dimension in range(2):  # 中文：分别对 x、y 两个维度求极值
                # 中文：B'(t)=0 是关于 t 的二次方程 a t^2 + b t + c = 0，系数来自贝塞尔导数
                a = -p0[dimension] + 3 * p1[dimension] - 3 * p2[dimension] + p3[dimension]
                b = 2 * (p0[dimension] - 2 * p1[dimension] + p2[dimension])
                c = -p0[dimension] + p1[dimension]
                coefficients = [a, b, c] if abs(a) > EPSILON else [b, c]  # 中文：a≈0 退化为一次
                if all(abs(value) <= EPSILON for value in coefficients):
                    continue
                for root in np.roots(coefficients):
                    if abs(float(np.imag(root))) > 1e-9:
                        continue  # 中文：只要实根，忽略复数根
                    ratio = float(np.real(root))
                    if 0.0 < ratio < 1.0:  # 中文：极值须落在曲线内部 (0,1)
                        points.append(_cubic_point(p0, p1, p2, p3, ratio))
            current = p3
        elif operator == "Z" and start is not None:
            points.append(start)
            current = start.copy()
    if not points:
        return [0.0, 0.0, 0.0, 0.0]
    array = np.asarray(points, dtype=float)
    return [  # 中文：取所有采样点在 x、y 上的最小/最大值构成包围盒
        _round(np.min(array[:, 0])),
        _round(np.min(array[:, 1])),
        _round(np.max(array[:, 0])),
        _round(np.max(array[:, 1])),
    ]


def _subpath_summary(subpath: dict[str, Any]) -> dict[str, Any]:
    # 中文：给单个子路径生成汇总信息：精确命令、精确包围盒、各操作计数，
    # 以及（若为纯直线路径）去掉首尾重复点后的顶点列表 linear_vertices。
    exact = _exact_commands(subpath)
    bbox = _exact_bbox(exact)
    operations = [str(command.get("op", "")).upper() for command in exact]
    vertices = [command["p"] for command in exact if command.get("op") in {"M", "L"}]
    if len(vertices) > 1 and _points_equal(vertices[0], vertices[-1]):
        vertices.pop()  # 中文：闭合多边形首尾点相同，去重一个
    result = deepcopy(subpath)
    result.update(
        {
            "exact_commands": exact,
            "bbox": bbox,
            "operation_counts": dict(Counter(operations)),
            # 中文：仅当路径全部由 M/L/Z 组成（无曲线）时才认为是“线性顶点”多边形
            "linear_vertex_count": len(vertices) if set(operations) <= {"M", "L", "Z"} else None,
            "linear_vertices": vertices if set(operations) <= {"M", "L", "Z"} else None,
        }
    )
    return result


def _style_kind(node: Mapping[str, Any]) -> str:
    # 中文：判断节点的“绘制种类”：fill_stroke（既填充又描边）/ fill / stroke / none。
    # 描边需同时满足 有描边色、描边不透明度>0、描边宽度>0 才算有效描边。
    style = node.get("style", {})
    has_fill = style.get("fill") is not None and float(style.get("fill_opacity", 0)) > 0
    has_stroke = (
        style.get("stroke") is not None
        and float(style.get("stroke_opacity", 0)) > 0
        and float(style.get("stroke_width", 0)) > 0
    )
    if has_fill and has_stroke:
        return "fill_stroke"
    if has_fill:
        return "fill"
    if has_stroke:
        return "stroke"
    return "none"


def _linear_vertices(subpath: Mapping[str, Any]) -> list[list[float]] | None:
    # 中文：取子路径的线性顶点列表（float 化）；若不是纯线性路径则为 None。
    vertices = subpath.get("linear_vertices")
    return [list(map(float, value)) for value in vertices] if vertices is not None else None


def _polygon_area(points: Sequence[Sequence[float]]) -> float:
    # 中文：用鞋带公式（shoelace）计算多边形面积的绝对值；顶点少于 3 个则为 0。
    if len(points) < 3:
        return 0.0
    return abs(
        sum(
            points[index][0] * points[(index + 1) % len(points)][1]
            - points[(index + 1) % len(points)][0] * points[index][1]
            for index in range(len(points))
        )
        / 2
    )


def _classify_compound_arrow(
    raw_record: Mapping[str, Any],
    visual_node: Mapping[str, Any],
) -> dict[str, Any] | None:
    # 中文：识别“单个绘制内即包含箭杆+箭头”的复合箭头（两个闭合线性子路径：一个4顶点
    # 的杆、一个3顶点的头）。命中则返回连接线箭头的候选表示与证据，否则返回 None。
    subpaths = list(raw_record.get("normalized_subpaths", []))
    # 中文：必须恰好 2 个子路径，且整体是填充/填充描边类型
    if len(subpaths) != 2 or _style_kind(visual_node) not in {"fill", "fill_stroke"}:
        return None
    vertex_sets = [_linear_vertices(item) for item in subpaths]
    if any(vertices is None for vertices in vertex_sets):
        return None  # 中文：含曲线则不是简单箭头
    counts = [len(vertices or []) for vertices in vertex_sets]
    if sorted(counts) != [3, 4]:
        return None  # 中文：顶点数须为 {3,4}（三角箭头 + 四边杆）
    triangle_index = counts.index(3)
    shaft_index = counts.index(4)
    triangle = vertex_sets[triangle_index] or []
    shaft = vertex_sets[shaft_index] or []
    shaft_bbox = subpaths[shaft_index]["bbox"]
    triangle_bbox = subpaths[triangle_index]["bbox"]
    shaft_array = np.asarray(shaft, dtype=float)
    centered = shaft_array - np.mean(shaft_array, axis=0)  # 中文：中心化后做 PCA
    _, _, principal_axes = np.linalg.svd(centered, full_matrices=False)  # 中文：SVD 求主轴
    projected = centered @ principal_axes.T
    spans = np.ptp(projected, axis=0)  # 中文：在主轴上的跨度（长/宽）
    elongated = float(max(spans) / max(min(spans), EPSILON))  # 中文：细长比（越大越像杆）
    distance = _bbox_distance(shaft_bbox, triangle_bbox)  # 中文：杆与头的间隙
    diagonal = math.hypot(
        visual_node["bbox"][2] - visual_node["bbox"][0],
        visual_node["bbox"][3] - visual_node["bbox"][1],
    )
    # 中文：细长比不足或杆头相距过远，判为不是箭头
    if elongated < 2.5 or distance > max(0.75, diagonal * 0.08):
        return None

    shaft_center = np.mean(np.asarray(shaft), axis=0)
    triangle_array = np.asarray(triangle)
    # 中文：离杆中心最远的三角顶点即为箭尖 tip
    tip = triangle_array[
        int(np.argmax(np.linalg.norm(triangle_array - shaft_center, axis=1)))
    ]
    direction = tip - shaft_center  # 中文：从杆中心指向箭尖 = 箭头方向
    angle = math.degrees(math.atan2(float(direction[1]), float(direction[0])))
    return {
        "model": "connector_arrow",
        # 中文：给出多种 PPT 原生表示候选，按“语义可编辑性 vs 像素保真度”权衡，交由后续策略选择
        "ppt_native_candidates": [
            {
                "model": "line_connector_with_end_arrow",
                "semantic_editability": "highest",
                "pixel_fidelity": "requires arrowhead calibration",
            },
            {
                "model": "rotated_block_arrow",
                "semantic_editability": "high",
                "pixel_fidelity": "requires adjustment-handle calibration",
            },
            {
                "model": "exact_freeform",
                "semantic_editability": "medium",
                "pixel_fidelity": "highest",
            },
        ],
        "confidence": 0.99,
        "review_status": "policy_choice_required",  # 中文：需人工/策略选择表示方式
        "evidence": {
            "two_closed_linear_subpaths": True,
            "shaft_vertex_count": 4,
            "head_vertex_count": 3,
            "shaft_elongation": _round(elongated),
            "shaft_head_bbox_distance": _round(distance),
            "direction_angle_deg": _round(angle),
            "tip_page": _point(tip),
            "shaft_area": _round(_polygon_area(shaft)),
            "head_area": _round(_polygon_area(triangle)),
        },
        "exact_fallback": "native_freeform",  # 中文：始终保留精确 freeform 兜底
    }


def _normalized_subpaths_from_graph_geometry(
    geometry: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    # Graph geometry here is already normalized. Split at each explicit close,
    # rect, polygon, or discontinuity.
    # 中文：这里的 graph 几何已是规范化命令。把它重新切分为子路径：
    # 遇到 rect/polygon（自成一体）、显式 close、或前后段不连续处即断开。
    result: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    last_end: list[float] | None = None
    for command in geometry:
        operator = str(command.get("op", "")).lower()
        if operator in {"rect", "polygon"}:
            if active:
                result.append({"commands": active, "closure": "open"})
                active = []
            result.append({"commands": [deepcopy(command)], "closure": "intrinsic"})
            last_end = None
        elif operator in {"line", "cubic"}:
            start = list(command["from"])
            if active and not _points_equal(last_end, start):  # 中文：不连续 -> 断开子路径
                result.append({"commands": active, "closure": "open"})
                active = []
            active.append(deepcopy(command))
            last_end = list(command["to"])
        elif operator == "close":
            active.append({"op": "close"})
            result.append({"commands": active, "closure": "explicit"})
            active = []
            last_end = None
    if active:
        result.append({"commands": active, "closure": "open"})
    return result


def _assign_image_z_from_bboxlog(graph: dict[str, Any], bboxlog: Sequence[Sequence[Any]]) -> None:
    # 中文：用 bboxlog 中的 "fill-image" 绘制记录，为 graph 里的真实图片节点重新分配 z 序。
    image_seqnos = [
        index for index, entry in enumerate(bboxlog) if str(entry[0]) == "fill-image"
    ]
    # Only nodes with materialized assets can be rendered. Letting a virtual
    # xref=0/unextractable node consume a display-list slot shifts the z-order
    # of every later real placement.
    # 中文：只有拥有实体资源（asset）的节点才能被渲染。若让一个虚拟的 xref=0/
    # 无法提取的节点占用一个显示列表槽位，会使之后所有真实图片的 z 序整体错位。
    images = [
        node
        for node in graph.get("nodes", [])
        if node.get("kind") == "image" and node.get("asset") is not None
    ]
    # Referenced image resources are stronger evidence than materialized xref=0
    # buffers. Preserve source occurrence order within each confidence level.
    images.sort(key=lambda node: int((node.get("asset") or {}).get("xref", 0) or 0) <= 0)
    unmatched = set(image_seqnos)
    for node in images:
        best: tuple[float, int] | None = None
        for seqno in unmatched:  # 中文：为每个图片节点找 L1 距离最近的 bboxlog 槽位
            log_bbox = bboxlog[seqno][1]
            distance = sum(abs(float(a) - float(b)) for a, b in zip(node["bbox"], log_bbox))
            if best is None or distance < best[0]:
                best = (distance, seqno)
        # A nearest rectangle is NOT proof of an image occurrence. Soft-mask
        # buffers can be materialized too, but have no fill-image paint slot.
        # Never let them consume an unrelated placement's sequence number.
        if best is not None and max(
            abs(float(a) - float(b))
            for a, b in zip(node["bbox"], bboxlog[best[1]][1])
        ) <= 0.05:
            node["audit"] = {
                "original_graph_z": node["z"],
                "matched_bboxlog_seqno": best[1],
                "bbox_match_l1_error": _round(best[0]),
            }
            node["z"] = best[1]  # 中文：用匹配到的显示列表序号作为真实 z 序
            unmatched.remove(best[1])  # 中文：每个槽位只用一次
        else:
            node["audit"] = {
                "original_graph_z": node["z"],
                "matched_bboxlog_seqno": None,
                "reason": "no_verified_image_paint_slot",
                "nearest_bbox_l1_error": _round(best[0]) if best else None,
            }
