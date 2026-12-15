#!/usr/bin/env python3
"""Case state, stable element inventory, grouping, actions, build and validation."""

# ============================================================================
# 中文模块概述
# ----------------------------------------------------------------------------
# 本文件是“基于图形学的 PDF -> PPTX 转换”管线中的“case（案例）数据构建与提取”核心模块。
# 它围绕一个单页图形 PDF，构建一套稳定、可寻址的矢量图元清单，并在此之上维护
# 分类状态、区域分组、动作解析、产物构建与校验。核心概念如下：
#
#   - 稳定图元清单（stable element inventory）：来自 pdf_core 直接解析 PDF 内容流
#     （content stream）得到的矢量路径（path）。每条路径由 content-stream 地址
#     （stream_xref / start / end）唯一标识，是“权威”的可寻址来源，用于后续的
#     原生删除/重写。
#   - 实例（instance）：同一条路径在页面上可能被绘制多次，每个实例带自己的
#     变换矩阵（CTM）、边界框（bbox）与 SVG 路径。
#   - 绘制类型（drawing_type）：f=填充(fill)、s=描边(stroke)、fs=既填充又描边，
#     即 TARGET_TYPES，是被视为“目标图元”的类型。
#   - 图形学要素：坐标系为 PDF 点(point)，涉及 CTM 变换矩阵、边界框、页面尺寸
#     (rect/cropbox/mediabox)、裁剪(clip)轮廓、DPI/缩放(zoom，渲染像素 <-> PDF 点)等。
#   - 分类工作流：把目标图元划分为 shape（形状，进入 PPT 重建为可编辑图形）与
#     formula（公式，剩余部分），通过多轮 actions/review 迭代直到“干净复核”达标。
#
# 主要产物文件：document.json（页面/来源元数据）、elements.json（图元清单）、
# selection_state.json（分类状态与历史）、groups.json/resolution.json（分组与动作解析）、
# shape_only.pdf / formula_only.pdf / formula_review.pdf（重写后的 PDF）、
# validation.json（校验报告）。
# ============================================================================

from __future__ import annotations

import base64
import hashlib
import json
import math
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import fitz

from . import pdf_core as core


# 各 JSON 产物的 format 标识字符串，用于版本化与格式校验
FORMAT_DOCUMENT = "pdf-shape-extraction-document-v1"
FORMAT_ELEMENTS = "pdf-shape-extraction-elements-v1"
FORMAT_STATE = "pdf-shape-extraction-state-v1"
FORMAT_GROUPS = "pdf-shape-extraction-groups-v1"
FORMAT_ACTIONS = "pdf-shape-extraction-actions-v1"
FORMAT_RESOLUTION = "pdf-shape-extraction-resolution-v1"
# 目标绘制类型：f=填充、s=描边、fs=填充+描边；只有这些类型的路径才被视为可寻址目标图元
TARGET_TYPES = {"f", "s", "fs"}


def now_iso() -> str:
    # 返回当前 UTC 时间的 ISO 字符串（秒级精度），用于给产物打时间戳
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    # 以 UTF-8 读取并解析 JSON 文件
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    # 原子化写 JSON：先写入同名 .tmp 临时文件，再 replace 覆盖目标，避免写入中断导致文件损坏
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def sha256_file(path: Path) -> str:
    # 分块（每块 1MB）计算文件的 SHA256 摘要，用于校验来源 PDF 是否被改动
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def path_sort_key(path_id: str) -> tuple[int, int, int]:
    # 从路径 ID（形如 "x<xref>_s<start>_e<end>"）解析出 (内容流 xref, 起始偏移, 结束偏移)
    # 三元组作为排序键，从而按 content-stream 中的地址顺序稳定排序
    try:
        xref, start, end = path_id.replace("x", "", 1).replace("_s", ",").replace("_e", ",").split(",")
        return (int(xref), int(start), int(end))
    except Exception:
        return (0, 0, 0)


def rect_size(bbox: Iterable[float]) -> tuple[float, float]:
    # 由边界框 (x0,y0,x1,y1) 计算宽、高；用 max(0.0, ...) 防止负值（非法/退化框）
    box = tuple(bbox)
    return max(0.0, box[2] - box[0]), max(0.0, box[3] - box[1])


def rect_area(bbox: Iterable[float]) -> float:
    # 边界框面积 = 宽 * 高
    width, height = rect_size(bbox)
    return width * height


def rect_intersects(left: Iterable[float], right: Iterable[float]) -> bool:
    # 两个边界框是否相交（委托给 pdf_core 的几何判定）
    return core.intersects(left, right)


def rect_contained(box: Iterable[float], region: Iterable[float], tolerance: float = 0.0) -> bool:
    # box 是否被 region 包含（允许 tolerance 容差），委托给 pdf_core
    return core.contained(box, region, tolerance)


def rect_gap(left: Iterable[float], right: Iterable[float]) -> float:
    # 计算两个边界框之间的最短间隙（欧氏距离）：
    # dx/dy 分别为 x、y 方向的间隔（相交时为 0），再取斜边长度
    aa, bb = tuple(left), tuple(right)
    dx = max(aa[0] - bb[2], bb[0] - aa[2], 0.0)  # x 方向间隔（重叠时为 0）
    dy = max(aa[1] - bb[3], bb[1] - aa[3], 0.0)  # y 方向间隔（重叠时为 0）
    return math.hypot(dx, dy)  # 斜边即最短间隙


def bbox_distance(left: Iterable[float], right: Iterable[float]) -> float:
    # 两个边界框四个坐标分量的曼哈顿距离（L1），用作 bbox 近似匹配的误差度量
    aa, bb = tuple(left), tuple(right)
    return sum(abs(a - b) for a, b in zip(aa, bb))


def jsonable(value: Any) -> Any:
    # 把 PyMuPDF/字节等非 JSON 原生类型递归转换为可序列化结构
    if isinstance(value, (fitz.Rect, fitz.IRect, fitz.Point, fitz.Quad, fitz.Matrix)):
        return list(value)  # 几何对象（矩形/点/四边形/变换矩阵）转为坐标列表
    if isinstance(value, bytes):
        return value.hex()  # 字节转十六进制字符串
    if isinstance(value, tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, list):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)  # 其余未知类型退化为字符串


def source_content_summary(document: fitz.Document) -> dict[str, int]:
    # 统计单页 PDF 的来源内容概况：原生文本字符数、可见位图块、图像实例、
    # 矢量绘制(drawings)数量、以及边界框日志(bboxlog)条目数。用于前后对比校验。
    page = document[0]
    raw = page.get_text("rawdict")  # 取原始文本字典（含逐字符信息）
    text_chars = sum(
        len(span.get("chars", []))
        for block in raw.get("blocks", [])
        if block.get("type") == 0  # type==0 表示文本块
        for line in block.get("lines", [])
        for span in line.get("spans", [])
    )
    return {
        "native_text_chars": text_chars,  # 原生文本字符总数
        "visible_image_blocks": sum(block.get("type") == 1 for block in raw.get("blocks", [])),  # type==1 为图像块
        "image_instances": len(page.get_image_info(xrefs=True)),  # 图像实例数
        "drawings": len(page.get_drawings(extended=True)),  # PyMuPDF 解析出的矢量绘制数
        "bboxlog_entries": len(page.get_bboxlog(layers=True)),  # 绘制顺序边界框日志条目数
    }


