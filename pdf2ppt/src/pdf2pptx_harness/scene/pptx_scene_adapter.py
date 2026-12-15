"""Adapt extracted PDF/SVG geometry to a conservative editable-PPT scene.

The adapter deliberately separates *recognition* from *preservation*:

* a small set of high-confidence primitives is represented as native
  PowerPoint presets/connectors;
* every vector object also retains an exact DrawingML-friendly M/L/C/Z path;
* uncertain geometry remains an exact freeform rather than being forced into
  an approximate preset;
* semantic groups are logical membership only.  They never cause overlapping
  or same-style paths to be merged.

Coordinates are canonical page coordinates with a top-left origin.  A scene
consumer is expected to perform the final page-unit to EMU conversion.

中文模块概述
============
本模块是「基于图形学的 PDF/SVG -> PPTX」管线中的场景适配层（scene adapter）。
它把上游抽取出来的几何图（geometry graph）或分类后的 SVG 路径，转换成一个
中立的、可编辑的 PPT「场景」（scene）数据结构，供下游渲染器（render_scene.py）
生成真正的 PPTX。

核心设计原则是把「识别（recognition）」与「保真（preservation）」严格分离：

* 只有极少数高置信度的图元（矩形、圆/椭圆、圆角矩形、三角形、菱形、直线、
  连接线）才会被识别为 PowerPoint 原生 preset 形状/连接线；
* 每个矢量对象都同时保留一条精确的、DrawingML 友好的 M/L/C/Z 路径
  （moveto/lineto/cubic-bezier/close），保证即使识别失败也能无损还原；
* 对识别不确定的几何，宁可保留为精确 freeform（自由形状），也不强行套用
  近似 preset，避免形变；
* 语义分组（semantic group）只是逻辑归属，绝不会把重叠或同样式路径真的
  合并，因此不会改变 z 序（前后遮挡关系）。

坐标系统一为「页面坐标」（canonical page coordinates），原点在左上角，x 向右、
y 向下。单位在 PDF 场景下为 pt（点），SVG 场景下为 svg 用户单位。最终的
「页面单位 -> EMU」换算由下游场景消费者完成，本模块不做 EMU 转换。
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
from shapely.geometry import Polygon


# 在归一化 SVG 中标识每条路径的稳定属性名（由上游写入，供本模块回查匹配）。
PATH_ID_ATTR = "data-agent-path-id"
# 数值容差：用于避免除零、判断向量长度是否近似为零等。
_EPSILON = 1e-12
# 输出坐标/数值统一保留的小数位数（控制 JSON 体积与浮点噪声）。
_ROUND_DIGITS = 6


@dataclass
class _Candidate:
    """一个 preset 形状拟合候选项。

    记录把某段精确路径拟合为某种原生模型（line/rect/ellipse 等）后的结果：
    ``model`` 为模型名，``params`` 为该模型的几何参数（中心、宽高、旋转角等），
    其余三项是归一化后的误差度量（除以对象尺度，量纲无关），用于门控与择优。

    - normalized_rms：拟合残差的均方根（整体贴合度）
    - normalized_p95：残差的 95 分位（抑制个别外点主导）
    - normalized_max：残差最大值（最坏偏差）
    - topology_score：拓扑合理性得分（如菱形对角线是否垂直、等腰性），1 为最好
    - native_policy：该候选被采纳后的导出策略（native_preset/native_line/...）
    """

    model: str
    params: dict[str, Any]
    normalized_rms: float
    normalized_p95: float
    normalized_max: float
    topology_score: float = 1.0
    native_policy: str = "native_preset"

    @property
    def loss(self) -> float:
        # 综合损失：以 rms 为主、p95 为辅（权重 0.5），越小表示拟合越好。
        return self.normalized_rms + 0.5 * self.normalized_p95


def canonical_scene_to_render_scene(scene: Mapping[str, Any]) -> dict[str, Any]:
    """Return a scene that can be passed directly to ``render_scene.py``.

    The recognition layer keeps richer canonical geometry/style metadata than
    the experiment renderer currently consumes.  This conversion retains that
    metadata as extra object fields while adding the renderer's concrete
    ``type``/``preset``/``commands`` representation.  Transparent objects are
    intentionally omitted; logical groups are not promoted to PowerPoint
    groups.

    中文说明：把「规范场景（canonical scene）」转换为可直接喂给 render_scene.py
    的「渲染场景（render scene）」。识别层保留的几何/样式元数据比渲染器实际消费的
    更丰富，此转换在保留这些元数据的同时，补上渲染器需要的具体
    type/preset/commands 表示。透明对象会被有意丢弃；逻辑分组不会被提升为
    PowerPoint 的 group。
    """

    # 忽略统计信息，只返回渲染场景本体。
    rendered, _ = _canonical_scene_to_render_scene_with_stats(scene)
    return rendered


def geometry_graph_to_scene(
    graph: Mapping[str, Any],
    graph_dir: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert a geometry-graph payload into the PPT scene interchange format.

    PDF path nodes already contain line/cubic commands in page coordinates.
    Text and image nodes are carried over without geometry re-estimation.

    中文说明：把「几何图（geometry graph）」载荷转换为 PPT 场景交换格式。
    PDF 路径节点已经带有以页面坐标（pt）表示的直线/三次贝塞尔命令，直接采用；
    文本与图片节点原样搬运，不再重新估计几何。返回 (渲染场景, 报告) 二元组。
    """

    # 取页面信息，优先用 bbox_pt，否则用 width/height 组装出左上原点的页框。
    page = dict(graph.get("page", {}))
    page_bbox = _bbox4(page.get("bbox_pt")) or [
        0.0,
        0.0,
        _float(page.get("width_pt"), 0.0),
        _float(page.get("height_pt"), 0.0),
    ]
    # 构造画布（canvas）：记录 view_box、单位（pt）、来源 PDF 与页码。
    canvas = _canvas(
        page_bbox,
        unit="pt",
        source=str(graph.get("source_pdf", "")),
        page_number=int(graph.get("page_number", 1) or 1),
    )
    # 页面对角线长度：作为几何拟合中「尺度归一化」的参考基准。
    page_diagonal = _bbox_diagonal(page_bbox)
    objects: list[dict[str, Any]] = []
    warnings: list[str] = []
    source_nodes = list(graph.get("nodes", []))

    # 逐个节点按类别（path/text/image/unknown）转换为场景对象。
    for index, raw_node in enumerate(source_nodes):
        node = dict(raw_node)
        node_id = str(node.get("id") or f"N{index + 1:06d}")
        kind = str(node.get("kind", "unknown"))
        if kind == "path":
            # 路径节点：先把图节点几何转为标准 M/L/C/Z 精确路径，再做识别分类。
            exact_path = _exact_path_from_graph_node(node)
            style = _style_from_geometry_graph(node.get("style", {}))
            obj = _vector_scene_object(
                object_id=node_id,
                source_atom_id=node_id,
                z=node.get("z", index + 1),
                exact_path=exact_path,
                style=style,
                page_diagonal=page_diagonal,
                semantic_annotations=[],
            )
            if node.get("provenance"):
                obj.setdefault("provenance", {}).update(_json_safe(node["provenance"]))
        elif kind == "text":
            obj = _graph_text_object(node_id, node, index)
        elif kind == "image":
            obj = _graph_image_object(node_id, node, graph_dir)
        else:
            # 未知类别：仅保留 bbox 与原始数据，标记为不可识别、原样保真。
            bbox = _bbox4(node.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
            obj = {
                "id": node_id,
                "kind": "unknown",
                "source_atom_ids": [node_id],
                "z": _json_number(node.get("z", index + 1)),
                "bbox_page": bbox,
                "geometry_bbox_page": bbox,
                "paint_bbox_page": bbox,
                "style": _json_safe(node.get("style", {})),
                "geometry": {"model": "unknown", "source": _json_safe(node)},
                "fit_metrics": {
                    "geometry_confidence": 0.0,
                    "fallback_reason": "unsupported_geometry_graph_node_kind",
                },
                "export_policy": "preserve_unknown",
            }
            warnings.append(f"{node_id}: unsupported geometry-graph kind {kind!r}")
        objects.append(obj)

    # 按 (z, id) 排序，保证前后遮挡顺序稳定、可复现。
    objects.sort(key=_scene_sort_key)
    scene = {
        "schema_version": 1,
        # 坐标系声明：pt 单位、左上原点、x 向右、y 向下。
        "coordinate_system": {
            "unit": "pt",
            "origin": "top-left",
            "x_axis": "right",
            "y_axis": "down",
        },
        "canvas": canvas,
        "objects": objects,
        "groups": [],
        "relations": _json_safe(graph.get("edges", [])),
        "provenance": {
            "adapter": "geometry_graph_to_scene",
            "source": str(graph.get("source_pdf", "")),
            "graph_dir": Path(graph_dir).name if graph_dir is not None else None,
        },
    }
    # 生成统计报告，随后转成渲染场景并把渲染阶段统计并回报告。
    report = _build_report(
        adapter="geometry_graph_to_scene",
        scene=scene,
        warnings=warnings,
        source_count=len(source_nodes),
    )
    rendered_scene, conversion_stats = _canonical_scene_to_render_scene_with_stats(scene)
    _update_report_after_render_conversion(report, rendered_scene, conversion_stats)
    return rendered_scene, report


def svg_paths_to_scene(
    paths_payload: Mapping[str, Any],
    normalized_svg_path: str | Path,
    semantic_groups: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    text_payload: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert classified SVG paths and optional native text into a PPT scene.

    ``normalized_svg_path`` must contain stable ``data-agent-path-id``
    attributes.  ``svgpathtools`` applies inherited transforms before the
    adapter serializes each path as exact M/L/C/Z commands.

    中文说明：把已分类的 SVG 路径以及可选的原生文本转换为 PPT 场景。
    ``normalized_svg_path`` 必须带有稳定的 ``data-agent-path-id`` 属性；
    svgpathtools 会先把继承的 transform（变换矩阵）应用到路径上，本适配器再把
    每条路径序列化为精确的 M/L/C/Z 命令。返回 (渲染场景, 报告)。
    """

    svg_path = Path(normalized_svg_path)
    # 载荷里的路径记录（含 id、bbox、style 等），按 id 建索引便于回查。
    records = [dict(item) for item in paths_payload.get("paths", [])]
    record_by_id = {str(item.get("id")): item for item in records if item.get("id")}
    groups_payload = _groups_list(semantic_groups)
    # 把语义分组展开为「路径 id -> 该路径所属分组注解列表」的映射。
    annotations = _semantic_annotations(groups_payload)
    warnings: list[str] = []
    exactness_notes: list[str] = []

    # 确定 view_box（画布范围）：依次尝试载荷、SVG 文件本身、各路径 bbox 的并集。
    view_box = _svg_payload_view_box(paths_payload.get("view_box"))
    if view_box is None:
        view_box = _read_svg_view_box(svg_path)
    if view_box is None:
        bbox_candidates = [_bbox4(item.get("bbox")) for item in records]
        bbox_candidates = [item for item in bbox_candidates if item is not None]
        view_box = _bbox_union(bbox_candidates) if bbox_candidates else [0.0, 0.0, 1.0, 1.0]
    canvas = _canvas(
        view_box,
        unit="svg_user_unit",
        source=str(paths_payload.get("source_svg") or svg_path),
        page_number=1,
    )
    page_diagonal = _bbox_diagonal(view_box)

    # 用 svgpathtools 加载已应用变换的路径（含元素样式）。
    transformed_paths = _load_transformed_svg_paths(svg_path)
    objects: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for document_index, (path_id, transformed_path, element_style) in enumerate(transformed_paths):
        if path_id in seen_ids:
            # 同一 path-id 重复出现：忽略后来者，保证 id 唯一。
            warnings.append(f"{path_id}: duplicate {PATH_ID_ATTR}; later instance ignored")
            continue
        seen_ids.add(path_id)
        record = record_by_id.get(path_id, {})
        # 把 svgpathtools 路径对象序列化为精确 M/L/C/Z 命令（弧线等会转 cubic/折线）。
        exact_path, notes = _exact_path_from_svgpathtools(transformed_path)
        exactness_notes.extend(f"{path_id}: {note}" for note in notes)
        # 元素内联样式为底，载荷记录里的 style 覆盖其上。
        raw_style = dict(element_style)
        raw_style.update(record.get("style", {}))
        style = _style_from_svg(raw_style)
        obj = _vector_scene_object(
            object_id=path_id,
            source_atom_id=path_id,
            z=record.get("z", document_index + 1),
            exact_path=exact_path,
            style=style,
            page_diagonal=page_diagonal,
            semantic_annotations=annotations.get(path_id, []),
        )
        if record.get("bbox") is not None:
            obj["source_paint_bbox_page"] = _bbox4(record.get("bbox"))
        obj["provenance"] = {
            "source": "normalized_svg",
            "source_element_id": record.get("source_element_id"),
            "record_segment_types": _json_safe(record.get("segment_types", {})),
        }
        objects.append(obj)

    # 载荷中有记录、但在 SVG 里找不到对应几何的路径：保留 bbox 占位并告警。
    missing_geometry = sorted(set(record_by_id) - seen_ids)
    for path_id in missing_geometry:
        record = record_by_id[path_id]
        bbox = _bbox4(record.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
        objects.append(
            {
                "id": path_id,
                "kind": "shape",
                "source_atom_ids": [path_id],
                "z": _json_number(record.get("z")),
                "bbox_page": bbox,
                "geometry_bbox_page": bbox,
                "paint_bbox_page": bbox,
                "style": _style_from_svg(record.get("style", {})),
                "semantic": annotations.get(path_id, []),
                "geometry": {"model": "missing_exact_path", "exact_path": {"commands": []}},
                "fit_metrics": {
                    "geometry_confidence": 0.0,
                    "fallback_reason": f"{PATH_ID_ATTR} not found in normalized SVG",
                },
                "export_policy": "preserve_unknown",
            }
        )
        warnings.append(f"{path_id}: no transformed SVG path found")

    # 文本对象叠在矢量之上：取现有对象的最大 z 作为文本 z 的起点。
    finite_z = [
        value
        for item in objects
        if math.isfinite(value := _numeric_z(item.get("z")))
    ]
    max_z = max(finite_z, default=0.0)
    text_objects, text_warnings = _text_objects_from_payload(text_payload, max_z)
    warnings.extend(text_warnings)
    objects.extend(text_objects)
    objects.sort(key=_scene_sort_key)

    # 仅保留仍在场景中的对象所构成的逻辑分组。
    scene_groups = _scene_groups(groups_payload, {item["id"] for item in objects})
    scene = {
        "schema_version": 1,
        "coordinate_system": {
            "unit": "svg_user_unit",
            "origin": "top-left",
            "x_axis": "right",
            "y_axis": "down",
        },
        "canvas": canvas,
        "objects": objects,
        "groups": scene_groups,
        "relations": _semantic_relations(semantic_groups),
        "provenance": {
            "adapter": "svg_paths_to_scene",
            "source_svg": str(paths_payload.get("source_svg") or svg_path),
            "normalized_svg": str(svg_path),
            "source_sha256": paths_payload.get("source_sha256"),
        },
    }
    report = _build_report(
        adapter="svg_paths_to_scene",
        scene=scene,
        warnings=warnings,
        source_count=len(records),
    )
    report["missing_path_ids"] = missing_geometry
    report["exactness_notes"] = exactness_notes
    report["logical_group_count"] = len(scene_groups)
    report["native_text_object_count"] = len(text_objects)
    rendered_scene, conversion_stats = _canonical_scene_to_render_scene_with_stats(scene)
    _update_report_after_render_conversion(report, rendered_scene, conversion_stats)
    return rendered_scene, report


def _vector_scene_object(
    *,
    object_id: str,
    source_atom_id: str,
    z: Any,
    exact_path: Mapping[str, Any],
    style: Mapping[str, Any],
    page_diagonal: float,
    semantic_annotations: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """把一条精确路径 + 样式 + 语义注解，封装为一个规范矢量场景对象。

    流程：计算几何包围盒与绘制（含描边扩张）包围盒 -> 判定是否透明（不可见）
    -> 根据语义角色决定是否强制 freeform 或视作连接线 -> 调用形状分类器识别
    preset/line/connector/freeform -> 组装含精确路径与拟合度量的对象字典。
    参数 page_diagonal 用于拟合时的尺度归一化；返回场景对象 dict。
    """

    commands = list(exact_path.get("commands", []))
    # 几何包围盒：只由路径本身（含贝塞尔极值点）决定，不含描边宽度。
    geometry_bbox = _exact_path_bbox(commands)
    stroke_width = _float(style.get("stroke", {}).get("width"), 0.0)
    # 描边是否可见：颜色不为 none 且有非零线宽。
    stroke_visible = _paint_visible(style.get("stroke", {})) and stroke_width > 0
    # 绘制包围盒：可见描边时向外扩张半个线宽（描边跨在路径中心线两侧）。
    paint_bbox = _expand_bbox(geometry_bbox, stroke_width / 2 if stroke_visible else 0.0)
    gradient = style.get("gradient")
    # 线性渐变是否可见（有 type 且有色标 stops）。
    gradient_visible = (
        isinstance(gradient, Mapping)
        and gradient.get("type") == "linear_gradient"
        and bool(gradient.get("stops"))
    )
    # 透明对象：既无渐变、又无可见填充、又无可见描边 -> 完全不可见。
    transparent = not (
        gradient_visible or _paint_visible(style.get("fill", {})) or stroke_visible
    )
    semantic_roles = {
        str(item.get("semantic_role", "")) for item in semantic_annotations
    }
    # 文本轮廓（text_outline）必须保精确几何，强制走 freeform，不套 preset。
    force_freeform = "text_outline" in semantic_roles
    # 语义上被标为连接线：允许把开放路径识别为 connector。
    semantic_connector = "connector" in semantic_roles
    classification = _classify_exact_path(
        commands,
        style,
        page_diagonal=page_diagonal,
        force_freeform=force_freeform,
        semantic_connector=semantic_connector,
        transparent=transparent,
    )
    model = classification["model"]
    kind = "connector" if classification.get("connector") else "shape"
    if transparent:
        kind = "transparent"
    # geometry：识别出的模型参数 + 无损精确路径（含子路径数、闭合标记、填充规则）。
    geometry = {
        "model": model,
        **classification.get("params", {}),
        "exact_path": {
            "commands": _json_safe(commands),
            "subpath_count": _subpath_count(commands),
            "closed_subpaths": _closed_subpath_flags(commands),
            "fill_rule": style.get("fill_rule", "nonzero"),
        },
    }
    return {
        "id": object_id,
        "kind": kind,
        "source_atom_ids": [source_atom_id],
        "z": _json_number(z),
        "bbox_page": paint_bbox,  # 对象整体包围盒采用绘制包围盒（含描边）。
        "geometry_bbox_page": geometry_bbox,
        "paint_bbox_page": paint_bbox,
        "style": _json_safe(style),
        "semantic": _json_safe(semantic_annotations),
        "geometry": geometry,
        "fit_metrics": _json_safe(classification["fit_metrics"]),
        "export_policy": classification["export_policy"],
    }


def _classify_exact_path(
    commands: Sequence[Mapping[str, Any]],
    style: Mapping[str, Any],
    *,
    page_diagonal: float,
    force_freeform: bool,
    semantic_connector: bool,
    transparent: bool,
) -> dict[str, Any]:
    """形状识别核心：把精确路径分类为 preset/line/connector/polygon/freeform。

    策略：先按路径拓扑（单/多子路径、开/闭、是否纯直线）筛选可能的 preset 模型，
    分别拟合并计算归一化误差；通过「门控（gate）」的候选进入择优；选中则按其
    模型输出参数与置信度，否则退化为多边形或精确 freeform（保真优先）。
    透明对象直接短路返回 skip_transparent。
    """

    if transparent:
        # 透明对象无需识别，标记为跳过导出。
        return {
            "model": "transparent",
            "params": {},
            "fit_metrics": {
                "geometry_confidence": 1.0,
                "candidate_metrics": {},
                "fallback_reason": None,
            },
            "export_policy": "skip_transparent",
            "connector": False,
        }

    # PDF f/f*/F (and SVG fill) close the painted region implicitly. Use a
    # closed analysis copy for a single fill-only contour, so a missing Z does
    # not prevent native diamond/rectangle/etc. recognition. Do NOT normalize
    # source geometry: B/B*/S may intentionally leave the stroked edge open.
    # Compound contours still take the existing exact-freeform route, and the
    # simplicity/area guard below continues to protect holes and bridged rings.
    gradient = style.get("gradient")
    has_fill = _paint_visible(style.get("fill", {})) or (
        isinstance(gradient, Mapping)
        and gradient.get("type") == "linear_gradient"
        and bool(gradient.get("stops"))
    )
    implicit_fill_closure = bool(
        has_fill and not _paint_visible(style.get("stroke", {}))
        and commands and _subpath_count(commands) == 1
        and str(commands[-1].get("op", "")).upper() != "Z"
    )
    if implicit_fill_closure:
        commands = [*commands, {"op": "Z"}]

    # 对路径按弧长自适应采样成折线点集（每个子路径一组点），用于拟合比对。
    subpaths = _sample_exact_path(commands)
    bbox = _exact_path_bbox(commands)
    diagonal = _bbox_diagonal(bbox)
    stroke_width = _float(style.get("stroke", {}).get("width"), 0.0)
    # 归一化尺度：取对象对角线、若干倍线宽、页面尺度下限中的较大者，避免除以极小值。
    scale = max(diagonal, 8.0 * stroke_width, 1e-6 * max(page_diagonal, 1.0), _EPSILON)
    candidate_metrics: dict[str, Any] = {}
    if implicit_fill_closure:
        candidate_metrics["fill_closure"] = {
            "method": "implicit_fill_only_analysis_closure",
            "source_geometry_unchanged": True,
        }
    candidates: list[_Candidate] = []
    closed_flags = _closed_subpath_flags(commands)
    one_subpath = len(subpaths) == 1
    points = subpaths[0] if one_subpath and subpaths else np.empty((0, 2), dtype=float)
    # 语法闭合：路径里出现了 Z 命令。
    syntactically_closed = bool(closed_flags and closed_flags[0])
    # 几何闭合：首尾点距离近似为零（即使没有显式 Z）。
    geometrically_closed = (
        len(points) >= 2
        and float(np.linalg.norm(points[-1] - points[0])) <= 1e-7 * scale
    )
    single_closed = one_subpath and (syntactically_closed or geometrically_closed)
    single_open = one_subpath and not single_closed
    # 是否为纯直线路径（只含 M/L/Z，无贝塞尔曲线）。
    line_only = all(str(item.get("op", "")).upper() in {"M", "L", "Z"} for item in commands)
    # 折线顶点（去重、去闭合重复点），用于三角形/菱形/多边形判定。
    linear_vertices = _linear_vertices(commands) if one_subpath else []
    # Boundary distance alone accepts a thin filled outline as a solid preset:
    # its inner and outer rings both lie very close to the preset boundary.
    # Require a simple contour with substantial interior before replacing it.
    # Bridged holes, doubled/retraced outlines and self-intersections must keep
    # their exact path, even if expressed by only ONE PDF moveto.
    preset_topology_ok = True
    if single_closed and len(points) >= 4:
        region = Polygon(points)
        preset_topology_ok = (
            region.is_valid and region.exterior.is_simple
            and region.area >= .75 * max(region.convex_hull.area, _EPSILON)
        )
        candidate_metrics["preset_topology"] = {
            "simple_contour": bool(region.is_valid and region.exterior.is_simple),
            "area_to_hull_ratio": _round(region.area / max(region.convex_hull.area, _EPSILON)),
            "accepted": bool(preset_topology_ok),
        }

    if single_open and len(points) >= 2:
        # 单条开放路径：尝试拟合为直线。
        line_candidate = _fit_line(points, scale)
        candidate_metrics["line"] = _candidate_metrics(line_candidate)
        if _native_line_gate(line_candidate):
            candidates.append(line_candidate)

        if semantic_connector:
            # 语义连接线：额外尝试拟合「直线/折线（elbow）连接线」。
            elbow = _fit_elbow_connector(points, commands, scale)
            if elbow is not None:
                candidate_metrics["connector"] = _candidate_metrics(elbow)
                candidates.append(elbow)

    if single_closed and len(points) >= 4 and not force_freeform and preset_topology_ok:
        # 单条闭合路径：依次尝试三角形、矩形、菱形、圆角矩形、椭圆等 preset。
        if line_only and len(linear_vertices) == 3:
            triangle = _fit_triangle(linear_vertices, scale)
            candidate_metrics["triangle"] = _candidate_metrics(triangle)
            candidates.append(triangle)

        rect = _fit_rectangle(points, scale)
        candidate_metrics["rect"] = _candidate_metrics(rect)
        if _native_shape_gate(rect):
            candidates.append(rect)

        # 4 顶点且矩形拟合不达标时，尝试菱形（旋转 45 度的四边形）。
        if line_only and len(linear_vertices) == 4 and not _native_shape_gate(rect):
            diamond = _fit_diamond(linear_vertices, scale)
            candidate_metrics["diamond"] = _candidate_metrics(diamond)
            if _native_shape_gate(diamond):
                candidates.append(diamond)

        if not line_only:
            # 含曲线的闭合路径：尝试圆角矩形与椭圆。
            rounded = _fit_round_rectangle(points, scale)
            ellipse = _fit_ellipse(points, scale)
            candidate_metrics["roundRect"] = _candidate_metrics(rounded)
            candidate_metrics["ellipse"] = _candidate_metrics(ellipse)
            # 圆角矩形还需圆角比例足够大（>=1.5%）才有意义，否则应判为普通矩形。
            if _native_shape_gate(rounded) and rounded.params.get("radius_ratio", 0.0) >= 0.015:
                candidates.append(rounded)
            if _native_shape_gate(ellipse):
                candidates.append(ellipse)

    # 从所有通过门控的候选中择优（损失最小、同损失时按模型优先级）。
    selected = _select_candidate(candidates)
    if selected is not None:
        confidence = _candidate_confidence(selected, candidates)
        params = dict(selected.params)
        if semantic_connector and selected.model == "line":
            # 语义连接线但被拟合为直线：改写为 straight 连接线导出。
            params["route"] = "straight"
            return {
                "model": "connector",
                "params": params,
                "fit_metrics": {
                    "geometry_confidence": confidence,
                    "selected_model": selected.model,
                    "normalized_rms": selected.normalized_rms,
                    "normalized_p95": selected.normalized_p95,
                    "normalized_max": selected.normalized_max,
                    "candidate_metrics": candidate_metrics,
                    "fallback_reason": None,
                },
                "export_policy": "native_connector",
                "connector": True,
            }
        connector = selected.model == "connector"
        return {
            "model": selected.model,
            "params": params,
            "fit_metrics": {
                "geometry_confidence": confidence,
                "selected_model": selected.model,
                "normalized_rms": selected.normalized_rms,
                "normalized_p95": selected.normalized_p95,
                "normalized_max": selected.normalized_max,
                "candidate_metrics": candidate_metrics,
                "fallback_reason": None,
            },
            "export_policy": selected.native_policy,
            "connector": connector,
        }

    # 未匹配任何 preset，但是闭合纯直线且顶点数适中：作为原生可编辑多边形导出。
    if (
        single_closed
        and line_only
        and not force_freeform
        and 4 <= len(linear_vertices) <= 128
    ):
        return {
            "model": "polygon",
            "params": {"vertices_page": _json_safe(linear_vertices)},
            "fit_metrics": {
                "geometry_confidence": 1.0,
                "primitive_type_confidence": 1.0,
                "candidate_metrics": candidate_metrics,
                "fallback_reason": None,
            },
            # DrawingML has no arbitrary-polygon preset.  It is nevertheless
            # a fully native, editable custom geometry.
            # DrawingML 没有任意多边形 preset，但它仍是完全原生、可编辑的自定义几何。
            "export_policy": "native_freeform",
            "connector": False,
        }

    # 兜底：一律保留为精确 freeform（自由形状），并记录退化原因。
    fallback_reason = "semantic_role_requires_exact_geometry" if force_freeform else (
        "compound_or_hollow_contour_requires_exact_geometry" if not preset_topology_ok else
        "multiple_or_compound_subpaths" if not one_subpath else "no_native_model_within_tolerance"
    )
    return {
        "model": "freeform",
        "params": {},
        "fit_metrics": {
            "geometry_confidence": 1.0,
            "primitive_type_confidence": 0.0,
            "candidate_metrics": candidate_metrics,
            "fallback_reason": fallback_reason,
        },
        "export_policy": "native_freeform",
        "connector": semantic_connector and single_open,
    }


def _fit_line(points: np.ndarray, scale: float) -> _Candidate:
    """把点集拟合为一条直线（用 SVD 主方向做总体最小二乘）。

    以点集主方向作为直线方向，端点取投影极值处，残差为各点到直线的垂距
    （已按 scale 归一化）。返回含 start/end/旋转角的 line 候选。
    """
    center = np.mean(points, axis=0)
    centered = points - center
    # SVD：右奇异向量的第一行即点云的主方向（方差最大方向）。
    _, _, vh = np.linalg.svd(centered, full_matrices=False)
    direction = vh[0] if len(vh) else np.array([1.0, 0.0])
    direction = direction / max(float(np.linalg.norm(direction)), _EPSILON)
    # 各点在主方向上的投影，取极值得到直线两端点。
    projections = centered @ direction
    start = center + direction * float(np.min(projections))
    end = center + direction * float(np.max(projections))
    # 垂直分量的长度即到直线的垂距（拟合残差），归一化后作为误差度量。
    perpendicular = centered - np.outer(projections, direction)
    distances = np.linalg.norm(perpendicular, axis=1) / scale
    return _Candidate(
        model="line",
        params={
            "start_page": _point(start),
            "end_page": _point(end),
            # 旋转角：方向向量的极角（度），x 向右为 0。
            "rotation_deg": _round(math.degrees(math.atan2(direction[1], direction[0]))),
        },
        normalized_rms=_rms(distances),
        normalized_p95=_percentile(distances, 95),
        normalized_max=float(np.max(distances)) if len(distances) else 0.0,
        native_policy="native_line",
    )


def _fit_elbow_connector(
    points: np.ndarray,
    commands: Sequence[Mapping[str, Any]],
    scale: float,
) -> _Candidate | None:
    """把点集拟合为「直线/直角折线（elbow）连接线」。

    仅处理无贝塞尔的路径；用 RDP 简化为 2~4 个拐点；若为多段则要求各拐点近似
    直角（转折方向近乎正交）。返回 straight/elbow 连接线候选，不满足时返回 None。
    """
    if any(str(item.get("op", "")).upper() == "C" for item in commands):
        return None
    # RDP 折线简化：容差按尺度设定，把点集压缩到少量关键拐点。
    simplified = _rdp(points, tolerance=0.0025 * scale)
    if len(simplified) < 2 or len(simplified) > 4:
        return None
    if len(simplified) > 2:
        for index in range(1, len(simplified) - 1):
            # 检查每个中间拐点前后两段是否近似垂直（elbow 连接线只走直角）。
            left = simplified[index] - simplified[index - 1]
            right = simplified[index + 1] - simplified[index]
            denominator = max(float(np.linalg.norm(left) * np.linalg.norm(right)), _EPSILON)
            cosine = abs(float(np.dot(left, right)) / denominator)
            # 夹角余弦超过 sin(5deg) 阈值即偏离直角太多，判定不是 elbow。
            if cosine > math.sin(math.radians(5.0)):
                return None
    # 残差：原始点到简化折线的距离（归一化）。
    distances = _point_to_polyline_distance(points, simplified) / scale
    route = "straight" if len(simplified) == 2 else "elbow"
    return _Candidate(
        model="connector",
        params={
            "route": route,
            "points_page": [_point(item) for item in simplified],
            "start_page": _point(simplified[0]),
            "end_page": _point(simplified[-1]),
        },
        normalized_rms=_rms(distances),
        normalized_p95=_percentile(distances, 95),
        normalized_max=float(np.max(distances)) if len(distances) else 0.0,
        native_policy="native_connector",
    )


def _fit_rectangle(points: np.ndarray, scale: float) -> _Candidate:
    """把闭合点集拟合为（可旋转的）矩形。

    先求最小面积包围框（minimum-area bounding rectangle）得到中心/宽高/朝向角，
    再采样该矩形边界与原始点做双向距离比对得到误差。axis_aligned 表示是否近似
    与坐标轴对齐（旋转角接近 90 度整数倍）。
    """
    center, width, height, angle = _minimum_area_frame(points)
    # 采样矩形四边（每边 24 点）生成模型折线，用于与原始点比对。
    model = _rectangle_points(center, width, height, angle, samples_per_side=24)
    metrics = _symmetric_metrics(points, model, scale)
    rotation = _normalize_rotation(math.degrees(angle))
    # 与直角的偏差 <=1 度即视为轴对齐矩形。
    axis_aligned = _angle_distance_to_right_angle(rotation) <= 1.0
    return _Candidate(
        model="rect",
        params={
            "preset": "rect",
            "center_page": _point(center),
            "width": _round(width),
            "height": _round(height),
            "rotation_deg": _round(rotation),
            "axis_aligned": axis_aligned,
        },
        normalized_rms=metrics[0],
        normalized_p95=metrics[1],
        normalized_max=metrics[2],
    )


def _fit_round_rectangle(points: np.ndarray, scale: float) -> _Candidate:
    """把闭合点集拟合为圆角矩形（roundRect）。

    在最小面积框基础上，遍历一系列圆角比例（对应 PowerPoint 单调节点的
    roundRect），选误差最小者。radius_ratio 为圆角半径 / 短边的比值。
    """
    center, width, height, angle = _minimum_area_frame(points)
    minimum_side = min(width, height)
    best: tuple[float, float, float, float] | None = None
    best_ratio = 0.0
    # Fit the actual one-adjustment PowerPoint roundRect family.
    # 遍历圆角比例（2.5%~50%，40 档），拟合 PowerPoint 单调节点圆角矩形族。
    for ratio in np.linspace(0.025, 0.5, 40):
        radius = float(ratio) * minimum_side
        model = _round_rectangle_points(center, width, height, angle, radius)
        metrics = _symmetric_metrics(points, model, scale)
        # 损失 = rms + 0.5*p95，选损失最小的圆角比例。
        loss = metrics[0] + 0.5 * metrics[1]
        if best is None or loss < best[0]:
            best = (loss, *metrics)
            best_ratio = float(ratio)
    if best is None:
        best = (1.0, 1.0, 1.0, 1.0)
    return _Candidate(
        model="roundRect",
        params={
            "preset": "roundRect",
            "center_page": _point(center),
            "width": _round(width),
            "height": _round(height),
            "rotation_deg": _round(_normalize_rotation(math.degrees(angle))),
            "radius": _round(best_ratio * minimum_side),
            "radius_ratio": _round(best_ratio),
        },
        normalized_rms=best[1],
        normalized_p95=best[2],
        normalized_max=best[3],
    )


def _fit_ellipse(points: np.ndarray, scale: float) -> _Candidate:
    """把闭合点集拟合为（可旋转的）椭圆。

    用协方差矩阵的特征向量估计主轴方向，投影到主轴坐标系取半轴长与中心，
    再采样椭圆边界与原始点比对。circle 标记表示两半轴近似相等（即圆）。
    """
    center0 = np.mean(points, axis=0)
    centered = points - center0
    # 协方差矩阵的特征分解给出点云主轴方向（特征向量）与延展程度（特征值）。
    covariance = np.cov(centered.T)
    values, vectors = np.linalg.eigh(covariance)
    order = np.argsort(values)[::-1]  # 按特征值从大到小排序，主轴在前。
    axes = vectors[:, order]
    projected = centered @ axes
    # 在主轴坐标系里取包围范围，得到中心与半轴长。
    minimum = np.min(projected, axis=0)
    maximum = np.max(projected, axis=0)
    local_center = (minimum + maximum) / 2.0
    center = center0 + axes @ local_center
    semi = np.maximum((maximum - minimum) / 2.0, _EPSILON)
    angle = math.atan2(float(axes[1, 0]), float(axes[0, 0]))
    model = _ellipse_points(center, float(semi[0]), float(semi[1]), angle)
    metrics = _symmetric_metrics(points, model, scale)
    return _Candidate(
        model="ellipse",
        params={
            "preset": "ellipse",
            "center_page": _point(center),
            "width": _round(2.0 * semi[0]),
            "height": _round(2.0 * semi[1]),
            "rotation_deg": _round(_normalize_rotation(math.degrees(angle))),
            # 两半轴相对差 <=2% 视为圆。
            "circle": abs(float(semi[0] - semi[1])) / max(float(np.max(semi)), _EPSILON) <= 0.02,
        },
        normalized_rms=metrics[0],
        normalized_p95=metrics[1],
        normalized_max=metrics[2],
    )


def _fit_triangle(vertices: Sequence[Sequence[float]], scale: float) -> _Candidate:
    """把 3 个顶点拟合为三角形，并判断是否为可用 preset 的等腰三角形。

    枚举每个顶点作为「顶点（apex）」，看它到另两点的两腰是否等长；再检查顶点到
    底边中点的连线是否与底边垂直。两项误差都很小时视为等腰三角形 preset，
    否则退回 freeform。返回含中心/宽高/旋转角的 triangle 候选。
    """
    points = np.asarray(vertices, dtype=float)
    best_apex = 0
    best_error = float("inf")
    for apex in range(3):
        # 以 apex 为顶点，比较其到另两顶点的两条腰长是否相等（等腰性误差）。
        others = [index for index in range(3) if index != apex]
        left = float(np.linalg.norm(points[apex] - points[others[0]]))
        right = float(np.linalg.norm(points[apex] - points[others[1]]))
        error = abs(left - right) / max(left, right, _EPSILON)
        if error < best_error:
            best_error = error
            best_apex = apex
    base_indices = [index for index in range(3) if index != best_apex]
    apex = points[best_apex]
    base0, base1 = points[base_indices]
    base_center = (base0 + base1) / 2.0
    axis = apex - base_center  # 顶点到底边中点的对称轴。
    height = float(np.linalg.norm(axis))
    width = float(np.linalg.norm(base1 - base0))
    # 对称轴与底边的正交性误差（点积应近似为零）。
    midpoint_error = abs(
        float(np.dot(apex - base_center, base1 - base0))
    ) / max(width * max(height, _EPSILON), _EPSILON)
    # 两项误差都 <=3% 才认可为等腰三角形 preset。
    preset_ok = best_error <= 0.03 and midpoint_error <= 0.03
    return _Candidate(
        model="triangle",
        params={
            "preset": "triangle" if preset_ok else None,
            "vertices_page": [_point(item) for item in points],
            "center_page": _point((apex + base_center) / 2.0),
            "width": _round(width),
            "height": _round(height),
            # 旋转角：对称轴方向 +90 度（preset 三角形默认尖朝上）。
            "rotation_deg": _round(
                _normalize_rotation(math.degrees(math.atan2(axis[1], axis[0])) + 90.0)
            ),
            "isosceles": preset_ok,
        },
        normalized_rms=0.0,
        normalized_p95=0.0,
        normalized_max=0.0,
        topology_score=max(0.0, 1.0 - best_error - midpoint_error),
        native_policy="native_preset" if preset_ok else "native_freeform",
    )


def _fit_diamond(vertices: Sequence[Sequence[float]], scale: float) -> _Candidate:
    """把 4 个顶点拟合为菱形（DIAMOND）。

    菱形判据：两条对角线中点重合、两对角线互相垂直、四边等长。分别计算这三项
    误差合成拓扑得分。宽/高取两条对角线长（长者为宽），旋转角取长对角线方向。
    """
    points = np.asarray(vertices, dtype=float)
    # 两条对角线（0-2、1-3）。
    diagonal0 = points[2] - points[0]
    diagonal1 = points[3] - points[1]
    length0 = float(np.linalg.norm(diagonal0))
    length1 = float(np.linalg.norm(diagonal1))
    center0 = (points[0] + points[2]) / 2.0
    center1 = (points[1] + points[3]) / 2.0
    # 中点重合误差：两对角线中点距离（归一化）。
    center_error = float(np.linalg.norm(center0 - center1)) / scale
    # 垂直性误差：两对角线方向点积（归一化），越接近 0 越正交。
    perpendicular_error = abs(float(np.dot(diagonal0, diagonal1))) / max(
        length0 * length1, _EPSILON
    )
    # 四边等长性：边长变异系数（标准差 / 均值）。
    sides = np.array(
        [np.linalg.norm(points[(index + 1) % 4] - points[index]) for index in range(4)]
    )
    side_cv = float(np.std(sides) / max(float(np.mean(sides)), _EPSILON))
    topology_error = center_error + perpendicular_error + side_cv
    center = (center0 + center1) / 2.0
    if length1 > length0:
        # 保证 diagonal0 为较长对角线（作为宽度方向）。
        diagonal0, diagonal1 = diagonal1, diagonal0
        length0, length1 = length1, length0
    angle = math.atan2(float(diagonal0[1]), float(diagonal0[0]))
    return _Candidate(
        model="diamond",
        params={
            "preset": "diamond",
            "center_page": _point(center),
            "width": _round(length0),
            "height": _round(length1),
            "rotation_deg": _round(_normalize_rotation(math.degrees(angle))),
            "vertices_page": [_point(item) for item in points],
        },
        normalized_rms=topology_error / 3.0,
        normalized_p95=max(center_error, perpendicular_error, side_cv),
        normalized_max=max(center_error, perpendicular_error, side_cv),
        topology_score=max(0.0, 1.0 - 5.0 * topology_error),
    )


def _select_candidate(candidates: Sequence[_Candidate]) -> _Candidate | None:
    """从候选集中择优：先按损失（loss）升序，损失相同时按模型优先级。

    优先级 line < rect < ellipse < roundRect < triangle < diamond < connector，
    保证在拟合质量接近时优先选择更简单/更典型的形状。
    """
    if not candidates:
        return None
    ranked = sorted(
        candidates,
        key=lambda item: (
            item.loss,
            {
                "line": 0,
                "rect": 1,
                "ellipse": 2,
                "roundRect": 3,
                "triangle": 4,
                "diamond": 5,
                "connector": 6,
            }.get(item.model, 10),
        ),
    )
    return ranked[0]


def _candidate_confidence(selected: _Candidate, candidates: Sequence[_Candidate]) -> float:
    """计算所选候选的几何置信度（0~1）。

    综合三部分：拟合优度 fit（残差越小越接近 1，高斯衰减）、拓扑得分
    topology_score、以及与次优候选的损失差 margin（区分度越大越自信）。
    权重为 0.65/0.2/0.15。
    """
    # 拟合优度：rms、p95 分别按容差 0.004/0.010 归一后做高斯衰减。
    fit = math.exp(
        -0.5
        * (
            (selected.normalized_rms / 0.004) ** 2
            + (selected.normalized_p95 / 0.010) ** 2
        )
    )
    # 与最接近的其他候选之间的损失间隔（区分度）。
    alternatives = sorted(item.loss for item in candidates if item is not selected)
    if alternatives:
        margin = max(0.0, alternatives[0] - selected.loss)
        margin_score = 1.0 - math.exp(-margin / 0.004)
    else:
        margin_score = 1.0
    confidence = 0.65 * fit + 0.2 * selected.topology_score + 0.15 * margin_score
    return _round(max(0.0, min(1.0, confidence)))


def _native_line_gate(candidate: _Candidate) -> bool:
    """直线门控：残差 rms<=0.003 且 p95<=0.008 才允许作为原生直线。"""
    return candidate.normalized_rms <= 0.003 and candidate.normalized_p95 <= 0.008


def _native_shape_gate(candidate: _Candidate) -> bool:
    """形状门控：rms/p95/max 三项误差与拓扑得分同时达标才允许作为原生 preset。"""
    return (
        candidate.normalized_rms <= 0.006
        and candidate.normalized_p95 <= 0.015
        and candidate.normalized_max <= 0.04
        and candidate.topology_score >= 0.75
    )


def _candidate_metrics(candidate: _Candidate | None) -> dict[str, Any] | None:
    """把候选的各项误差/得分整理为可写入报告的度量字典（None 时返回 None）。"""
    if candidate is None:
        return None
    return {
        "normalized_rms": _round(candidate.normalized_rms),
        "normalized_p95": _round(candidate.normalized_p95),
        "normalized_max": _round(candidate.normalized_max),
        "topology_score": _round(candidate.topology_score),
        "loss": _round(candidate.loss),
        "native_policy": candidate.native_policy,
    }


def _minimum_area_frame(points: np.ndarray) -> tuple[np.ndarray, float, float, float]:
    """求点集的最小面积包围矩形（rotating-calipers 思路）。

    利用「最小面积包围框必有一条边与凸包某边共线」的性质：遍历凸包每条边作为候选
    朝向，把点旋到该坐标系求轴对齐包围盒面积，取最小者。返回 (中心, 宽, 高, 角度)，
    并保证 width>=height（height 更大时交换并把角度 +90 度）。
    """
    hull = _convex_hull(points)
    if len(hull) < 2:
        center = np.mean(points, axis=0) if len(points) else np.zeros(2)
        return center, 0.0, 0.0, 0.0
    best: tuple[float, np.ndarray, float, float, float] | None = None
    for index in range(len(hull)):
        # 以当前凸包边方向为候选朝向。
        edge = hull[(index + 1) % len(hull)] - hull[index]
        if np.linalg.norm(edge) <= _EPSILON:
            continue
        angle = math.atan2(float(edge[1]), float(edge[0]))
        cosine, sine = math.cos(angle), math.sin(angle)
        # 旋转矩阵：把点变换到以该边为 x 轴的局部坐标系。
        rotation = np.array([[cosine, sine], [-sine, cosine]])
        local = points @ rotation.T
        minimum, maximum = np.min(local, axis=0), np.max(local, axis=0)
        width, height = float(maximum[0] - minimum[0]), float(maximum[1] - minimum[1])
        area = width * height
        local_center = (minimum + maximum) / 2.0
        page_center = local_center @ rotation  # 中心变回页面坐标。
        candidate = (area, page_center, width, height, angle)
        if best is None or candidate[0] < best[0]:
            best = candidate
    if best is None:
        center = np.mean(points, axis=0)
        return center, 0.0, 0.0, 0.0
    _, center, width, height, angle = best
    if height > width:
        # 规范化为「宽 >= 高」，朝向相应旋转 90 度。
        width, height = height, width
        angle += math.pi / 2.0
    return np.asarray(center), width, height, angle


def _rectangle_points(
    center: np.ndarray,
    width: float,
    height: float,
    angle: float,
    *,
    samples_per_side: int,
) -> np.ndarray:
    """按给定中心/宽高/朝向，采样出矩形四边上的点（每边 samples_per_side 个）。"""
    half_width, half_height = width / 2.0, height / 2.0
    # 局部坐标系下的四个角点。
    corners = np.array(
        [
            [-half_width, -half_height],
            [half_width, -half_height],
            [half_width, half_height],
            [-half_width, half_height],
        ]
    )
    points: list[np.ndarray] = []
    for index in range(4):
        # 沿每条边等间隔插值采样（不含终点，避免重复角点）。
        start, end = corners[index], corners[(index + 1) % 4]
        for ratio in np.linspace(0.0, 1.0, samples_per_side, endpoint=False):
            points.append(start + ratio * (end - start))
    return _from_local(np.asarray(points), center, angle)  # 变换回页面坐标。


def _round_rectangle_points(
    center: np.ndarray,
    width: float,
    height: float,
    angle: float,
    radius: float,
) -> np.ndarray:
    """按给定圆角半径，采样出圆角矩形边界点（四个圆角各采 20 点四分之一圆弧）。"""
    half_width, half_height = width / 2.0, height / 2.0
    # 半径不能超过半宽/半高。
    radius = max(0.0, min(radius, half_width, half_height))
    # 四个圆角的圆心与该角起始弧度（逆时针依次覆盖四分之一圆）。
    corner_centers = [
        (half_width - radius, half_height - radius, 0.0),
        (-half_width + radius, half_height - radius, math.pi / 2.0),
        (-half_width + radius, -half_height + radius, math.pi),
        (half_width - radius, -half_height + radius, 3.0 * math.pi / 2.0),
    ]
    local: list[list[float]] = []
    for x, y, start_angle in corner_centers:
        for theta in np.linspace(start_angle, start_angle + math.pi / 2.0, 20, endpoint=False):
            local.append([x + radius * math.cos(theta), y + radius * math.sin(theta)])
    return _from_local(np.asarray(local), center, angle)


def _ellipse_points(
    center: np.ndarray,
    semi_major: float,
    semi_minor: float,
    angle: float,
) -> np.ndarray:
    """按半长轴/半短轴/朝向，采样出椭圆边界上的 160 个点（页面坐标）。"""
    theta = np.linspace(0.0, 2.0 * math.pi, 160, endpoint=False)
    # 局部坐标系下的椭圆参数方程。
    local = np.column_stack([semi_major * np.cos(theta), semi_minor * np.sin(theta)])
    return _from_local(local, center, angle)


def _from_local(points: np.ndarray, center: np.ndarray, angle: float) -> np.ndarray:
    """把局部坐标点绕原点旋转 angle 后平移到 center（局部 -> 页面坐标变换）。"""
    cosine, sine = math.cos(angle), math.sin(angle)
    # 标准二维旋转矩阵（逆时针）。
    rotation = np.array([[cosine, -sine], [sine, cosine]])
    return points @ rotation.T + center


def _symmetric_metrics(
    source: np.ndarray,
    model: np.ndarray,
    scale: float,
) -> tuple[float, float, float]:
    """计算原始点集与模型边界之间的对称（双向）距离误差。

    同时计算「原始点到模型」和「模型点到原始」的最近距离，合并后归一化，返回
    (rms, p95, max)。双向可避免仅单向贴合造成的漏检。
    """
    if len(source) == 0 or len(model) == 0:
        return 1.0, 1.0, 1.0
    source_distance = _point_to_closed_polyline_distance(source, model)
    model_distance = _point_to_closed_polyline_distance(model, source)
    distances = np.concatenate([source_distance, model_distance]) / max(scale, _EPSILON)
    return _rms(distances), _percentile(distances, 95), float(np.max(distances))


def _point_to_closed_polyline_distance(points: np.ndarray, polyline: np.ndarray) -> np.ndarray:
    """计算各点到「闭合折线」的最近距离（把首点追加到末尾以闭合）。"""
    if len(polyline) < 2:
        return np.linalg.norm(points - polyline[0], axis=1)
    closed = np.vstack([polyline, polyline[0]])
    return _point_to_polyline_distance(points, closed)


def _point_to_polyline_distance(points: np.ndarray, polyline: np.ndarray) -> np.ndarray:
    """向量化计算每个点到折线（各线段）的最近距离。

    对每条线段用投影参数 t（clip 到 [0,1]）求最近点，再取所有线段中的最小距离。
    """
    starts, ends = polyline[:-1], polyline[1:]
    if len(starts) == 0:
        return np.full(len(points), float("inf"))
    segment = ends - starts
    segment_norm = np.sum(segment * segment, axis=1)  # 每段长度平方。
    difference = points[:, None, :] - starts[None, :, :]
    # 投影比例 t = (P-A)·(B-A) / |B-A|^2，限制在线段内 [0,1]。
    ratios = np.sum(difference * segment[None, :, :], axis=2) / np.maximum(
        segment_norm[None, :], _EPSILON
    )
    ratios = np.clip(ratios, 0.0, 1.0)
    projection = starts[None, :, :] + ratios[:, :, None] * segment[None, :, :]
    distances = np.linalg.norm(points[:, None, :] - projection, axis=2)
    return np.min(distances, axis=1)


def _convex_hull(points: np.ndarray) -> np.ndarray:
    """求二维点集的凸包（Andrew monotone chain 单调链算法）。"""
    unique = sorted({(float(item[0]), float(item[1])) for item in points})
    if len(unique) <= 1:
        return np.asarray(unique, dtype=float)

    def cross(origin: tuple[float, float], left: tuple[float, float], right: tuple[float, float]) -> float:
        # 叉积：判断三点转向（>0 左转，<0 右转）。
        return (left[0] - origin[0]) * (right[1] - origin[1]) - (
            left[1] - origin[1]
        ) * (right[0] - origin[0])

    # 构造下凸壳。
    lower: list[tuple[float, float]] = []
    for point in unique:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    # 构造上凸壳（逆序遍历）。
    upper: list[tuple[float, float]] = []
    for point in reversed(unique):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    # 拼接上下壳，去掉各自末点（与另一半首点重复）。
    return np.asarray(lower[:-1] + upper[:-1], dtype=float)


def _rdp(points: np.ndarray, tolerance: float) -> np.ndarray:
    """Ramer-Douglas-Peucker 折线简化：递归剔除偏离基准弦小于容差的点。"""
    if len(points) <= 2:
        return points
    start, end = points[0], points[-1]
    segment = end - start
    denominator = float(np.dot(segment, segment))
    if denominator <= _EPSILON:
        # 首尾重合：以到起点距离作为偏差。
        distances = np.linalg.norm(points - start, axis=1)
    else:
        # 各点到首尾连线的垂距。
        ratios = np.clip(((points - start) @ segment) / denominator, 0.0, 1.0)
        projection = start + ratios[:, None] * segment
        distances = np.linalg.norm(points - projection, axis=1)
    index = int(np.argmax(distances))
    if distances[index] <= tolerance:
        # 最大偏差都在容差内：整段用首尾两点近似。
        return np.vstack([start, end])
    # 否则以最远点为界，递归简化左右两段并拼接。
    left = _rdp(points[: index + 1], tolerance)
    right = _rdp(points[index:], tolerance)
    return np.vstack([left[:-1], right])


def _sample_exact_path(commands: Sequence[Mapping[str, Any]]) -> list[np.ndarray]:
    """把精确路径命令按弧长自适应采样为折线点集（每个子路径一组点）。

    直线段按长度均匀细分；三次贝塞尔用控制多边形长度估计细分数并按参数方程采样；
    Z 命令补回起点闭合。细分密度随路径粗略对角线尺度自适应。用于后续形状拟合。
    """
    rough_bbox = _control_bbox(commands)
    diagonal = max(_bbox_diagonal(rough_bbox), _EPSILON)
    subpaths: list[list[np.ndarray]] = []
    current_points: list[np.ndarray] = []
    current: np.ndarray | None = None
    start: np.ndarray | None = None

    for raw in commands:
        op = str(raw.get("op", "")).upper()
        if op == "M":
            # moveto：开启新子路径，先保存已有点集。
            if current_points:
                subpaths.append(current_points)
            current = np.asarray(raw["p"], dtype=float)
            start = current.copy()
            current_points = [current.copy()]
        elif op == "L" and current is not None:
            # lineto：按段长细分（每 1.5% 对角线一段，1~64 段）。
            end = np.asarray(raw["p"], dtype=float)
            length = float(np.linalg.norm(end - current))
            count = max(1, min(64, int(math.ceil(length / (0.015 * diagonal)))))
            for ratio in np.linspace(0.0, 1.0, count + 1)[1:]:
                current_points.append(current + ratio * (end - current))
            current = end
        elif op == "C" and current is not None:
            # 三次贝塞尔：用控制多边形长度估计细分数（4~96 段）后按参数方程采样。
            control1 = np.asarray(raw["c1"], dtype=float)
            control2 = np.asarray(raw["c2"], dtype=float)
            end = np.asarray(raw["p"], dtype=float)
            control_length = (
                np.linalg.norm(control1 - current)
                + np.linalg.norm(control2 - control1)
                + np.linalg.norm(end - control2)
            )
            count = max(4, min(96, int(math.ceil(control_length / (0.01 * diagonal)))))
            for ratio in np.linspace(0.0, 1.0, count + 1)[1:]:
                inverse = 1.0 - ratio
                # 三次贝塞尔基函数：B(t)=(1-t)^3 P0 + 3(1-t)^2 t P1 + 3(1-t) t^2 P2 + t^3 P3。
                point = (
                    inverse**3 * current
                    + 3.0 * inverse**2 * ratio * control1
                    + 3.0 * inverse * ratio**2 * control2
                    + ratio**3 * end
                )
                current_points.append(point)
            current = end
        elif op == "Z" and current is not None and start is not None:
            # closepath：当前点未回到起点则补一点闭合。
            if np.linalg.norm(current - start) > 1e-9 * diagonal:
                current_points.append(start.copy())
            current = start.copy()
    if current_points:
        subpaths.append(current_points)
    return [np.asarray(item, dtype=float) for item in subpaths if item]


def _exact_path_bbox(commands: Sequence[Mapping[str, Any]]) -> list[float]:
    """计算精确路径的严密包围盒（对贝塞尔段求导数零点得到真实极值点）。"""
    points: list[np.ndarray] = []
    current: np.ndarray | None = None
    start: np.ndarray | None = None
    for raw in commands:
        op = str(raw.get("op", "")).upper()
        if op == "M":
            current = np.asarray(raw["p"], dtype=float)
            start = current.copy()
            points.append(current)
        elif op == "L" and current is not None:
            current = np.asarray(raw["p"], dtype=float)
            points.append(current)
        elif op == "C" and current is not None:
            # 贝塞尔段：除端点外，还需加入各维度导数为零处的极值点。
            p0 = current
            p1 = np.asarray(raw["c1"], dtype=float)
            p2 = np.asarray(raw["c2"], dtype=float)
            p3 = np.asarray(raw["p"], dtype=float)
            points.extend([p0, p3])
            for dimension in range(2):
                # B'(t)=0 为关于 t 的二次方程 a t^2 + b t + c = 0（系数经整理）。
                a = -p0[dimension] + 3 * p1[dimension] - 3 * p2[dimension] + p3[dimension]
                b = 2 * (p0[dimension] - 2 * p1[dimension] + p2[dimension])
                c = -p0[dimension] + p1[dimension]
                roots = np.roots([a, b, c]) if abs(a) > _EPSILON else np.roots([b, c])
                for root in roots:
                    # 只取 (0,1) 内的实根，代回贝塞尔公式求极值点。
                    if abs(float(np.imag(root))) > 1e-9:
                        continue
                    ratio = float(np.real(root))
                    if 0.0 < ratio < 1.0:
                        inverse = 1.0 - ratio
                        point = (
                            inverse**3 * p0
                            + 3 * inverse**2 * ratio * p1
                            + 3 * inverse * ratio**2 * p2
                            + ratio**3 * p3
                        )
                        points.append(point)
            current = p3
        elif op == "Z" and start is not None:
            points.append(start)
            current = start.copy()
    if not points:
        return [0.0, 0.0, 0.0, 0.0]
    array = np.asarray(points, dtype=float)
    # 返回 [xmin, ymin, xmax, ymax]。
    return [
        _round(float(np.min(array[:, 0]))),
        _round(float(np.min(array[:, 1]))),
        _round(float(np.max(array[:, 0]))),
        _round(float(np.max(array[:, 1]))),
    ]


def _control_bbox(commands: Sequence[Mapping[str, Any]]) -> list[float]:
    """粗略包围盒：直接取所有锚点/控制点（p/c1/c2）极值，仅用于估计尺度。"""
    values: list[Sequence[float]] = []
    for item in commands:
        for key in ("p", "c1", "c2"):
            if key in item:
                values.append(item[key])
    if not values:
        return [0.0, 0.0, 0.0, 0.0]
    points = np.asarray(values, dtype=float)
    return [
        float(np.min(points[:, 0])),
        float(np.min(points[:, 1])),
        float(np.max(points[:, 0])),
        float(np.max(points[:, 1])),
    ]


def _linear_vertices(commands: Sequence[Mapping[str, Any]]) -> list[list[float]]:
    """提取纯直线路径的顶点序列（去除相邻重复点及与首点重合的闭合尾点）。"""
    vertices: list[list[float]] = []
    for item in commands:
        op = str(item.get("op", "")).upper()
        if op in {"M", "L"}:
            point = [float(item["p"][0]), float(item["p"][1])]
            # 与上一个顶点重合则跳过（去重）。
            if not vertices or np.linalg.norm(np.asarray(point) - np.asarray(vertices[-1])) > 1e-9:
                vertices.append(point)
    # 首尾重合时去掉尾点（闭合多边形不重复存首点）。
    if len(vertices) > 1 and np.linalg.norm(
        np.asarray(vertices[0]) - np.asarray(vertices[-1])
    ) <= 1e-9:
        vertices.pop()
    return vertices


def _subpath_count(commands: Sequence[Mapping[str, Any]]) -> int:
    """子路径数量 = M（moveto）命令的个数。"""
    return sum(str(item.get("op", "")).upper() == "M" for item in commands)


def _closed_subpath_flags(commands: Sequence[Mapping[str, Any]]) -> list[bool]:
    """逐子路径返回是否闭合（该子路径内是否出现过 Z 命令）。"""
    flags: list[bool] = []
    active = False
    closed = False
    for item in commands:
        op = str(item.get("op", "")).upper()
        if op == "M":
            # 遇到新子路径，先落盘上一个子路径的闭合状态。
            if active:
                flags.append(closed)
            active, closed = True, False
        elif op == "Z" and active:
            closed = True
    if active:
        flags.append(closed)
    return flags


def _exact_path_from_graph_node(node: Mapping[str, Any]) -> dict[str, Any]:
    """把几何图节点的几何段序列转换为标准 M/L/C/Z 精确路径命令。

    支持 move/line/cubic/rect/polygon/close/quadratic 等多种段类型（含大小写与
    别名）。二次贝塞尔会升阶为三次（DrawingML 只有三次）；矩形/多边形展开为
    L 段并闭合。当样式声明 close_path 时补一个 Z。返回 {"commands": [...]}。
    """
    commands: list[dict[str, Any]] = []
    current: list[float] | None = None
    subpath_start: list[float] | None = None

    def move(point: Sequence[float]) -> None:
        # 生成一个 moveto，并记录当前点与子路径起点。
        nonlocal current, subpath_start
        value = _point(point)
        commands.append({"op": "M", "p": value})
        current = value
        subpath_start = value

    for raw in node.get("geometry", []):
        op = str(raw.get("op", "")).lower()
        if op in {"move", "m"}:
            move(raw.get("point") or raw.get("p"))
        elif op in {"line", "l"}:
            # 直线段：若当前点与段起点不一致，先补一个 move。
            start = _point(raw.get("from") or current or raw.get("start"))
            end = _point(raw.get("to") or raw.get("p") or raw.get("end"))
            if current is None or not _points_equal(current, start):
                move(start)
            commands.append({"op": "L", "p": end})
            current = end
        elif op in {"cubic", "c"}:
            start = _point(raw.get("from") or current or raw.get("start"))
            if current is None or not _points_equal(current, start):
                move(start)
            end = _point(raw.get("to") or raw.get("p") or raw.get("end"))
            commands.append(
                {
                    "op": "C",
                    "c1": _point(raw.get("control1") or raw.get("c1")),
                    "c2": _point(raw.get("control2") or raw.get("c2")),
                    "p": end,
                }
            )
            current = end
        elif op in {"rect", "rectangle"}:
            # 矩形：从左上角出发，四条 L 边闭合。
            x0, y0, x1, y1 = _bbox4(raw.get("rect")) or [0.0, 0.0, 0.0, 0.0]
            move([x0, y0])
            for point in ([x1, y0], [x1, y1], [x0, y1]):
                commands.append({"op": "L", "p": _point(point)})
            commands.append({"op": "Z"})
            current = subpath_start
        elif op == "polygon":
            # 多边形：首点 move，其余点 L，默认闭合。
            points = list(raw.get("points", []))
            if not points:
                continue
            move(points[0])
            for point in points[1:]:
                commands.append({"op": "L", "p": _point(point)})
            if raw.get("closed", True):
                commands.append({"op": "Z"})
                current = subpath_start
        elif op in {"close", "z"}:
            commands.append({"op": "Z"})
            current = subpath_start
        elif op in {"quadratic", "q"}:
            # 二次贝塞尔升阶为三次：C1=P0+2/3(C-P0)，C2=P1+2/3(C-P1)。
            start = _point(raw.get("from") or current or raw.get("start"))
            if current is None or not _points_equal(current, start):
                move(start)
            control = np.asarray(raw.get("control") or raw.get("c"), dtype=float)
            end = np.asarray(raw.get("to") or raw.get("p") or raw.get("end"), dtype=float)
            start_array = np.asarray(start, dtype=float)
            commands.append(
                {
                    "op": "C",
                    "c1": _point(start_array + (2.0 / 3.0) * (control - start_array)),
                    "c2": _point(end + (2.0 / 3.0) * (control - end)),
                    "p": _point(end),
                }
            )
            current = _point(end)

    # 样式要求闭合但末命令不是 Z 时，补一个 Z。
    if node.get("style", {}).get("close_path") and commands:
        if str(commands[-1].get("op", "")).upper() != "Z":
            commands.append({"op": "Z"})
    return {"commands": commands}


def _load_transformed_svg_paths(
    svg_path: Path,
) -> list[tuple[str, Any, dict[str, Any]]]:
    """用 svgpathtools 加载 SVG，返回已应用继承变换的路径列表。

    只保留带 data-agent-path-id 属性的元素；svgpathtools 会把祖先的 transform
    折叠进每条路径。返回 [(path_id, 变换后路径对象, 元素样式), ...]。
    """
    try:
        from svgpathtools import Document
        from svgpathtools.document import CONVERT_ONLY_PATHS
    except ImportError as exc:  # pragma: no cover - project dependency
        raise RuntimeError("svgpathtools is required for svg_paths_to_scene()") from exc

    document = Document(str(svg_path))
    kwargs = {
        # 只处理带有稳定 path-id 的元素；仅转换 <path>（不把其他元素当路径）。
        "path_filter": lambda element: bool(element.get(PATH_ID_ATTR)),
        "path_conversions": CONVERT_ONLY_PATHS,
    }
    transformed = document.paths(**kwargs)
    results: list[tuple[str, Any, dict[str, Any]]] = []
    for path in transformed:
        element = getattr(path, "element", None)
        if element is None:
            continue
        path_id = element.get(PATH_ID_ATTR)
        if not path_id:
            continue
        style = _svg_element_style(element)
        results.append((str(path_id), path, style))
    return results


def _exact_path_from_svgpathtools(path: Any) -> tuple[dict[str, Any], list[str]]:
    """把 svgpathtools 路径对象序列化为标准 M/L/C/Z 命令，并返回近似说明。

    Line/CubicBezier 直接映射；QuadraticBezier 升阶为三次；Arc（椭圆弧）优先转
    为三次贝塞尔近似，失败则退化为若干直线段；其他未知段一律折线化。首尾近似
    重合的子路径追加 Z 闭合。notes 记录发生了哪些近似（供报告审计）。
    """
    from svgpathtools import Arc, CubicBezier, Line, QuadraticBezier

    commands: list[dict[str, Any]] = []
    notes: list[str] = []
    try:
        # 拆分为连续子路径（每段内部首尾相连）。
        subpaths = list(path.continuous_subpaths())
    except Exception:
        subpaths = [path]

    for subpath in subpaths:
        if len(subpath) == 0:
            continue
        commands.append({"op": "M", "p": _complex_point(subpath[0].start)})
        for segment in subpath:
            if isinstance(segment, Line):
                commands.append({"op": "L", "p": _complex_point(segment.end)})
            elif isinstance(segment, CubicBezier):
                commands.append(
                    {
                        "op": "C",
                        "c1": _complex_point(segment.control1),
                        "c2": _complex_point(segment.control2),
                        "p": _complex_point(segment.end),
                    }
                )
            elif isinstance(segment, QuadraticBezier):
                # 二次贝塞尔升阶为三次（C1/C2 由控制点按 2/3 权重推得）。
                start = segment.start
                end = segment.end
                control1 = start + (2.0 / 3.0) * (segment.control - start)
                control2 = end + (2.0 / 3.0) * (segment.control - end)
                commands.append(
                    {
                        "op": "C",
                        "c1": _complex_point(control1),
                        "c2": _complex_point(control2),
                        "p": _complex_point(end),
                    }
                )
            elif isinstance(segment, Arc):
                # 椭圆弧：优先转三次贝塞尔近似。
                cubic_segments: list[Any] = []
                try:
                    cubic_segments = list(segment.as_cubic_curves())
                except Exception:
                    cubic_segments = []
                if cubic_segments:
                    for cubic in cubic_segments:
                        commands.append(
                            {
                                "op": "C",
                                "c1": _complex_point(cubic.control1),
                                "c2": _complex_point(cubic.control2),
                                "p": _complex_point(cubic.end),
                            }
                        )
                    notes.append("elliptical Arc converted to cubic approximation")
                else:
                    # 转贝塞尔失败：退化为 32 段直线近似。
                    for ratio in np.linspace(0.0, 1.0, 33)[1:]:
                        commands.append({"op": "L", "p": _complex_point(segment.point(float(ratio)))})
                    notes.append("elliptical Arc converted to 32 line segments")
            else:
                # 未知段类型：统一用 16 段直线近似。
                for ratio in np.linspace(0.0, 1.0, 17)[1:]:
                    commands.append({"op": "L", "p": _complex_point(segment.point(float(ratio)))})
                notes.append(f"{type(segment).__name__} converted to 16 line segments")
        # 子路径首尾近似重合则补 Z 闭合（阈值随坐标量级自适应）。
        start = subpath[0].start
        end = subpath[-1].end
        subpath_scale = max(abs(start), abs(end), 1.0)
        if abs(start - end) <= 1e-9 * subpath_scale:
            commands.append({"op": "Z"})
    return {"commands": commands}, notes


def _svg_element_style(element: Any) -> dict[str, Any]:
    """收集 SVG 元素的样式：先解析内联 style 属性，再叠加同名 presentation 属性。"""
    style: dict[str, Any] = {}
    inline = element.get("style", "")
    # 解析 "key:value;key:value" 形式的内联样式。
    for declaration in inline.split(";"):
        if ":" not in declaration:
            continue
        key, value = declaration.split(":", 1)
        style[key.strip()] = value.strip()
    # 表现属性（presentation attribute）覆盖：显式属性优先级高于内联样式此处覆盖。
    for key in (
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-opacity",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "opacity",
        "marker-start",
        "marker-end",
        "clip-path",
        "mask",
        "filter",
    ):
        if element.get(key) is not None:
            style[key] = element.get(key)
    return style


def _style_from_svg(raw: Mapping[str, Any]) -> dict[str, Any]:
    """把 SVG 样式字典转换为规范样式（fill/stroke/fill_rule/effects 等）。

    整体透明度 opacity 会与 fill/stroke 各自的 opacity 相乘。stroke 收集线宽、
    线帽、连接、虚线、箭头标记。clip/mask/filter 等无法用 preset 表达的效果作为
    元数据保留在 effects 中。
    """
    overall_alpha = _clamp01(_float(raw.get("opacity"), 1.0))
    fill_raw = raw.get("fill", "black")  # SVG 默认填充为黑色。
    stroke_raw = raw.get("stroke", "none")  # SVG 默认无描边。
    # 最终 alpha = 整体透明度 * 各自 fill/stroke 透明度。
    fill = _paint(fill_raw, overall_alpha * _clamp01(_float(raw.get("fill-opacity"), 1.0)))
    stroke = _paint(
        stroke_raw,
        overall_alpha * _clamp01(_float(raw.get("stroke-opacity"), 1.0)),
    )
    stroke["width"] = _round(_number_prefix(raw.get("stroke-width"), 1.0))
    stroke["line_cap"] = raw.get("stroke-linecap", "butt")
    stroke["line_join"] = raw.get("stroke-linejoin", "miter")
    stroke["dash"] = _dash_value(raw.get("stroke-dasharray"))
    stroke["marker_start"] = raw.get("marker-start")
    stroke["marker_end"] = raw.get("marker-end")
    return {
        "fill": fill,
        "stroke": stroke,
        "fill_rule": str(raw.get("fill-rule", "nonzero")),
        "overall_alpha": _round(overall_alpha),
        "effects": {
            # 保留非 none 的 clip-path/mask/filter 作为元数据（键名连字符转下划线）。
            key.replace("-", "_"): raw.get(key)
            for key in ("clip-path", "mask", "filter")
            if raw.get(key) not in {None, "none"}
        },
        "source_style": _json_safe(dict(raw)),
    }


def _style_from_geometry_graph(raw: Mapping[str, Any]) -> dict[str, Any]:
    """把几何图节点的样式转换为规范样式。

    paint 字段（含 f/s 字符）决定是否有填充/描边；even_odd 对应 evenodd 填充规则；
    渐变信息原样保留在 gradient 中。
    """
    paint_mode = str(raw.get("paint", ""))
    # paint 含 'f' 或未指定时才取填充色；含 's' 或未指定时才取描边色。
    fill_value = raw.get("fill") if "f" in paint_mode or not paint_mode else None
    stroke_value = raw.get("stroke") if "s" in paint_mode or not paint_mode else None
    fill = _paint(fill_value, _clamp01(_float(raw.get("fill_opacity"), 1.0)))
    stroke = _paint(stroke_value, _clamp01(_float(raw.get("stroke_opacity"), 1.0)))
    stroke["width"] = _round(_float(raw.get("stroke_width"), 0.0))
    stroke["line_cap"] = raw.get("line_cap")
    stroke["line_join"] = raw.get("line_join")
    stroke["dash"] = _dash_value(raw.get("dashes"))
    return {
        "fill": fill,
        "stroke": stroke,
        # even_odd 为真则用偶奇填充规则，否则非零环绕。
        "fill_rule": "evenodd" if raw.get("even_odd") else "nonzero",
        "overall_alpha": 1.0,
        "effects": {},
        "source_style": _json_safe(dict(raw)),
        "gradient": _json_safe(raw.get("gradient")),
    }


def _paint(value: Any, alpha: float) -> dict[str, Any]:
    """把任意颜色表示归一化为 paint 字典：{type, rgb, alpha, raw}。

    支持：none/transparent（无填充）、RGB 数组（0~1 或 0~255 自动判定）、
    url(...) 引用（paint_server，如渐变）、CSS 颜色字符串。无法解析时 type=raw。
    """
    if value is None or str(value).strip().lower() in {"none", "transparent", ""}:
        return {"type": "none", "rgb": None, "alpha": 0.0, "raw": value}
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        # RGB 三元组：若分量都 <=1 视为 0~1 归一化，放大到 0~255。
        components = [float(item) for item in value[:3]]
        if max(components, default=0.0) <= 1.0:
            components = [item * 255.0 for item in components]
        rgb = "#" + "".join(f"{max(0, min(255, round(item))):02X}" for item in components)
        return {"type": "solid", "rgb": rgb, "alpha": _round(alpha), "raw": value}
    text = str(value).strip()
    if text.lower().startswith("url("):
        # url(...) 引用（渐变/图案等 paint server），本模块只保留引用不解析。
        return {"type": "paint_server", "rgb": None, "alpha": _round(alpha), "raw": text}
    rgb = _parse_css_color(text)
    return {
        "type": "solid" if rgb else "raw",
        "rgb": rgb,
        "alpha": _round(alpha),
        "raw": text,
    }


def _parse_css_color(value: str) -> str | None:
    """把 CSS 颜色字符串解析为 #RRGGBB。支持命名色、#rgb、#rrggbb、rgb()。"""
    text = value.strip().lower()
    named = {
        "black": "#000000",
        "white": "#FFFFFF",
        "red": "#FF0000",
        "green": "#008000",
        "blue": "#0000FF",
        "yellow": "#FFFF00",
        "gray": "#808080",
        "grey": "#808080",
    }
    if text in named:
        return named[text]
    if re.fullmatch(r"#[0-9a-f]{6}", text):
        return text.upper()
    if re.fullmatch(r"#[0-9a-f]{3}", text):
        # #abc 简写扩展为 #aabbcc。
        return "#" + "".join(character * 2 for character in text[1:]).upper()
    match = re.fullmatch(r"rgb\(([^)]+)\)", text)
    if not match:
        return None
    parts = [part.strip() for part in match.group(1).split(",")]
    if len(parts) != 3:
        return None
    components: list[int] = []
    for part in parts:
        if part.endswith("%"):
            # 百分比分量换算为 0~255。
            components.append(round(255.0 * _float(part[:-1], 0.0) / 100.0))
        else:
            components.append(round(_float(part, 0.0)))
    return "#" + "".join(f"{max(0, min(255, item)):02X}" for item in components)


def _paint_visible(paint: Mapping[str, Any]) -> bool:
    """paint 是否可见：type 不为 none 且 alpha 大于极小阈值。"""
    return paint.get("type") != "none" and _float(paint.get("alpha"), 0.0) > 1e-6


def _graph_text_object(node_id: str, node: Mapping[str, Any], index: int) -> dict[str, Any]:
    """把几何图文本节点转换为规范文本场景对象（含字体、颜色、旋转角、原点）。"""
    bbox = _bbox4(node.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
    source_style = dict(node.get("style", {}))
    color = source_style.get("color")
    paint = _paint(color, _clamp01(_float(source_style.get("opacity"), 1.0)))
    # 文字方向向量 -> 旋转角度（度）。
    direction = source_style.get("direction") or [1.0, 0.0]
    rotation = math.degrees(math.atan2(_float(direction[1]), _float(direction[0])))
    return {
        "id": node_id,
        "kind": "text",
        "source_atom_ids": [node_id],
        "z": _json_number(node.get("z", index + 1)),
        "bbox_page": bbox,
        "geometry_bbox_page": bbox,
        "paint_bbox_page": bbox,
        "style": {
            "fill": paint,
            "font": source_style.get("font", "Arial"),
            "font_size": _round(_float(source_style.get("font_size"), 10.0)),
            "rotation_deg": _round(rotation),
            "source_style": _json_safe(source_style),
        },
        "geometry": {
            "model": "text",
            "text": str(node.get("text", "")),
            # 文本原点：优先用节点 origin，否则用 bbox 左下角。
            "origin_page": _point(node.get("origin") or [bbox[0], bbox[3]]),
            "runs": [
                {
                    "text": str(node.get("text", "")),
                    "font": source_style.get("font", "Arial"),
                    "font_size": _round(_float(source_style.get("font_size"), 10.0)),
                    "color": paint.get("rgb"),
                }
            ],
        },
        "fit_metrics": {
            "geometry_confidence": 1.0,
            "text_content_confidence": 1.0,
            "fallback_reason": None,
        },
        "export_policy": "native_text",
    }


def _graph_image_object(
    node_id: str,
    node: Mapping[str, Any],
    graph_dir: str | Path | None,
) -> dict[str, Any]:
    """把几何图图片节点转换为规范图片场景对象（保留资源相对路径与源变换）。"""
    bbox = _bbox4(node.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
    asset = dict(node.get("asset") or {})
    asset_path = asset.get("path")
    if asset_path:
        raw_path = Path(str(asset_path))
        # Do not resolve against ``graph_dir`` here. A Scene is portable only
        # when its assets remain relative to the Scene/run directory.
        # 不在此处相对 graph_dir 解析绝对路径：场景要可移植，资源应保持相对路径。
        asset_path = raw_path.as_posix()
    return {
        "id": node_id,
        "kind": "image",
        "source_atom_ids": [node_id],
        "z": _json_number(node.get("z")),
        "bbox_page": bbox,
        "geometry_bbox_page": bbox,
        "paint_bbox_page": bbox,
        "style": _json_safe(node.get("style", {})),
        "geometry": {
            "model": "image",
            "asset": {**_json_safe(asset), "resolved_path": asset_path},
            "source_transform": _json_safe(node.get("transform")),
            "paint_order_evidence": _json_safe(node.get("audit", {})),
        },
        "fit_metrics": {"geometry_confidence": 1.0, "fallback_reason": None},
        "export_policy": "native_image",
    }


def _text_objects_from_payload(
    text_payload: Mapping[str, Any] | None,
    z_start: float,
) -> tuple[list[dict[str, Any]], list[str]]:
    """把原生文本载荷（PDF 抽取的 block/line/span）展开为文本场景对象列表。

    只处理第一页；遍历 block->line->span 得到文本跨段（span），每个 span 生成一个
    文本对象。z 序优先用文本 trace 的序号（通过文本+bbox IoU 匹配），匹配不到则在
    矢量之上按顺序递增推断。返回 (对象列表, 告警列表)。
    """
    if not text_payload:
        return [], []
    pages = list(text_payload.get("pages", []))
    if not pages:
        return [], ["text payload contains no pages"]
    warnings: list[str] = []
    if len(pages) > 1:
        warnings.append("text payload has multiple pages; only the first page was adapted")
    page = pages[0]
    blocks = list(page.get("text_blocks") or page.get("blocks") or [])
    # 展平出所有 span，同时保留其 block/line/span 索引与所在 line（用于方向等）。
    spans: list[tuple[int, int, int, Mapping[str, Any], Mapping[str, Any]]] = []
    for block_index, block in enumerate(blocks):
        for line_index, line in enumerate(block.get("lines", [])):
            for span_index, span in enumerate(line.get("spans", [])):
                spans.append((block_index, line_index, span_index, span, line))
    if not spans:
        warnings.append("text payload has no native spans")
        return [], warnings

    # 预取文本 trace 的 z 查找表（含文本、bbox、序号）。
    trace_z = _trace_z_lookup(page.get("text_traces", []))
    objects: list[dict[str, Any]] = []
    for serial, (block_index, line_index, span_index, span, line) in enumerate(spans, 1):
        text = str(span.get("text", ""))
        if not text:
            continue
        bbox = _bbox4(span.get("bbox_pt") or span.get("bbox"))
        if bbox is None:
            warnings.append(f"text span {serial}: missing bbox")
            continue
        source_id = f"text:p1:b{block_index}:l{line_index}:s{span_index}"
        # 文字方向向量 -> 旋转角。
        direction = line.get("direction") or span.get("direction") or [1.0, 0.0]
        rotation = math.degrees(math.atan2(_float(direction[1]), _float(direction[0])))
        color = span.get("color_rgb_8bit")
        alpha = _float(span.get("alpha_8bit"), 255.0) / 255.0
        paint = _paint(color, _clamp01(alpha))
        font_size = _float(span.get("font_size_pt") or span.get("size"), 10.0)
        # 通过文本内容 + bbox IoU 匹配 trace 序号作为 z；匹配不到则用推断值。
        z_value = _match_trace_z(text, bbox, trace_z)
        z_source = "text_trace_sequence_number" if z_value is not None else "inferred_after_vectors"
        if z_value is None:
            z_value = z_start + serial
        traits = [str(item) for item in span.get("font_traits", [])]
        objects.append(
            {
                "id": f"T{serial:06d}",
                "kind": "text",
                "source_atom_ids": [source_id],
                "z": _json_number(z_value),
                "bbox_page": bbox,
                "geometry_bbox_page": bbox,
                "paint_bbox_page": bbox,
                "style": {
                    "fill": paint,
                    "font": span.get("font", "Arial"),
                    "font_size": _round(font_size),
                    "bold": "bold" in traits,
                    "italic": "italic" in traits,
                    "rotation_deg": _round(rotation),
                    "writing_mode": line.get("writing_mode", span.get("writing_mode", 0)),
                    "source_style": _json_safe(span),
                },
                "geometry": {
                    "model": "text",
                    "text": text,
                    "origin_page": _point(span.get("origin_pt") or [bbox[0], bbox[3]]),
                    "runs": [
                        {
                            "text": text,
                            "font": span.get("font", "Arial"),
                            "font_size": _round(font_size),
                            "color": paint.get("rgb"),
                            "bold": "bold" in traits,
                            "italic": "italic" in traits,
                        }
                    ],
                },
                "fit_metrics": {
                    "geometry_confidence": 1.0,
                    "text_content_confidence": 1.0,
                    "z_source": z_source,
                    "fallback_reason": None,
                },
                "export_policy": "native_text",
            }
        )
    return objects, warnings


def _trace_z_lookup(traces: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """整理文本 trace 为 [{text, bbox, z(序号)}]，供 z 序匹配。"""
    result = []
    for trace in traces:
        bbox = _bbox4(trace.get("bbox_pt") or trace.get("bbox"))
        if bbox is None:
            continue
        result.append(
            {
                "text": str(trace.get("text", "")),
                "bbox": bbox,
                "z": trace.get("sequence_number"),
            }
        )
    return result


def _match_trace_z(
    text: str,
    bbox: Sequence[float],
    traces: Sequence[Mapping[str, Any]],
) -> Any:
    """为一个文本 span 匹配 trace 的 z 序号：同文本中取 bbox IoU 最大者，IoU>=0.5 才采纳。"""
    same_text = [trace for trace in traces if trace.get("text") == text and trace.get("z") is not None]
    if not same_text:
        return None
    best = max(same_text, key=lambda item: _bbox_iou(bbox, item["bbox"]))
    return best.get("z") if _bbox_iou(bbox, best["bbox"]) >= 0.5 else None


def _groups_list(
    semantic_groups: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """把语义分组载荷归一化为分组字典列表（兼容 {groups:[...]} 与直接列表两种形式）。"""
    if semantic_groups is None:
        return []
    if isinstance(semantic_groups, Mapping):
        return [dict(item) for item in semantic_groups.get("groups", [])]
    return [dict(item) for item in semantic_groups]


def _semantic_annotations(
    groups: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """把分组展开为「路径 id -> 该路径所属分组注解列表」的映射。

    每条注解含分组 id、语义角色、几何类型、置信度、状态。一条路径可属于多个分组。
    """
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for group in groups:
        annotation = {
            "group_id": group.get("id"),
            "semantic_role": group.get("semantic_role") or group.get("semantic_type"),
            "geometry_type": group.get("geometry_type"),
            "confidence": group.get("confidence"),
            "status": group.get("status"),
        }
        # 分组成员可能记在 path_ids 或 node_ids 下。
        for path_id in group.get("path_ids") or group.get("node_ids") or []:
            result[str(path_id)].append(annotation)
    return result


def _scene_groups(
    groups: Sequence[Mapping[str, Any]],
    object_ids: set[str],
) -> list[dict[str, Any]]:
    """构造场景逻辑分组（logical_group），仅保留成员仍存在于场景中的分组。

    强调 group_policy=logical_only：分组只是逻辑归属，不合并对象、不改变 z 序。
    """
    result = []
    for index, group in enumerate(groups):
        # 只保留仍在场景对象集合中的成员 id。
        source_ids = [
            str(item)
            for item in (group.get("path_ids") or group.get("node_ids") or [])
            if str(item) in object_ids
        ]
        if not source_ids:
            continue
        result.append(
            {
                "id": str(group.get("id") or f"G{index + 1:06d}"),
                "kind": "logical_group",
                "children": source_ids,
                "source_atom_ids": source_ids,
                "semantic_role": group.get("semantic_role") or group.get("semantic_type"),
                "geometry_type": group.get("geometry_type"),
                "confidence": _json_number(group.get("confidence")),
                "bbox_page": _bbox4(group.get("bbox")),
                "z_range": _json_safe(group.get("z_range")),
                "group_policy": "logical_only",  # 仅逻辑分组，绝不合并/改动几何。
                "rationale": group.get("rationale") or group.get("evidence"),
            }
        )
    return result


def _semantic_relations(
    semantic_groups: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """提取语义关系（relations）；仅在载荷为字典形式时存在，否则返回空列表。"""
    if isinstance(semantic_groups, Mapping):
        return _json_safe(semantic_groups.get("relations", []))
    return []


def _canonical_scene_to_render_scene_with_stats(
    scene: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把规范场景转换为渲染场景，并返回转换统计（被略过的透明/不可渲染对象 id）。

    补全画布的 view_box 与 slide_size_pt；逐个对象转成渲染对象，透明对象与无法
    渲染的对象被剔除并记入统计。
    """
    result = dict(_json_safe(scene))
    canvas = dict(result.get("canvas", {}))
    view_box = _bbox4(canvas.get("view_box")) or [0.0, 0.0, 1.0, 1.0]
    canvas["view_box"] = view_box
    if not canvas.get("slide_size_pt"):
        # 未给定幻灯片尺寸时，用 view_box 的宽高（下限 1e-6 防止为零）。
        canvas["slide_size_pt"] = [
            max(_round(view_box[2] - view_box[0]), 1e-6),
            max(_round(view_box[3] - view_box[1]), 1e-6),
        ]
    result["canvas"] = canvas
    result["components"] = []

    rendered_objects: list[dict[str, Any]] = []
    transparent_ids: list[str] = []
    unsupported_ids: list[str] = []
    for raw in scene.get("objects", []):
        canonical = dict(raw)
        if (
            canonical.get("kind") == "transparent"
            or canonical.get("export_policy") == "skip_transparent"
        ):
            # 透明对象直接跳过（不渲染）。
            transparent_ids.append(str(canonical.get("id")))
            continue
        rendered = _canonical_object_to_render_object(canonical)
        if rendered is None:
            # 无可渲染原生几何：记为不支持并剔除。
            unsupported_ids.append(str(canonical.get("id")))
            continue
        rendered_objects.append(rendered)
    result["objects"] = sorted(rendered_objects, key=_scene_sort_key)
    return result, {
        "omitted_transparent_ids": transparent_ids,
        "omitted_unsupported_ids": unsupported_ids,
    }


def _canonical_object_to_render_object(
    canonical: Mapping[str, Any],
) -> dict[str, Any] | None:
    """把单个规范对象转换为渲染对象（text/image/connector/preset_shape/freeform）。

    根据 model 与 export_policy 分派到不同渲染类型；preset 形状回退到未旋转包围盒 +
    旋转角样式；直线/连接线转端点表示；其余矢量落回精确 freeform 命令。无法渲染
    时返回 None（供上层剔除）。
    """
    geometry = dict(canonical.get("geometry", {}))
    model = str(geometry.get("model", "unknown"))
    policy = str(canonical.get("export_policy", "preserve_unknown"))
    canonical_style = dict(canonical.get("style", {}))
    # 渲染 bbox 优先用几何包围盒，其次绘制包围盒。
    bbox = (
        _bbox4(canonical.get("geometry_bbox_page"))
        or _bbox4(canonical.get("bbox_page"))
        or [0.0, 0.0, 0.0, 0.0]
    )
    z_value = _json_number(canonical.get("z"))
    # 所有渲染对象共享的基础字段（保留规范元数据以便审计/回溯）。
    base = {
        "id": str(canonical.get("id")),
        "space": "page",
        "bbox": bbox,
        "z": z_value if z_value is not None else 0,
        "source_atom_ids": [
            str(value) for value in canonical.get("source_atom_ids", [])
        ],
        "canonical_kind": canonical.get("kind"),
        "canonical_style": _json_safe(canonical_style),
        "bbox_page": _json_safe(canonical.get("bbox_page")),
        "geometry_bbox_page": _json_safe(canonical.get("geometry_bbox_page")),
        "paint_bbox_page": _json_safe(canonical.get("paint_bbox_page")),
        "geometry": _json_safe(geometry),
        "fit_metrics": _json_safe(canonical.get("fit_metrics", {})),
        "export_policy": policy,
        "semantic": _json_safe(canonical.get("semantic", [])),
    }
    for key in ("provenance", "source_paint_bbox_page"):
        if key in canonical:
            base[key] = _json_safe(canonical[key])

    if model == "text" or policy == "native_text":
        # 文本对象：组装渲染器所需的字体/字号/颜色/对齐等样式。
        text_style = {
            "font": canonical_style.get("font", "Arial"),
            "size_pt": _float(canonical_style.get("font_size"), 10.0),
            "bold": bool(canonical_style.get("bold", False)),
            "italic": bool(canonical_style.get("italic", False)),
            "color": _renderer_paint_color(
                canonical_style.get("fill", {}), default="#000000"
            ),
            "align": canonical_style.get("align", "LEFT"),
            "vertical": canonical_style.get("vertical", "TOP"),
            "margin_pt": _float(canonical_style.get("margin_pt"), 0.0),
            "word_wrap": bool(canonical_style.get("word_wrap", False)),
        }
        return {
            **base,
            "type": "text",
            "text": str(geometry.get("text", "")),
            "text_style": text_style,
            "rotation": _float(canonical_style.get("rotation_deg"), 0.0),
        }

    if model == "image" or policy == "native_image":
        # 图片对象：优先用已解析路径，无路径则无法渲染。
        asset = dict(geometry.get("asset", {}))
        path = asset.get("resolved_path") or asset.get("path")
        if not path:
            return None
        return {**base, "type": "image", "path": str(path)}

    if model in {"line", "connector"} and policy in {
        "native_line",
        "native_connector",
    }:
        # 直线/连接线：取折线端点（缺 points 时用 start/end 组装）。
        points = geometry.get("points_page")
        if not points or len(points) < 2:
            start = geometry.get("start_page")
            end = geometry.get("end_page")
            points = [start, end] if start is not None and end is not None else []
        if len(points) < 2:
            return None
        route = str(geometry.get("route", "straight")).lower()
        connector_type = "ELBOW" if route == "elbow" else "STRAIGHT"
        return {
            **base,
            "type": "connector",
            "points": [_point(points[0]), _point(points[-1])],
            "connector_type": connector_type,
            "style": _renderer_line_style(canonical_style),
            "bind": False,
        }

    # 规范模型名 -> 渲染器 preset 枚举名。
    preset_names = {
        "rect": "RECTANGLE",
        "roundRect": "ROUNDED_RECTANGLE",
        "ellipse": "OVAL",
        "triangle": "TRIANGLE",
        "diamond": "DIAMOND",
    }
    if policy == "native_preset" and model in preset_names:
        rotation = _float(geometry.get("rotation_deg"), 0.0)
        rendered = {
            **base,
            "type": "preset_shape",
            "preset": preset_names[model],
            # preset 形状的 bbox 用「未旋转」的中心+宽高框，旋转角单独放到样式里。
            "bbox": _unrotated_primitive_bbox(geometry, bbox),
            "style": _renderer_shape_style(canonical_style, rotation=rotation),
        }
        if model == "roundRect":
            # 圆角矩形附带圆角比例调节值。
            rendered["adjustments"] = {
                "radius_ratio": _float(geometry.get("radius_ratio"), 0.0)
            }
        return rendered

    # 兜底：转换为精确 freeform 命令；无有效命令则无法渲染。
    exact = dict(geometry.get("exact_path", {}))
    commands = _renderer_freeform_commands(exact.get("commands", []))
    if commands:
        return {
            **base,
            "type": "freeform",
            "commands": commands,
            "style": _renderer_shape_style(canonical_style),
        }
    return None


def _renderer_freeform_commands(
    commands: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """把精确路径命令转换为渲染器 freeform 格式：{op, points}。

    M/L 各含 1 个点，C 含 3 个控制/终点，Q 含 2 个点，Z 无点。任何一条命令缺参数
    或含未知 op 则整体放弃（返回空列表，交由上层剔除）。
    """
    result: list[dict[str, Any]] = []
    for raw in commands:
        op = str(raw.get("op", "")).upper()
        if op in {"M", "L"} and raw.get("p") is not None:
            points = [_point(raw["p"])]
        elif op == "C" and all(raw.get(key) is not None for key in ("c1", "c2", "p")):
            points = [_point(raw["c1"]), _point(raw["c2"]), _point(raw["p"])]
        elif op == "Q" and all(raw.get(key) is not None for key in ("c", "p")):
            points = [_point(raw["c"]), _point(raw["p"])]
        elif op == "Z":
            points = []
        else:
            return []
        result.append({"op": op, "points": points})
    return result


def _unrotated_primitive_bbox(
    geometry: Mapping[str, Any],
    fallback: Sequence[float],
) -> list[float]:
    """由 preset 的中心+宽高推导「未旋转」的轴对齐包围盒（供渲染器叠加旋转角）。

    渲染器把 preset 放在这个未旋转框中再单独施加旋转，避免用已旋转的几何包围盒
    导致尺寸偏大。参数无效（无中心或非正宽高）时退回 fallback 包围盒。
    """
    center = geometry.get("center_page")
    width = _float(geometry.get("width"), -1.0)
    height = _float(geometry.get("height"), -1.0)
    if center is None or width <= 0.0 or height <= 0.0:
        return [_round(value) for value in fallback]
    cx, cy = _point(center)
    # 以中心 ± 半宽/半高得到未旋转框。
    return [
        _round(cx - width / 2.0),
        _round(cy - height / 2.0),
        _round(cx + width / 2.0),
        _round(cy + height / 2.0),
    ]


def _renderer_shape_style(
    canonical_style: Mapping[str, Any],
    *,
    rotation: float | None = None,
) -> dict[str, Any]:
    """把规范样式转换为渲染器形状样式（填充色、线条、渐变、可选旋转角）。"""
    style = {
        "fill": _renderer_paint_color(canonical_style.get("fill", {})),
        "line": _renderer_line_style(canonical_style),
        "gradient": _json_safe(canonical_style.get("gradient")),
    }
    if rotation is not None:
        style["rotation"] = _round(rotation)
    return style


def _renderer_line_style(canonical_style: Mapping[str, Any]) -> dict[str, Any]:
    """把规范描边样式转换为渲染器线条样式（颜色、线宽 pt、虚线、箭头）。"""
    stroke = dict(canonical_style.get("stroke", {}))
    width = _float(stroke.get("width"), 0.0)
    # 线宽为 0 视为无线条。
    color = _renderer_paint_color(stroke) if width > 0.0 else "none"
    result = {
        "color": color,
        "width_pt": max(width, 0.0),
        "dash": _renderer_dash_style(stroke.get("dash")),
    }
    # 透传起止箭头（若为结构化字典）。
    for source_key, target_key in (
        ("start_arrow", "start_arrow"),
        ("end_arrow", "end_arrow"),
    ):
        value = stroke.get(source_key)
        if isinstance(value, Mapping):
            result[target_key] = _json_safe(value)
    return result


def _renderer_paint_color(
    paint: Any,
    *,
    default: str = "none",
) -> str:
    """从 paint 字典取 rgb 颜色；不可见或无 rgb 时返回 default。"""
    if not isinstance(paint, Mapping) or not _paint_visible(paint):
        return default
    rgb = paint.get("rgb")
    return str(rgb) if rgb else default


def _renderer_dash_style(value: Any) -> str:
    """把虚线定义归一化为渲染器虚线枚举名（solid/DASH/ROUND_DOT/DASH_DOT）。

    支持字符串别名（DASHED/DOTTED/...）与 dasharray 数值序列（按段数/首两段大小
    粗略判定点线/虚线/点划线）。
    """
    if value is None or str(value).strip().lower() in {"", "none", "solid"}:
        return "solid"
    if isinstance(value, str):
        normalized = value.strip().replace("-", "_").replace(" ", "_").upper()
        aliases = {
            "DASHED": "DASH",
            "DOTTED": "ROUND_DOT",
            "DOT": "ROUND_DOT",
            "DASHDOT": "DASH_DOT",
        }
        return aliases.get(normalized, normalized)
    if isinstance(value, Sequence):
        # 数值型 dasharray：全零视为实线。
        numbers = [abs(_float(item)) for item in value]
        if not numbers or max(numbers) <= _EPSILON:
            return "solid"
        if len(numbers) >= 4:
            return "DASH_DOT"  # 四段及以上近似点划线。
        if len(numbers) >= 2 and numbers[0] <= numbers[1]:
            return "ROUND_DOT"  # 短划+长间隔近似点线。
        return "DASH"
    return "solid"


def _update_report_after_render_conversion(
    report: dict[str, Any],
    rendered_scene: Mapping[str, Any],
    stats: Mapping[str, Any],
) -> None:
    """渲染转换后更新报告：统计渲染对象数、被略过对象数、各渲染类型数量等。"""
    # 保留规范阶段的对象数，再用渲染后的对象数覆盖 scene_object_count。
    report["canonical_scene_object_count"] = report.get("scene_object_count", 0)
    report["scene_object_count"] = len(rendered_scene.get("objects", []))
    report["omitted_transparent_object_count"] = len(
        stats.get("omitted_transparent_ids", [])
    )
    unsupported_ids = list(stats.get("omitted_unsupported_ids", []))
    report["omitted_unsupported_object_ids"] = unsupported_ids
    # 按渲染类型（text/image/connector/preset_shape/freeform）计数。
    report["render_object_types"] = dict(
        sorted(
            Counter(
                str(item.get("type", "unknown"))
                for item in rendered_scene.get("objects", [])
            ).items()
        )
    )
    if unsupported_ids:
        report.setdefault("warnings", []).append(
            "Objects without renderable native geometry were omitted: "
            + ", ".join(unsupported_ids)
        )


def _build_report(
    *,
    adapter: str,
    scene: Mapping[str, Any],
    warnings: Sequence[str],
    source_count: int,
) -> dict[str, Any]:
    """汇总生成转换报告：模型/导出策略计数、原生可编辑对象数、告警与已知局限。"""
    objects = list(scene.get("objects", []))
    # 按几何模型与导出策略分别计数。
    models = Counter(str(item.get("geometry", {}).get("model", "unknown")) for item in objects)
    policies = Counter(str(item.get("export_policy", "unknown")) for item in objects)
    return {
        "schema_version": 1,
        "adapter": adapter,
        "source_object_count": source_count,
        "scene_object_count": len(objects),
        "models": dict(sorted(models.items())),
        "export_policies": dict(sorted(policies.items())),
        # 导出策略以 native_ 开头的即为原生可编辑对象。
        "native_editable_object_count": sum(
            str(item.get("export_policy", "")).startswith("native_") for item in objects
        ),
        "exact_freeform_count": policies.get("native_freeform", 0),
        "transparent_object_count": policies.get("skip_transparent", 0),
        "warnings": list(warnings),
        "limitations": [
            "Primitive confidence is an uncalibrated fit score; isolated PPT render verification is still required.",
            "Arbitrary SVG clip/mask/filter/paint-server effects are preserved as metadata but not represented by a preset.",
            "Semantic groups remain logical-only so z-interleaving cannot be changed by this adapter.",
            "Compound paths with holes or multiple subpaths remain exact freeforms.",
            "Text z-order is inferred when no matching native text trace sequence number is available.",
        ],
    }


def _canvas(
    view_box: Sequence[float],
    *,
    unit: str,
    source: str,
    page_number: int,
) -> dict[str, Any]:
    """构造画布描述：view_box、宽高、幻灯片尺寸（pt）、单位、来源与页码。"""
    x0, y0, x1, y1 = [float(value) for value in view_box]
    return {
        "view_box": [_round(x0), _round(y0), _round(x1), _round(y1)],
        "width": _round(x1 - x0),
        "height": _round(y1 - y0),
        "slide_size_pt": [_round(x1 - x0), _round(y1 - y0)],
        "unit": unit,
        "source": source,
        "page_number": page_number,
    }


def _svg_payload_view_box(value: Any) -> list[float] | None:
    """Interpret an SVG ``viewBox`` payload as x/y/width/height.

    中文说明：把 SVG viewBox 载荷解读为 [x, y, width, height]，并转成
    [xmin, ymin, xmax, ymax] 形式返回（宽/高为负时视为非法返回 None）。
    """

    raw = _bbox4(value)
    if raw is None:
        return None
    x, y, width, height = raw
    if width < 0.0 or height < 0.0:
        return None
    # 由 (x, y, w, h) 转为 (xmin, ymin, xmax, ymax)。
    return [_round(x), _round(y), _round(x + width), _round(y + height)]


def _read_svg_view_box(path: Path) -> list[float] | None:
    """从 SVG 文件根元素读取 viewBox 属性并转为 [xmin, ymin, xmax, ymax]。"""
    import xml.etree.ElementTree as ET

    root = ET.parse(path).getroot()
    value = root.get("viewBox")
    if not value:
        return None
    # viewBox 以空白或逗号分隔的 4 个数（x y w h）。
    numbers = [_float(item) for item in re.split(r"[\s,]+", value.strip()) if item]
    if len(numbers) != 4:
        return None
    x, y, width, height = numbers
    return [_round(x), _round(y), _round(x + width), _round(y + height)]


def _bbox4(value: Any) -> list[float] | None:
    """把任意值规范化为 4 元素浮点包围盒；元素数不为 4 或含非有限值时返回 None。"""
    if value is None:
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if len(numbers) != 4 or not all(math.isfinite(item) for item in numbers):
        return None
    return [_round(item) for item in numbers]


def _bbox_union(boxes: Sequence[Sequence[float]]) -> list[float]:
    """求多个包围盒的并集（最小外接框）。"""
    return [
        _round(min(item[0] for item in boxes)),
        _round(min(item[1] for item in boxes)),
        _round(max(item[2] for item in boxes)),
        _round(max(item[3] for item in boxes)),
    ]


def _bbox_diagonal(bbox: Sequence[float]) -> float:
    """包围盒对角线长度（宽高的欧氏范数），常用作尺度归一化基准。"""
    return math.hypot(float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1]))


def _expand_bbox(bbox: Sequence[float], amount: float) -> list[float]:
    """把包围盒向四周外扩 amount（如按半个描边宽度扩张出绘制包围盒）。"""
    return [
        _round(float(bbox[0]) - amount),
        _round(float(bbox[1]) - amount),
        _round(float(bbox[2]) + amount),
        _round(float(bbox[3]) + amount),
    ]


def _bbox_iou(left: Sequence[float], right: Sequence[float]) -> float:
    """计算两个包围盒的交并比（IoU），用于文本 z 序匹配。"""
    # 交集宽高（无重叠时为 0）。
    width = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
    height = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
    intersection = width * height
    left_area = max(0.0, left[2] - left[0]) * max(0.0, left[3] - left[1])
    right_area = max(0.0, right[2] - right[0]) * max(0.0, right[3] - right[1])
    # IoU = 交集 / 并集。
    return intersection / max(left_area + right_area - intersection, _EPSILON)


def _scene_sort_key(item: Mapping[str, Any]) -> tuple[float, str]:
    """场景对象排序键：先按 z（越大越靠上），z 相同再按 id 稳定排序。"""
    return _numeric_z(item.get("z")), str(item.get("id", ""))


def _numeric_z(value: Any) -> float:
    """把 z 值转为可比较的浮点；无法解析或非有限时视为无穷大（排到最后）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("inf")
    return number if math.isfinite(number) else float("inf")


def _json_number(value: Any) -> int | float | None:
    """把数值规范化为 JSON 友好形式：整数保持 int，其余四舍五入；非法值为 None。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if number.is_integer():
        return int(number)
    return _round(number)


def _json_safe(value: Any) -> Any:
    """递归把任意值转为 JSON 可序列化结构。

    处理 Mapping/序列/numpy 数组与标量/Path/float（四舍五入、非有限值置 None）；
    其余不可识别类型转为字符串。
    """
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return [_json_safe(item) for item in value.tolist()]
    if isinstance(value, np.generic):
        # numpy 标量转为 Python 原生标量。
        return _json_safe(value.item())
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, float):
        return _round(value) if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _complex_point(value: complex) -> list[float]:
    """把 svgpathtools 的复数坐标（real=x, imag=y）转为 [x, y]。"""
    return [_round(float(value.real)), _round(float(value.imag))]


def _point(value: Iterable[Any]) -> list[float]:
    """把二元可迭代对象转为四舍五入后的 [x, y] 浮点点。"""
    x, y = value
    return [_round(float(x)), _round(float(y))]


def _points_equal(left: Sequence[float], right: Sequence[float]) -> bool:
    """判断两点是否近似相等（各分量差 <=1e-9）。"""
    return abs(float(left[0]) - float(right[0])) <= 1e-9 and abs(
        float(left[1]) - float(right[1])
    ) <= 1e-9


def _float(value: Any, default: float = 0.0) -> float:
    """安全转 float：无法解析或非有限值时返回 default。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _number_prefix(value: Any, default: float) -> float:
    """从字符串开头解析数字（如 "2px" -> 2.0），无匹配时返回 default。"""
    if value is None:
        return default
    # 匹配开头的整数/小数/科学计数法。
    match = re.match(r"\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)", str(value))
    return _float(match.group(1), default) if match else default


def _dash_value(value: Any) -> Any:
    """规范化虚线定义：none/空 -> "solid"；数组/字符串 -> 四舍五入后的数值序列。"""
    if value is None or str(value).strip().lower() in {"", "none"}:
        return "solid"
    if isinstance(value, (list, tuple)):
        return [_round(_float(item)) for item in value]
    pdf_dash = re.fullmatch(r'\s*\[([^]]*)\]\s*[-+\d.eE]+\s*', str(value))
    if pdf_dash:
        # Phase is not a dash length. Preserve it separately in source_style.
        values = [_round(float(item)) for item in pdf_dash[1].split()]
        return values if values else 'solid'
    # 字符串形式的 dasharray：按空白/逗号拆分逐项取数字前缀。
    numbers = [
        _number_prefix(item, 0.0)
        for item in re.split(r"[\s,]+", str(value).strip())
        if item
    ]
    return [_round(item) for item in numbers] if numbers else str(value)


def _clamp01(value: float) -> float:
    """把数值夹紧到 [0, 1] 区间（常用于透明度/alpha）。"""
    return max(0.0, min(1.0, value))


def _round(value: float) -> float:
    """按统一精度（_ROUND_DIGITS 位小数）四舍五入，抑制浮点噪声、控制输出体积。"""
    return round(float(value), _ROUND_DIGITS)


def _rms(values: np.ndarray) -> float:
    """均方根（root-mean-square）；空数组返回 0。"""
    return float(math.sqrt(float(np.mean(values * values)))) if len(values) else 0.0


def _percentile(values: np.ndarray, percentile: float) -> float:
    """百分位数；空数组返回 0。"""
    return float(np.percentile(values, percentile)) if len(values) else 0.0


def _normalize_rotation(value: float) -> float:
    """把旋转角规范化到 (-180, 180] 区间；接近 0 时归零，避免 -0/微小噪声。"""
    result = (value + 180.0) % 360.0 - 180.0
    return 0.0 if abs(result) < 1e-9 else result


def _angle_distance_to_right_angle(value: float) -> float:
    """角度到最近的 90 度整数倍的距离（用于判断矩形是否轴对齐）。"""
    return min(abs(value - 90.0 * round(value / 90.0)), 90.0)