def _drawing_metadata(document: fitz.Document, elements: list[dict[str, Any]]) -> dict[str, Any]:
    """Best-effort one-to-one match to PyMuPDF drawings for paint metadata.

    Stable editing never relies on this match: it is visual evidence only.

    中文说明：把稳定内容流图元与 PyMuPDF 自身解析出的 drawings 做“尽力而为”的
    一对一匹配，从而给每个实例附加绘制外观元数据（填充色、描边色、线宽、透明度、
    虚线、连接样式等）。此匹配仅作视觉佐证，稳定编辑（原生删除）绝不依赖它。
    """

    # 按页面分组：只保留目标图元(target)的 (element, instance) 对，单页时 page 均为 0
    by_page: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {0: []}
    for element in elements:
        if not element["target"]:
            continue
        for instance in element["instances"]:
            by_page.setdefault(instance["page"], []).append((element, instance))

    matched_elements: list[str] = []
    unmatched_elements: list[str] = []
    unmatched_drawings: list[dict[str, Any]] = []
    pymupdf_total = 0
    for page_number, pairs in by_page.items():
        # 取该页 PyMuPDF drawings 中属于目标类型(f/s/fs)的绘制
        drawings = [dict(item) for item in document[page_number].get_drawings(extended=True) if item.get("type") in TARGET_TYPES]
        pymupdf_total += len(drawings)
        unused = set(range(len(drawings)))  # 尚未被匹配掉的 drawing 下标集合
        pairs.sort(key=lambda pair: path_sort_key(pair[0]["path_id"]))  # 按内容流地址稳定顺序处理
        for element, instance in pairs:
            candidates: list[tuple[float, int]] = []
            for index in unused:
                drawing = drawings[index]
                if drawing.get("type") != element["drawing_type"]:  # 绘制类型须一致
                    continue
                rect = drawing.get("rect") or drawing.get("scissor")  # drawing 的边界框（或裁剪框）
                if rect is None:
                    continue
                score = bbox_distance(instance["bbox"], rect)  # 用 bbox L1 误差作匹配得分（越小越好）
                candidates.append((score, index))
            if not candidates:
                instance["pymupdf_match"] = {"matched": False}
                unmatched_elements.append(element["element_id"])
                continue
            score, index = min(candidates)  # 选误差最小的候选
            width, height = rect_size(instance["bbox"])
            # 容差按图元尺度自适应：至少 1.5，或取较长边的 4%
            tolerance = max(1.5, 0.04 * max(width, height, 1.0))
            if score > tolerance * 4:  # 误差过大则判为未匹配
                instance["pymupdf_match"] = {"matched": False, "nearest_bbox_error": round(score, 6)}
                unmatched_elements.append(element["element_id"])
                continue
            unused.remove(index)  # 该 drawing 被占用
            matched_elements.append(element["element_id"])
            drawing = drawings[index]
            # 从匹配到的 drawing 中提取的外观/几何键
            keys = (
                "rect", "scissor", "type", "fill", "color", "fill_opacity", "stroke_opacity",
                "width", "dashes", "lineCap", "lineJoin", "closePath", "even_odd", "layer", "level", "seqno",
            )
            instance["pymupdf_match"] = {
                "matched": True,
                "bbox_error": round(score, 6),
                **{key: jsonable(drawing.get(key)) for key in keys},
            }
        # 记录该页未被任何图元匹配掉的 drawing，供后续对账/诊断
        unmatched_drawings.extend(
            {
                "page": page_number,
                "drawing_index": index,
                "type": drawings[index].get("type"),
                "rect": jsonable(drawings[index].get("rect")),
                "seqno": drawings[index].get("seqno"),
            }
            for index in sorted(unused)
        )
    return {
        "pymupdf_target_count": pymupdf_total,
        "matched_instance_count": len(matched_elements),
        "unmatched_element_ids": sorted(set(unmatched_elements)),
        "unmatched_pymupdf_drawings": unmatched_drawings,
    }


def _relationship_hints(elements: list[dict[str, Any]], max_hints: int = 8) -> None:
    # 为每个目标图元计算“邻近关系提示”：找出空间上邻近或重叠的其他图元，
    # 供上层分组/分类参考。写回到 element["relationship_hints"]。
    targets = [element for element in elements if element["target"] and element["instances"]]
    # A bounded x-center neighborhood avoids an unbounded all-pairs JSON cost.
    # 中文：按 bbox 的 x 方向中心排序，只在有限邻域内两两比较，避免 O(n^2) 全对比的开销
    ordered = sorted(targets, key=lambda item: (item["instances"][0]["bbox"][0] + item["instances"][0]["bbox"][2]) / 2)
    for index, element in enumerate(ordered):
        bbox = element["instances"][0]["bbox"]
        # 只取当前元素前后各约 36 个邻居作为候选（x-中心邻域窗口）
        candidates = ordered[max(0, index - 36) : index] + ordered[index + 1 : index + 37]
        hints: list[dict[str, Any]] = []
        for other in candidates:
            other_bbox = other["instances"][0]["bbox"]
            gap = rect_gap(bbox, other_bbox)  # 两 bbox 间隙
            if gap > 12 and not rect_intersects(bbox, other_bbox):  # 太远且不相交则跳过
                continue
            bbox_error = bbox_distance(bbox, other_bbox)  # bbox 近似度（L1 误差）
            hints.append(
                {
                    "element_id": other["element_id"],
                    "drawing_type": other["drawing_type"],
                    "bbox_gap": round(gap, 5),
                    "bbox_error": round(bbox_error, 5),
                    "overlaps": rect_intersects(bbox, other_bbox),
                    "near_coincident_bbox": bbox_error <= 0.5,  # 是否近乎重合（如 f/s 成对路径）
                }
            )
        # 按间隙、再按 bbox 误差升序，取前 max_hints 个最相关的提示
        element["relationship_hints"] = sorted(hints, key=lambda item: (item["bbox_gap"], item["bbox_error"]))[:max_hints]


def _apply_clip_effective_geometry(elements: list[dict[str, Any]]) -> None:
    """Use a clip outline as the visible geometry of its covering fill.

    The covering fill keeps its own stable content-stream address for native
    removal, while bbox/group/SVG review sees the much smaller region that is
    actually painted through W/W* n.

    中文说明：当一个大填充路径被裁剪路径(clip)限制可见范围时，用裁剪轮廓作为该
    填充的“有效几何”。原始填充仍保留自己的内容流地址用于原生删除；但 bbox/分组/SVG
    审阅看到的是经 W/W* n 裁剪后真正被绘制出来的、通常小得多的区域。
    原始未裁剪几何被备份到 raw_paint_bbox / raw_paint_svg_path。
    """

    index = {element["element_id"]: element for element in elements}
    # 建立“被供色填充 element_id -> 对应裁剪 element 列表”的映射（owners）
    owners: dict[str, list[dict[str, Any]]] = {}
    for clip in elements:
        for supply_id in clip.get("clip_companion_element_ids", []):
            owners.setdefault(supply_id, []).append(clip)
    for supply_id, clips in owners.items():
        supply = index[supply_id]  # 被裁剪的填充（供色路径）
        supply["clip_owner_element_ids"] = [clip["element_id"] for clip in clips]
        for supply_instance in supply["instances"]:
            # 收集同页的裁剪实例
            candidates = [
                instance
                for clip in clips
                for instance in clip["instances"]
                if instance["page"] == supply_instance["page"]
            ]
            if not candidates:
                continue
            # A companion is normally one-to-one. If several clips share a
            # supply, expose the union and keep all owners in metadata.
            # 中文：一般裁剪与填充一一对应；若多个裁剪共享同一填充，则取它们 bbox 的并集
            x0 = min(instance["bbox"][0] for instance in candidates)
            y0 = min(instance["bbox"][1] for instance in candidates)
            x1 = max(instance["bbox"][2] for instance in candidates)
            y1 = max(instance["bbox"][3] for instance in candidates)
            effective = [x0, y0, x1, y1]  # 有效可见区域（裁剪轮廓的并集边界框）
            supply_instance["raw_paint_bbox"] = supply_instance["bbox"]  # 备份原始未裁剪 bbox
            supply_instance["raw_paint_svg_path"] = supply_instance["svg_path"]  # 备份原始 SVG 路径
            supply_instance["bbox"] = effective  # 用裁剪后区域替换可见 bbox
            supply_instance["svg_path"] = " ".join(instance["svg_path"] for instance in candidates)  # 拼接裁剪轮廓 SVG
            width, height = rect_size(effective)
            supply_instance["width"] = round(width, 6)
            supply_instance["height"] = round(height, 6)
            supply_instance["area"] = round(width * height, 6)
            supply_instance["max_dimension"] = round(max(width, height), 6)
            supply_instance["effective_geometry"] = "clip_outline"  # 标记有效几何来源为裁剪轮廓


def build_elements(document: fitz.Document) -> dict[str, Any]:
    # 从 PDF 内容流构建稳定图元清单（elements.json 的核心内容）。
    # 流程：采集清单 -> 按地址排序并赋予稳定 element_id -> 展开每条路径的实例
    # （含 bbox/CTM/SVG）-> 附加 PyMuPDF 绘制元数据、裁剪有效几何与邻近关系提示。
    inventory = core.collect_inventory(document)  # 解析内容流，得到路径记录与实例
    ordered_ids = sorted(inventory.records, key=path_sort_key)  # 按内容流地址稳定排序
    id_map = {path_id: f"E{index:06d}" for index, path_id in enumerate(ordered_ids, 1)}  # 赋予 E000001 形式的稳定 ID
    # 收集所有作为裁剪伴随(color supply)的路径 ID
    clip_companions = {companion for record in inventory.records.values() for companion in record.path.companion_ids}
    elements: list[dict[str, Any]] = []
    for path_id in ordered_ids:
        record = inventory.records[path_id]
        path = record.path
        instances = []
        for index, instance in enumerate(record.instances, 1):
            bbox = [round(value, 6) for value in instance.bbox]  # 实例边界框（PDF 点坐标）
            width, height = rect_size(bbox)
            instances.append(
                {
                    "instance_id": f"{id_map[path_id]}@p{instance.page:03d}i{index:03d}",  # 实例唯一 ID：元素@页i序号
                    "page": instance.page,
                    "bbox": bbox,
                    "width": round(width, 6),
                    "height": round(height, 6),
                    "area": round(width * height, 6),
                    "max_dimension": round(max(width, height), 6),  # 较长边（用于按尺寸排序）
                    "matrix": [round(value, 8) for value in instance.matrix.values()],  # 该实例的变换矩阵 CTM（6 元素）
                    "svg_path": core.svg_path(path.commands, instance.matrix),  # 将路径命令经 CTM 变换后导出为 SVG 路径串
                }
            )
        target = path.drawing_type in TARGET_TYPES  # 是否为目标图元(f/s/fs)
        elements.append(
            {
                "element_id": id_map[path_id],
                "display_number": int(id_map[path_id][1:]),  # 去掉前缀 E 的展示编号
                "path_id": path_id,
                "target": target,
                "addressable": target,  # 可寻址（可被动作/区域选择）等价于是否为目标
                "drawing_type": path.drawing_type,
                "paint_operator": path.paint,  # PDF 绘制算子（如 f、S、B、b* 等）
                "stream_xref": path.stream_xref,  # 内容流对象号（地址组成）
                "stream_start": path.start,  # 内容流内起始偏移
                "stream_end": path.end,  # 内容流内结束偏移
                "operation_count": path.operations,  # 路径算子总数
                "line_count": path.lines,  # 直线段数
                "curve_count": path.curves,  # 曲线段数
                "contour_count": path.contours,  # 轮廓（子路径）数
                "operator_sequence": list(path.topology),  # 拓扑算子序列（m/l/c/h/re 等）
                "closed_subpaths": sum(command.operator in {"h", "re"} for command in path.commands),
                "clip_rule": path.clip_rule,  # 裁剪规则（非零/奇偶）
                # 裁剪伴随元素（对应的 element_id 列表，仅保留在本清单中的）
                "clip_companion_element_ids": [id_map[item] for item in path.companion_ids if item in id_map],
                "is_clip_color_supply": path_id in clip_companions,  # 本路径是否被别的裁剪用作供色
                "raw_content_base64": base64.b64encode(path.raw_content).decode("ascii"),  # 原始内容流片段（base64，用于原生重写）
                "source_graphics_state": {
                    "raw_line_width": path.graphics_state.raw_line_width,  # 原始线宽（未经 CTM 缩放）
                    "paint_ctm": [
                        round(value, 10) for value in path.graphics_state.ctm.values()  # 绘制时的当前变换矩阵 CTM
                    ],
                    "path_ctm_consistent": path.path_ctm_consistent,  # 路径各实例 CTM 是否一致
                    "line_cap": path.graphics_state.line_cap,  # 线端样式
                    "line_join": path.graphics_state.line_join,  # 线连接样式
                    "miter_limit": path.graphics_state.miter_limit,  # 斜接限制
                    "dash_array": (
                        list(path.graphics_state.dash_array)
                        if path.graphics_state.dash_array is not None
                        else None
                    ),  # 虚线模式数组
                    "dash_phase": path.graphics_state.dash_phase,  # 虚线相位
                    "ext_gstate": path.graphics_state.ext_gstate,  # 扩展图形状态（如透明度）
                },
                "even_odd": path.paint.endswith("*"),  # 填充规则是否为奇偶（算子以 * 结尾）
                "instances": instances,
                "relationship_hints": [],  # 邻近关系提示，稍后由 _relationship_hints 填充
            }
        )
    drawing_match = _drawing_metadata(document, elements)  # 附加 PyMuPDF 绘制外观元数据
    _apply_clip_effective_geometry(elements)  # 应用裁剪有效几何
    _relationship_hints(elements)  # 计算邻近关系提示
    return {
        "format": FORMAT_ELEMENTS,
        "element_count": len(elements),
        "target_count": sum(element["target"] for element in elements),  # 目标图元数
        "target_instance_count": sum(len(element["instances"]) for element in elements if element["target"]),  # 目标实例总数
        "auxiliary_count": sum(not element["target"] for element in elements),  # 非目标（辅助）图元数
        "target_types": {kind: sum(element["drawing_type"] == kind for element in elements) for kind in sorted(TARGET_TYPES)},  # 各目标类型计数
        "drawing_match": drawing_match,
        "elements": elements,
        "path_to_element": id_map,  # path_id -> element_id 映射
    }


def elements_index(case_dir: Path) -> dict[str, dict[str, Any]]:
    # 读取 elements.json，返回 element_id -> element 的索引字典
    return {element["element_id"]: element for element in read_json(case_dir / "elements.json")["elements"]}


def target_ids(case_dir: Path) -> set[str]:
    # 返回所有目标图元的 element_id 集合
    return {element_id for element_id, element in elements_index(case_dir).items() if element["target"]}


def current_round_dir(case_dir: Path) -> Path:
    # 根据 selection_state.json 中的当前轮次，返回（并创建）对应的 round_NNN 目录
    state = read_json(case_dir / "selection_state.json")
    path = case_dir / "rounds" / f"round_{int(state['round']):03d}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def initialize_case(input_pdf: Path, case_dir: Path, force: bool = False) -> dict[str, Any]:
    # 初始化一个 case：校验输入为单页无密码 PDF，拷入 input.pdf，构建图元清单，
    # 写出 document.json / elements.json / selection_state.json 及首轮目录与示例动作文件。
    if not input_pdf.is_file():
        raise FileNotFoundError(input_pdf)
    if case_dir.exists() and any(case_dir.iterdir()):
        if not force:
            raise FileExistsError(f"case directory is not empty: {case_dir}")
        shutil.rmtree(case_dir)  # force=True 时清空已存在的非空目录
    case_dir.mkdir(parents=True, exist_ok=True)
    original = case_dir / "input.pdf"
    shutil.copy2(input_pdf, original)  # 拷贝来源 PDF 到 case 目录作为权威副本
    document = fitz.open(original)
    try:
        # 该管线只接受单页、无密码的图形 PDF
        if not document.is_pdf:
            raise ValueError("input is not a PDF")
        if document.page_count != 1:
            raise ValueError(f"this harness accepts one-page figure PDFs; got {document.page_count} pages")
        if document.needs_pass:
            raise ValueError("password-protected PDFs are not supported")
        page = document[0]
        elements = build_elements(document)  # 构建稳定图元清单
        summary = source_content_summary(document)  # 采集来源内容概况
        document_data = {
            "format": FORMAT_DOCUMENT,
            "created_at": now_iso(),
            "source_filename": input_pdf.name,
            "source_path": "input.pdf",
            "source_sha256": sha256_file(original),  # 来源 PDF 指纹，用于后续一致性校验
            "file_size": original.stat().st_size,
            "pymupdf_version": fitz.VersionBind,
            "page_count": 1,
            "page": {
                "number": 0,
                "rect": list(page.rect),  # 页面矩形（可见区域，PDF 点）
                "cropbox": list(page.cropbox),  # 裁剪框
                "mediabox": list(page.mediabox),  # 媒体框（物理页面尺寸）
                "rotation": page.rotation,  # 页面旋转角
            },
            "source_content": summary,
            "policy": {
                # 策略：目标绘制类型，以及形状/公式两种产物各自保留/剥离的内容种类
                "target_drawing_types": sorted(TARGET_TYPES),
                "shape_only_passthrough": ["image", "native_text", "clip/group", "annotation"],
                "formula_only_strip": ["image", "native_text", "shading", "annotation", "link", "widget"],
            },
        }
    finally:
        document.close()
    write_json(case_dir / "document.json", document_data)
    write_json(case_dir / "elements.json", elements)
    targets = sorted(element["element_id"] for element in elements["elements"] if element["target"])
    # 初始分类状态：全部目标图元进入 unreviewed（未复核），shape/formula 均为空
    state = {
        "format": FORMAT_STATE,
        "source_sha256": document_data["source_sha256"],
        "created_at": now_iso(),
        "round": 0,  # 当前轮次
        "revision": 0,  # 分类修订号（有变更才自增）
        "shape_ids": [],  # 已归为形状的元素
        "formula_confirmed_ids": [],  # 已确认为公式的元素
        "unreviewed_ids": targets,  # 尚未复核的目标元素
        "changed_ids": [],
        "unresolved": [],  # 未能解析的元素
        "clean_review_streak": 0,  # 连续“干净复核”次数
        "last_change_revision": 0,
        "status": "active",
        "next_group_number": 1,  # 下一个分组编号
        "history": [],
    }
    write_json(case_dir / "selection_state.json", state)
    round_dir = current_round_dir(case_dir)
    write_json(round_dir / "groups.json", {"format": FORMAT_GROUPS, "groups": []})
    write_json(round_dir / "review.json", {"round": 0, "status": "not_reviewed"})
    # 写一个动作文件示例，供调用方参考 actions.json 的字段格式
    write_json(
        case_dir / "actions.example.json",
        {
            "format": FORMAT_ACTIONS,
            "round": 1,
            "reason": "Classify inspected paths using current render evidence.",
            "add_shape_element_ids": ["E000001"],
            "remove_shape_element_ids": [],
            "confirm_formula_element_ids": [],
            "add_shape_regions": [],
            "remove_shape_regions": [],
            "confirm_formula_regions": [],
            "confirm_formula_remaining": False,
            "review": None,
        },
    )
    return {
        "case": str(case_dir),
        "document": document_data,
        "elements": {
            key: elements[key]
            for key in ("element_count", "target_count", "target_instance_count", "auxiliary_count", "target_types", "drawing_match")
        },
        "state": state,
    }


def prepare_rule_case(case_dir: Path) -> dict[str, Any]:
    """Prepare every addressable vector path for deterministic reconstruction.

    This is the Qwen-oriented replacement for semantic shape/formula
    partitioning.  Formula contours stay in the same stable vector inventory
    as every other path and normally become editable PowerPoint freeforms.
    No formula-only PDF or raster overlay is created.
    """

    case_dir = Path(case_dir)
    state = read_json(case_dir / "selection_state.json")
    elements = elements_index(case_dir)
    targets = sorted(
        element_id for element_id, element in elements.items() if element["target"]
    )
    state.update(
        {
            "mode": "all_vector_rule_reconstruction",
            "round": 0,
            "revision": 1,
            "shape_ids": targets,
            "formula_confirmed_ids": [],
            "unreviewed_ids": [],
            "changed_ids": [],
            "unresolved": [],
            "clean_review_streak": 0,
            "last_change_revision": 1,
            "status": "complete",
            "history": [
                {
                    "round": 0,
                    "created_at": now_iso(),
                    "reason": "automatic all-vector rule reconstruction",
                    "changed": True,
                    "shape_count": len(targets),
                    "formula_confirmed_count": 0,
                    "unreviewed_count": 0,
                }
            ],
        }
    )
    write_json(case_dir / "selection_state.json", state)

    document = read_json(case_dir / "document.json")
    path_ids = sorted(
        (elements[element_id]["path_id"] for element_id in targets),
        key=path_sort_key,
    )
    build = {
        "format": "pdf2pptx-rule-reconstruction-build-v1",
        "created_at": now_iso(),
        "mode": state["mode"],
        "state_revision": state["revision"],
        "source_sha256": sha256_file(case_dir / "input.pdf"),
        "vector_element_ids": targets,
        "vector_path_ids": path_ids,
        "target_path_count": len(targets),
        "formula_partition": "disabled",
        "formula_rendering": "vector_path_adapter",
        "outputs": {},
    }
    write_json(case_dir / "build_manifest.json", build)
    validation = {
        "format": "pdf2pptx-rule-preparation-validation-v1",
        "created_at": now_iso(),
        "valid": True,
        "errors": [],
        "warnings": [],
        "status": "complete",
        "mode": state["mode"],
        "revision": state["revision"],
        "counts": {
            "target": len(targets),
            "vector": len(targets),
            "unreviewed": 0,
        },
        "page_rect": document["page"]["rect"],
        "build_manifest": build,
    }
    write_json(case_dir / "validation.json", validation)
    return {
        "case": str(case_dir.resolve()),
        "status": "complete",
        "mode": state["mode"],
        "vector_element_count": len(targets),
        "formula_partition": "disabled",
    }


def _validate_ids(ids: Iterable[str], elements: dict[str, dict[str, Any]]) -> set[str]:
    values = set(ids)
    unknown = sorted(values - elements.keys())
    if unknown:
        raise ValueError(f"unknown element IDs: {unknown}")
    invalid = sorted(element_id for element_id in values if not elements[element_id]["target"])
    if invalid:
        raise ValueError(f"IDs are not addressable f/s/fs target paths: {invalid}")
    return values


def inspect_case(case_dir: Path, ids: Iterable[str] | None = None, sort: str = "size_desc", limit: int = 100, detail: bool = False) -> dict[str, Any]:
    state = read_json(case_dir / "selection_state.json")
    elements = elements_index(case_dir)
    selected = _validate_ids(ids, elements) if ids else set(elements)
    records = [elements[element_id] for element_id in selected if elements[element_id]["target"]]
    if sort == "size_desc":
        records.sort(key=lambda item: max((instance["max_dimension"] for instance in item["instances"]), default=0), reverse=True)
    elif sort == "size_asc":
        records.sort(key=lambda item: min((instance["max_dimension"] for instance in item["instances"]), default=0))
    else:
        records.sort(key=lambda item: item["element_id"])
    shape = set(state["shape_ids"])
    formula = set(state["formula_confirmed_ids"])
    compact = []
    for item in records[: max(0, limit)]:
        status = "shape" if item["element_id"] in shape else "formula" if item["element_id"] in formula else "unreviewed"
        pymupdf = item["instances"][0].get("pymupdf_match") if item["instances"] else None
        if pymupdf and not detail:
            pymupdf = {key: pymupdf.get(key) for key in ("matched", "fill", "color", "fill_opacity", "stroke_opacity", "width", "dashes", "seqno", "level")}
        record = {
                "element_id": item["element_id"],
                "status": status,
                "drawing_type": item["drawing_type"],
                "bbox": item["instances"][0]["bbox"] if item["instances"] else None,
                "operation_count": item["operation_count"],
                "line_count": item["line_count"],
                "curve_count": item["curve_count"],
                "contour_count": item["contour_count"],
                "clip_color_supply": item["is_clip_color_supply"],
                "clip_owner_element_ids": item.get("clip_owner_element_ids", []),
                "pymupdf": pymupdf,
                "relationship_hints": item["relationship_hints"] if detail else item["relationship_hints"][:4],
            }
        if detail:
            record["full_element"] = item
        compact.append(record)
    return {"case": str(case_dir.resolve()), "round": state["round"], "revision": state["revision"], "returned": len(compact), "total_target": sum(element["target"] for element in elements.values()), "elements": compact}


def create_group(
    case_dir: Path,
    page: int,
    bbox: list[float],
    mode: str,
    types: set[str],
    source_render_id: str | None,
    tolerance: float = 0.0,
    submitted_coordinate_space: str = "pdf_points",
    submitted_bbox: list[float] | None = None,
) -> dict[str, Any]:
    if page != 0:
        raise ValueError("single-page harness: page must be 0")
    if mode not in {"contained", "intersecting"}:
        raise ValueError("mode must be contained or intersecting")
    if not types or not types <= TARGET_TYPES:
        raise ValueError("types must be a non-empty subset of f,s,fs")
    if len(bbox) != 4 or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        raise ValueError("bbox must be x0,y0,x1,y1")
    if source_render_id and source_render_id not in all_render_entries(case_dir):
        raise ValueError(f"unknown source render ID: {source_render_id}")
    elements = elements_index(case_dir)
    matches: list[dict[str, Any]] = []
    for element_id, element in elements.items():
        if not element["target"] or element["drawing_type"] not in types:
            continue
        hit_instances = []
        for instance in element["instances"]:
            if instance["page"] != page:
                continue
            hit = rect_contained(instance["bbox"], bbox, tolerance) if mode == "contained" else rect_intersects(instance["bbox"], bbox)
            if hit:
                hit_instances.append(instance["instance_id"])
        if hit_instances:
            matches.append({"element_id": element_id, "matched_instances": hit_instances, "all_instances_matched": len(hit_instances) == len(element["instances"])})
    state = read_json(case_dir / "selection_state.json")
    group_id = f"G{int(state['next_group_number']):04d}"
    state["next_group_number"] = int(state["next_group_number"]) + 1
    write_json(case_dir / "selection_state.json", state)
    group = {
        "group_id": group_id,
        "created_at": now_iso(),
        "round": state["round"],
        "page": page,
        "bbox_pdf_points": [float(value) for value in bbox],
        "query_mode": mode,
        "tolerance": tolerance,
        "type_filter": sorted(types),
        "source_render_id": source_render_id,
        "submitted_coordinate_space": submitted_coordinate_space,
        "submitted_bbox": submitted_bbox if submitted_bbox is not None else [float(value) for value in bbox],
        "element_ids": [item["element_id"] for item in matches],
        "matches": matches,
    }
    groups_path = current_round_dir(case_dir) / "groups.json"
    data = read_json(groups_path) if groups_path.exists() else {"format": FORMAT_GROUPS, "groups": []}
    data["groups"].append(group)
    write_json(groups_path, data)
    return group


def load_group(case_dir: Path, group_id: str) -> dict[str, Any]:
    for path in sorted((case_dir / "rounds").glob("round_*/groups.json")):
        for group in read_json(path).get("groups", []):
            if group["group_id"] == group_id:
                return group
    raise ValueError(f"unknown group: {group_id}")


def all_render_entries(case_dir: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for path in sorted((case_dir / "rounds").glob("round_*/renders/**/manifest.json")):
        manifest = read_json(path)
        if "render_id" in manifest:
            entries[manifest["render_id"]] = manifest
        for item in manifest.get("renders", []):
            entries[item["render_id"]] = item
    return entries


def normalize_region(region: dict[str, Any], render_entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    space = region.get("coordinate_space", "pdf_points")
    mode = region.get("mode", "contained")
    if mode not in {"contained", "intersecting"}:
        raise ValueError("region mode must be contained or intersecting")
    tolerance = float(region.get("tolerance", 0.0))
    if space == "pdf_points":
        page = int(region.get("page", 0))
        bbox = list(map(float, region["bbox"]))
        render_id = region.get("render_id")
    elif space == "render_pixels":
        render_id = region.get("render_id")
        if render_id not in render_entries:
            raise ValueError(f"unknown render_id: {render_id}")
        render = render_entries[render_id]
        page = int(render["page"])
        crop = render["crop_pdf"]
        zoom = float(render["zoom"])
        pixels = list(map(float, region["bbox"]))
        bbox = [crop[0] + pixels[0] / zoom, crop[1] + pixels[1] / zoom, crop[0] + pixels[2] / zoom, crop[1] + pixels[3] / zoom]
    else:
        raise ValueError(f"unsupported coordinate_space: {space}")
    if page != 0 or len(bbox) != 4 or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        raise ValueError("invalid single-page region bbox")
    types = set(region.get("types", sorted(TARGET_TYPES)))
    if not types <= TARGET_TYPES:
        raise ValueError("region types must be f/s/fs")
    return {"page": page, "bbox": bbox, "mode": mode, "tolerance": tolerance, "types": sorted(types), "render_id": render_id, "source": region}


def map_regions(regions: list[dict[str, Any]], elements: dict[str, dict[str, Any]]) -> tuple[set[str], list[dict[str, Any]]]:
    mapped: set[str] = set()
    unresolved: list[dict[str, Any]] = []
    for element_id, element in elements.items():
        if not element["target"]:
            continue
        hits = []
        for instance in element["instances"]:
            for region in regions:
                if instance["page"] != region["page"] or element["drawing_type"] not in region["types"]:
                    continue
                hit = rect_contained(instance["bbox"], region["bbox"], region["tolerance"]) if region["mode"] == "contained" else rect_intersects(instance["bbox"], region["bbox"])
                if hit:
                    hits.append(instance["instance_id"])
                    break
        if not hits:
            continue
        if len(hits) != len(element["instances"]):
            unresolved.append({"element_id": element_id, "reason": "shared path has instances outside region", "matched_instances": hits, "instances": element["instances"]})
        else:
            mapped.add(element_id)
    return mapped, unresolved


def _resolve_action_regions(actions: dict[str, Any], case_dir: Path, elements: dict[str, dict[str, Any]]) -> tuple[dict[str, set[str]], list[dict[str, Any]], list[dict[str, Any]]]:
    renders = all_render_entries(case_dir)
    resolved: dict[str, set[str]] = {}
    unresolved: list[dict[str, Any]] = []
    region_report: list[dict[str, Any]] = []
    for field in ("add_shape_regions", "remove_shape_regions", "confirm_formula_regions"):
        normalized = [normalize_region(region, renders) for region in actions.get(field, [])]
        ids, issues = map_regions(normalized, elements)
        unresolved.extend({"field": field, **issue} for issue in issues)
        resolved[field] = ids
        for region in normalized:
            region_ids, region_issues = map_regions([region], elements)
            expected = region["source"].get("expected_element_ids")
            region_report.append(
                {
                    "field": field,
                    "normalized": {key: value for key, value in region.items() if key != "source"},
                    "mapped_element_ids": sorted(region_ids),
                    "expected_element_ids": expected,
                    "confirmation_matches": expected is not None and set(expected) == region_ids,
                    "unresolved": region_issues,
                }
            )
    return resolved, unresolved, region_report


def resolve_actions(case_dir: Path, actions_path: Path) -> dict[str, Any]:
    actions = read_json(actions_path)
    if actions.get("format") != FORMAT_ACTIONS:
        raise ValueError(f"unsupported actions format: {actions.get('format')}")
    state = read_json(case_dir / "selection_state.json")
    expected_round = int(state["round"]) + 1
    if int(actions.get("round", expected_round)) != expected_round:
        raise ValueError(f"actions round must be {expected_round}")
    if not str(actions.get("reason", "")).strip():
        raise ValueError("actions require a non-empty reason")
    elements = elements_index(case_dir)
    resolved, unresolved, regions = _resolve_action_regions(actions, case_dir, elements)
    explicit = {
        "add_shape_element_ids": _validate_ids(actions.get("add_shape_element_ids", []), elements),
        "remove_shape_element_ids": _validate_ids(actions.get("remove_shape_element_ids", []), elements),
        "confirm_formula_element_ids": _validate_ids(actions.get("confirm_formula_element_ids", []), elements),
    }
    confirmation_required = any(item["expected_element_ids"] is None or not item["confirmation_matches"] for item in regions)
    resolution = {
        "format": FORMAT_RESOLUTION,
        "created_at": now_iso(),
        "round": expected_round,
        "actions_path": str(actions_path.resolve()),
        "actions_sha256": sha256_file(actions_path),
        "explicit": {key: sorted(value) for key, value in explicit.items()},
        "mapped": {key: sorted(value) for key, value in resolved.items()},
        "regions": regions,
        "unresolved": unresolved,
        "confirmation_required": confirmation_required,
        "can_apply": not confirmation_required and not unresolved,
    }
    round_dir = case_dir / "rounds" / f"round_{expected_round:03d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    write_json(round_dir / "resolution.json", resolution)
    return resolution


def _clean_review(review: dict[str, Any] | None, state: dict[str, Any], case_dir: Path, changed: bool) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not review:
        return False, ["review is absent"]
    required_false = (
        "shape_missing", "formula_in_shape", "arrowhead_missing", "shape_in_formula", "fs_layer_issue", "unresolved_visual_issue",
    )
    for key in required_false:
        if review.get(key) is not False:
            errors.append(f"review.{key} must be explicitly false")
    if review.get("high_risk_objects_checked") is not True:
        errors.append("review.high_risk_objects_checked must be true")
    render_ids = set(review.get("evidence_render_ids", []))
    entries = all_render_entries(case_dir)
    missing = sorted(render_ids - entries.keys())
    if missing:
        errors.append(f"unknown evidence render IDs: {missing}")
    evidence = [entries[render_id] for render_id in render_ids if render_id in entries]
    full_page = [item for item in evidence if item.get("crop_kind") == "full_page"]
    if not full_page:
        errors.append("review requires current-revision full-page evidence")
    if not any(item.get("status_filter") == "shape" for item in full_page):
        errors.append("review requires a full-page shape view")
    if not any(item.get("status_filter") == "formula" for item in full_page):
        errors.append("review requires a full-page formula view")
    if state.get("changed_ids") and not any(item.get("crop_kind") == "local" and float(item.get("zoom", 0)) >= 5 for item in evidence):
        errors.append("recently changed elements require a local render at zoom >= 5")
    if any(int(item.get("state_revision", -1)) != int(state["revision"]) for item in evidence):
        errors.append("all evidence must be rendered from the current state revision")
    if changed:
        errors.append("a review round with classification changes cannot count as clean")
    if state.get("unresolved"):
        errors.append("selection state has unresolved elements")
    return not errors, errors


def apply_actions(case_dir: Path, actions_path: Path) -> dict[str, Any]:
    actions = read_json(actions_path)
    resolution = resolve_actions(case_dir, actions_path)
    if not resolution["can_apply"]:
        return {"applied": False, "resolution": resolution, "message": "Inspect resolution.json, add exact expected_element_ids to each region, then apply again."}
    state = read_json(case_dir / "selection_state.json")
    elements = elements_index(case_dir)
    targets = {element_id for element_id, element in elements.items() if element["target"]}
    shape = set(state["shape_ids"])
    formula = set(state["formula_confirmed_ids"])
    before_shape, before_formula = set(shape), set(formula)

    add_shape = set(resolution["explicit"]["add_shape_element_ids"]) | set(resolution["mapped"]["add_shape_regions"])
    remove_shape = set(resolution["explicit"]["remove_shape_element_ids"]) | set(resolution["mapped"]["remove_shape_regions"])
    confirm_formula = set(resolution["explicit"]["confirm_formula_element_ids"]) | set(resolution["mapped"]["confirm_formula_regions"])
    # Formula wins same-round conflicts: accidental shape inclusion is the more
    # dangerous error for downstream PPT reconstruction.
    add_shape -= remove_shape | confirm_formula
    shape |= add_shape
    formula -= add_shape
    shape -= remove_shape | confirm_formula
    formula |= remove_shape | confirm_formula

    if actions.get("confirm_formula_remaining"):
        review = actions.get("review") or {}
        if not review.get("evidence_render_ids"):
            raise ValueError("confirm_formula_remaining requires review evidence_render_ids")
        formula |= targets - shape

    formula -= shape
    changed_ids = (shape ^ before_shape) | (formula ^ before_formula)
    changed = bool(changed_ids)
    state["round"] = int(state["round"]) + 1
    if changed:
        state["revision"] = int(state["revision"]) + 1
        state["last_change_revision"] = state["revision"]
        state["changed_ids"] = sorted(changed_ids)
        state["clean_review_streak"] = 0
    state["shape_ids"] = sorted(shape)
    state["formula_confirmed_ids"] = sorted(formula)
    state["unreviewed_ids"] = sorted(targets - shape - formula)
    state["unresolved"] = resolution["unresolved"]
    clean, review_errors = _clean_review(actions.get("review"), state, case_dir, changed)
    state["clean_review_streak"] = int(state.get("clean_review_streak", 0)) + 1 if clean else 0
    state["status"] = "complete" if state["clean_review_streak"] >= 2 and not state["unreviewed_ids"] else "active"
    history_item = {
        "round": state["round"],
        "created_at": now_iso(),
        "reason": actions["reason"],
        "changed": changed,
        "changed_ids": sorted(changed_ids),
        "shape_count": len(shape),
        "formula_confirmed_count": len(formula),
        "unreviewed_count": len(state["unreviewed_ids"]),
        "review": actions.get("review"),
        "clean_review": clean,
        "review_errors": review_errors,
    }
    state["history"].append(history_item)
    write_json(case_dir / "selection_state.json", state)
    round_dir = case_dir / "rounds" / f"round_{state['round']:03d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(actions_path, round_dir / "actions.json")
    write_json(round_dir / "resolution.json", resolution)
    write_json(round_dir / "review.json", {"round": state["round"], "review": actions.get("review"), "clean": clean, "errors": review_errors})
    write_json(round_dir / "groups.json", {"format": FORMAT_GROUPS, "groups": []})
    return {"applied": True, "state": state, "review_errors": review_errors}


def selected_path_sets(case_dir: Path) -> tuple[set[str], set[str], dict[str, dict[str, Any]]]:
    elements = elements_index(case_dir)
    state = read_json(case_dir / "selection_state.json")
    shape_ids = set(state["shape_ids"])
    target = {element_id for element_id, element in elements.items() if element["target"]}
    formula_ids = target - shape_ids
    return {elements[element_id]["path_id"] for element_id in shape_ids}, {elements[element_id]["path_id"] for element_id in formula_ids}, elements


def _add_formula_review_background(source: Path, output: Path) -> None:
    document = fitz.open(source)
    try:
        page = document[0]
        page.draw_rect(page.rect, color=None, fill=(1.0, 0.965, 0.80), overlay=False)
        if output.exists():
            output.unlink()
        document.save(output, garbage=4, deflate=True)
    finally:
        document.close()


def build_outputs(case_dir: Path) -> dict[str, Any]:
    source = case_dir / "input.pdf"
    shape_paths, formula_paths, elements = selected_path_sets(case_dir)
    target_paths = {element["path_id"] for element in elements.values() if element["target"]}
    shape_output = case_dir / "shape_only.pdf"
    formula_output = case_dir / "formula_only.pdf"
    formula_review = case_dir / "formula_review.pdf"
    # Shape output removes formula and preserves all non-target content in its
    # original stream position, so raster image/native text z-order is retained.
    shape_removed = core.save_rewritten(source, shape_output, formula_paths, strip_non_paths=False)
    # Pure formula output removes shapes plus raster/text/shading passthrough.
    formula_removed = core.save_rewritten(source, formula_output, shape_paths, strip_non_paths=True)
    _add_formula_review_background(formula_output, formula_review)
    state = read_json(case_dir / "selection_state.json")
    manifest = {
        "format": "pdf-shape-extraction-build-v1",
        "created_at": now_iso(),
        "state_revision": state["revision"],
        "source_sha256": sha256_file(source),
        "shape_element_ids": sorted(state["shape_ids"]),
        "formula_element_ids": [],
        "shape_path_ids": sorted(shape_paths, key=path_sort_key),
        "formula_path_ids": sorted(formula_paths, key=path_sort_key),
        "target_path_count": len(target_paths),
        "shape_removed_from_output": len(shape_removed),
        "formula_removed_from_output": len(formula_removed),
        "outputs": {
            "shape_only": {"path": shape_output.name, "sha256": sha256_file(shape_output)},
            "formula_only": {"path": formula_output.name, "sha256": sha256_file(formula_output)},
            "formula_review": {"path": formula_review.name, "sha256": sha256_file(formula_review)},
        },
    }
    target_element_ids = {element_id for element_id, element in elements.items() if element["target"]}
    manifest["formula_element_ids"] = sorted(target_element_ids - set(state["shape_ids"]))
    write_json(case_dir / "build_manifest.json", manifest)
    return manifest


def _output_summary(path: Path) -> dict[str, Any]:
    document = fitz.open(path)
    try:
        inventory = core.collect_inventory(document)
        types = [record.path.drawing_type for record in inventory.records.values()]
        return {
            "page_count": document.page_count,
            "page_rect": list(document[0].rect),
            "content": source_content_summary(document),
            "target_path_count": sum(kind in TARGET_TYPES for kind in types),
            "target_types": {kind: types.count(kind) for kind in sorted(TARGET_TYPES)},
        }
    finally:
        document.close()


def _reconcile_pymupdf_combined_fs(
    element_data: dict[str, Any], elements: dict[str, dict[str, Any]]
) -> list[dict[str, Any]] | None:
    """Recognize PyMuPDF ``fs`` records that combine stable ``f`` + ``s`` paths.

    Some producer streams paint an identical path once with fill and once with
    stroke.  PyMuPDF may expose that pair as one ``fs`` drawing even though the
    content-stream inventory correctly keeps two independently addressable
    paint operators.  Accept the representation difference only when every
    unmatched drawing has exactly one same-page, near-coincident ``f`` element
    and one ``s`` element, every involved element has one instance, and the
    count delta is explained exactly by those pairs.

    The initial best-effort matcher can occasionally assign the stroke member
    of such a pair to a later, nearby stroke drawing.  In that case the true
    later stroke is left unmatched.  Reconcile that displacement only when the
    borrowed match is not near the paired element's bbox and maps uniquely and
    near-exactly to the leftover stable stroke.
    """

    drawing_match = element_data.get("drawing_match", {})
    unmatched_ids = list(drawing_match.get("unmatched_element_ids") or [])
    unmatched_drawings = list(drawing_match.get("unmatched_pymupdf_drawings") or [])
    stable_count = element_data.get("target_instance_count")
    pymupdf_count = drawing_match.get("pymupdf_target_count")
    if not unmatched_drawings or len(unmatched_ids) != 2 * len(unmatched_drawings):
        return None
    if stable_count != pymupdf_count + len(unmatched_drawings):
        return None
    if any(drawing.get("type") != "fs" or drawing.get("rect") is None for drawing in unmatched_drawings):
        return None

    unmatched_set = set(unmatched_ids)
    unused_pair_elements = {
        element_id
        for element_id, element in elements.items()
        if element.get("target") and element.get("drawing_type") in {"f", "s"}
    }
    reconciled: list[dict[str, Any]] = []
    for drawing in unmatched_drawings:
        rect = drawing["rect"]
        candidates: dict[str, list[str]] = {"f": [], "s": []}
        for element_id in sorted(unused_pair_elements):
            element = elements.get(element_id)
            if not element or element.get("drawing_type") not in candidates:
                continue
            instances = element.get("instances") or []
            if len(instances) != 1 or instances[0].get("page") != drawing.get("page"):
                continue
            bbox = instances[0].get("bbox")
            if bbox is None:
                continue
            if bbox_distance(bbox, rect) <= 0.5:
                candidates[element["drawing_type"]].append(element_id)
        if len(candidates["f"]) != 1 or len(candidates["s"]) != 1:
            return None
        pair = [candidates["f"][0], candidates["s"][0]]
        unused_pair_elements.difference_update(pair)
        reconciled.append(
            {
                "page": drawing.get("page"),
                "seqno": drawing.get("seqno"),
                "pymupdf_type": "fs",
                "stable_element_ids": pair,
            }
        )

    paired_ids = {
        element_id
        for item in reconciled
        for element_id in item["stable_element_ids"]
    }
    borrowed_ids = paired_ids - unmatched_set
    leftover_ids = unmatched_set - paired_ids
    if len(borrowed_ids) != len(leftover_ids):
        return None

    unused_leftovers = set(leftover_ids)
    for borrowed_id in sorted(borrowed_ids):
        borrowed = elements[borrowed_id]
        instances = borrowed.get("instances") or []
        if len(instances) != 1:
            return None
        instance = instances[0]
        match = instance.get("pymupdf_match") or {}
        matched_rect = match.get("rect")
        if not match.get("matched") or matched_rect is None:
            return None
        if bbox_distance(instance.get("bbox"), matched_rect) <= 0.5:
            return None
        candidates = []
        for element_id in sorted(unused_leftovers):
            element = elements.get(element_id)
            if not element or element.get("drawing_type") != borrowed.get("drawing_type"):
                continue
            leftover_instances = element.get("instances") or []
            if len(leftover_instances) != 1 or leftover_instances[0].get("page") != instance.get("page"):
                continue
            bbox = leftover_instances[0].get("bbox")
            if bbox is not None and bbox_distance(bbox, matched_rect) <= 0.5:
                candidates.append(element_id)
        if len(candidates) != 1:
            return None
        replacement_id = candidates[0]
        unused_leftovers.remove(replacement_id)
        for item in reconciled:
            if borrowed_id in item["stable_element_ids"]:
                item.setdefault("reassigned_matches", []).append(
                    {"from_element_id": borrowed_id, "to_element_id": replacement_id}
                )
                break
    return reconciled if not unused_leftovers else None


def validate_case(
    case_dir: Path,
    enforce_pymupdf_drawing_match: bool = False,
    passthrough_errors_are_warnings: bool = True,
) -> dict[str, Any]:
    """Build and validate a completed extraction case.

    The stable content-stream inventory is authoritative.  PyMuPDF's drawing
    inventory is retained as useful diagnostic evidence, but it is not a hard
    completion gate by default because PyMuPDF can aggregate separate ``f``
    and ``s`` paint operations into a single ``fs`` drawing.  Callers that
    need the legacy one-to-one gate can set
    ``enforce_pymupdf_drawing_match=True``.

    Text and image passthrough checks for ``shape_only.pdf`` are warnings by
    default.  Downstream reconstruction restores both directly from the source
    PDF, so a passthrough discrepancy should be visible without incorrectly
    rejecting an otherwise usable path partition.  Set
    ``passthrough_errors_are_warnings=False`` to make these checks strict.
    """

    case_dir = Path(case_dir)
    build = build_outputs(case_dir)
    state = read_json(case_dir / "selection_state.json")
    document_data = read_json(case_dir / "document.json")
    elements = elements_index(case_dir)
    target = {element_id for element_id, element in elements.items() if element["target"]}
    shape = set(state["shape_ids"])
    formula = target - shape
    formula_confirmed = set(state.get("formula_confirmed_ids") or [])
    errors: list[str] = []
    warnings: list[str] = []
    if shape & formula:
        errors.append("shape and formula sets overlap")
    if shape | formula != target:
        errors.append("shape/formula sets do not partition target f/s/fs elements")
    if formula_confirmed != formula:
        errors.append("formula_confirmed_ids do not match the formula partition")
    if state.get("unresolved"):
        errors.append(f"state has {len(state['unresolved'])} unresolved elements")
    if state.get("unreviewed_ids"):
        errors.append(f"state has {len(state['unreviewed_ids'])} unreviewed elements")
    source_sha256 = sha256_file(case_dir / "input.pdf")
    if document_data.get("source_sha256") != source_sha256:
        errors.append("input.pdf SHA256 differs from document.json")
    if state.get("source_sha256") != source_sha256:
        errors.append("input.pdf SHA256 differs from selection_state.json")
    element_data = read_json(case_dir / "elements.json")
    drawing_match = element_data.get("drawing_match", {})
    combined_fs = _reconcile_pymupdf_combined_fs(element_data, elements)
    stable_count = element_data.get("target_instance_count")
    pymupdf_count = drawing_match.get("pymupdf_target_count")
    unmatched_element_ids = list(drawing_match.get("unmatched_element_ids") or [])
    unmatched_pymupdf_drawings = list(drawing_match.get("unmatched_pymupdf_drawings") or [])
    count_mismatch = pymupdf_count != stable_count
    unmatched = bool(unmatched_element_ids or unmatched_pymupdf_drawings)
    drawing_diagnostics = {
        "stable_target_instance_count": stable_count,
        "pymupdf_target_count": pymupdf_count,
        "matched_instance_count": drawing_match.get("matched_instance_count"),
        "count_mismatch": count_mismatch,
        "unmatched_element_ids": unmatched_element_ids,
        "unmatched_pymupdf_drawings": unmatched_pymupdf_drawings,
        "combined_fs_reconciled": bool(combined_fs),
        "combined_fs_reconciliation": combined_fs or [],
    }
    if combined_fs:
        reassigned = sum(len(item.get("reassigned_matches", [])) for item in combined_fs)
        warnings.append(
            f"reconciled {len(combined_fs)} PyMuPDF fs drawings with exact stable f+s path pairs"
            + (f" and repaired {reassigned} displaced greedy match" if reassigned else "")
        )
    else:
        drawing_issues: list[str] = []
        if count_mismatch:
            drawing_issues.append(
                f"content-stream target instance count {stable_count} differs from "
                f"PyMuPDF target count {pymupdf_count}"
            )
        if unmatched:
            drawing_issues.append("stable stream elements do not map one-to-one to every PyMuPDF f/s/fs drawing")
        destination = errors if enforce_pymupdf_drawing_match else warnings
        qualifier = "" if enforce_pymupdf_drawing_match else " (diagnostic only; strict drawing-match enforcement is disabled)"
        destination.extend(f"{message}{qualifier}" for message in drawing_issues)
    shape_summary = _output_summary(case_dir / "shape_only.pdf")
    formula_summary = _output_summary(case_dir / "formula_only.pdf")
    source_content = document_data["source_content"]
    for key in ("native_text_chars", "visible_image_blocks"):
        if shape_summary["content"][key] != source_content[key]:
            message = f"shape_only did not preserve source {key}"
            if passthrough_errors_are_warnings:
                warnings.append(f"{message} (downstream restores this content from input.pdf)")
            else:
                errors.append(message)
    if formula_summary["content"]["native_text_chars"]:
        errors.append("formula_only still contains native text")
    if formula_summary["content"]["visible_image_blocks"]:
        errors.append("formula_only still contains visible raster images")
    if shape_summary["page_count"] != 1 or formula_summary["page_count"] != 1:
        errors.append("outputs must remain single-page PDFs")
    source_rect = document_data["page"]["rect"]
    if any(abs(a - b) > 1e-5 for a, b in zip(shape_summary["page_rect"], source_rect)):
        errors.append("shape_only page geometry differs from source")
    if any(abs(a - b) > 1e-5 for a, b in zip(formula_summary["page_rect"], source_rect)):
        errors.append("formula_only page geometry differs from source")
    if shape_summary["target_path_count"] != len(shape):
        warnings.append(f"shape_only parser sees {shape_summary['target_path_count']} target paths; expected {len(shape)} (shared/compound streams may explain a mismatch)")
    if formula_summary["target_path_count"] != len(formula):
        warnings.append(f"formula_only parser sees {formula_summary['target_path_count']} target paths; expected {len(formula)} (shared/compound streams may explain a mismatch)")
    if state["status"] != "complete":
        errors.append("Codex critic has not reached two clean no-change rounds")
    report = {
        "format": "pdf-shape-extraction-validation-v1",
        "created_at": now_iso(),
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "enforcement": {
            "enforce_pymupdf_drawing_match": bool(enforce_pymupdf_drawing_match),
            "passthrough_errors_are_warnings": bool(passthrough_errors_are_warnings),
        },
        "drawing_diagnostics": drawing_diagnostics,
        "status": state["status"],
        "round": state["round"],
        "revision": state["revision"],
        "counts": {"target": len(target), "shape": len(shape), "formula": len(formula), "unreviewed": len(state["unreviewed_ids"])},
        "shape_only": shape_summary,
        "formula_only": formula_summary,
        "build_manifest": build,
    }
    write_json(case_dir / "validation.json", report)
    return report


def status_case(case_dir: Path) -> dict[str, Any]:
    state = read_json(case_dir / "selection_state.json")
    return {
        "case": str(case_dir.resolve()),
        "status": state["status"],
        "round": state["round"],
        "revision": state["revision"],
        "shape": len(state["shape_ids"]),
        "formula_confirmed": len(state["formula_confirmed_ids"]),
        "unreviewed": len(state["unreviewed_ids"]),
        "unresolved": len(state["unresolved"]),
        "clean_review_streak": state["clean_review_streak"],
        "changed_ids": state["changed_ids"],
        "outputs_exist": {name: (case_dir / name).is_file() for name in ("shape_only.pdf", "formula_only.pdf", "formula_review.pdf")},
    }
