#!/usr/bin/env python3
"""Replace recognized filled arrows with native PowerPoint connectors.

Text and unrecognized freeforms are intentionally omitted. Source images are
passed through as image objects without resampling or semantic processing.

中文模块概述：
本模块把已识别出的箭头图形替换为 PowerPoint 的“原生”对象，从而在导出的 PPT
中获得可编辑的连接线/形状，而非一堆离散矢量路径。主要处理三类箭头：
  1. 复合填充箭头（一个由“四边形箭杆 + 三角形箭头”组成的填充多边形），
     依据 arrow_mode 转成原生直线连接符（connector）或原生右箭头形状
     （RIGHT_ARROW 预设，带箭杆/箭头比例调节）。
  2. 分离式隐形箭头（stealth）：一根独立直线 + 一个独立的凹四边形箭头，
     通过颜色、z 序、端点接触距离配对，合成带 end_arrow 标记的连接符。
  3. 分离式三角箭头：一根直线 + 相邻的空心/实心三角形箭头，按颜色、接触距离、
     方向对齐度配对合成。
文本被有意省略，源图像原样透传（不重采样、不做语义处理）。
输出为改写后的场景 JSON 以及一份统计报告 report。

涉及的图形学概念：方向向量（沿箭头轴）、法向量、点在轴/法向上的投影
（point @ unit / point @ normal）、三角形顶点/底边判定、四边形凹角（叉积符号）
判定隐形箭头的“缺口(notch)/尖端(tip)”、以及以角度表示的箭头朝向。
"""

from __future__ import annotations

import argparse
import json
import math
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from ..recovery import pdf_shape_harness as harness


def _write_json(path: Path, payload: Any) -> None:
    """把 payload 以 UTF-8、缩进 2 的 JSON 写入 path（自动创建父目录）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _arrow_geometry(
    node: Mapping[str, Any],
    label: Mapping[str, Any],
) -> dict[str, Any]:
    """从复合填充箭头的几何中解析出规范化的箭头参数。

    输入 node 为矢量节点，label 为其识别标签。函数把箭头拆解为“四边形箭杆”
    与“三角形箭头”两个子路径，计算箭头轴向（从箭杆中心指向尖端 tip）、法向、
    箭杆宽度、箭头宽/长以及朝向角度。
    返回字典含：start(尾端)、end(尖端)、shaft_width_pt(箭杆宽)、
    source_head_width_pt / source_head_length_pt(箭头宽/长)、angle_deg(朝向角)。
    """
    # 把节点几何归一化为若干子路径，并对每个子路径取顶点摘要。
    summaries = [
        harness._subpath_summary(item)
        for item in harness._normalized_subpaths_from_graph_geometry(
            node.get("geometry", [])
        )
    ]
    # 尝试把每个子路径拟合为直线段折线，得到其角点序列。
    linear = [
        (summary, harness._linear_vertices(summary))
        for summary in summaries
    ]
    # 箭杆：4 个顶点的四边形。
    shaft_candidates = [
        (summary, vertices)
        for summary, vertices in linear
        if vertices is not None and len(vertices) == 4
    ]
    # 箭头：3 个顶点的三角形。
    head_candidates = [
        (summary, vertices)
        for summary, vertices in linear
        if vertices is not None and len(vertices) == 3
    ]
    if len(shaft_candidates) != 1 or len(head_candidates) != 1:
        # 必须恰好一个四边形箭杆 + 一个三角形箭头，否则视为无法处理。
        raise ValueError(
            f"{node.get('id')}: expected one quadrilateral shaft and one triangle head"
        )

    shaft = np.asarray(shaft_candidates[0][1], dtype=float)  # 箭杆四角
    head = np.asarray(head_candidates[0][1], dtype=float)  # 箭头三角
    evidence = label.get("compound_recognition", {}).get("evidence", {})
    tip = np.asarray(evidence.get("tip_page"), dtype=float)  # 优先用识别证据里的尖端坐标
    if tip.shape != (2,):
        # 无有效尖端证据时，取三角形中离箭杆中心最远的顶点作为尖端。
        shaft_center = np.mean(shaft, axis=0)
        tip = head[int(np.argmax(np.linalg.norm(head - shaft_center, axis=1)))]

    shaft_center = np.mean(shaft, axis=0)  # 箭杆几何中心
    axis = tip - shaft_center  # 轴向向量：由箭杆中心指向尖端
    length = float(np.linalg.norm(axis))
    if length <= 1e-9:
        raise ValueError(f"{node.get('id')}: degenerate arrow axis")  # 轴向退化
    unit = axis / length  # 单位轴向
    normal = np.asarray([-unit[1], unit[0]])  # 法向量（轴向逆时针旋转 90°）
    axial = shaft @ unit  # 箭杆各角在轴向上的投影
    lateral = shaft @ normal  # 箭杆各角在法向上的投影
    tail_level = float(np.min(axial))  # 尾端所在的轴向位置（投影最小处）
    tail_indices = np.argsort(axial)[:2]  # 轴向投影最小的两个角即尾端两点
    tail = np.mean(shaft[tail_indices], axis=0)
    # Force the tail onto the shaft centerline while retaining its axial level.
    # 把尾端强制拉到箭杆中心线上，同时保留其轴向位置：
    center_lateral = float(np.mean(lateral))  # 箭杆法向投影的中心
    tail = unit * tail_level + normal * center_lateral  # 由轴向位置与中心法向位置重建尾端点
    shaft_width = float(np.max(lateral) - np.min(lateral))  # 箭杆宽度（法向跨度）

    head_axial = head @ unit  # 三角箭头各顶点的轴向投影
    head_lateral = head @ normal  # 三角箭头各顶点的法向投影
    head_base = float(np.min(head_axial))  # 箭头底边所在轴向位置
    head_length = float(np.max(head_axial) - head_base)  # 箭头长度（沿轴向）
    head_width = float(np.max(head_lateral) - np.min(head_lateral))  # 箭头宽度（沿法向）
    return {
        "start": [round(float(tail[0]), 6), round(float(tail[1]), 6)],
        "end": [round(float(tip[0]), 6), round(float(tip[1]), 6)],
        "shaft_width_pt": round(shaft_width, 6),
        "source_head_width_pt": round(head_width, 6),
        "source_head_length_pt": round(head_length, 6),
        "angle_deg": round(
            math.degrees(math.atan2(float(unit[1]), float(unit[0]))), 6  # 由单位轴向求朝向角
        ),
    }


def _hex_distance(first: str, second: str) -> float:
    """计算两个 #RRGGBB 十六进制颜色在归一化 RGB 空间中的欧氏距离。"""
    def values(raw: str) -> np.ndarray:
        text = str(raw or "#000000").lstrip("#")
        if len(text) != 6:
            return np.zeros(3, dtype=float)  # 非法颜色按黑色处理
        # 拆出 R、G、B 两位十六进制并归一化到 0~1。
        return np.asarray([int(text[index : index + 2], 16) for index in (0, 2, 4)]) / 255

    return float(np.linalg.norm(values(first) - values(second)))


def _stealth_head_geometry(obj: Mapping[str, Any]) -> dict[str, Any] | None:
    """从一个四边形对象中判定它是否为“隐形(stealth)箭头”并求其尖端/缺口。

    隐形箭头是一个带单一凹角的四边形（形似燕尾箭头）。方法：遍历四个顶点，
    用相邻边的叉积符号判断该顶点是凸是凹；若恰有一个凹角(notch)，则其对角
    顶点即为尖端(tip)。不满足则返回 None。
    """
    vertices = obj.get("geometry", {}).get("vertices_page")
    if not isinstance(vertices, Sequence) or len(vertices) != 4:
        return None  # 不是四边形，直接排除
    points = np.asarray(vertices, dtype=float)
    crosses: list[float] = []
    for index in range(4):
        previous = points[(index - 1) % 4]
        current = points[index]
        following = points[(index + 1) % 4]
        first = current - previous  # 入边向量
        second = following - current  # 出边向量
        crosses.append(float(first[0] * second[1] - first[1] * second[0]))  # 二维叉积（转向方向）
    # 叉积符号：>0 一种转向，<0 相反转向，≈0 视为共线。
    signs = [1 if value > 1e-9 else -1 if value < -1e-9 else 0 for value in crosses]
    nonzero = [value for value in signs if value]
    if len(nonzero) != 4:
        return None  # 存在共线顶点，形状不规范
    majority = 1 if sum(nonzero) > 0 else -1  # 多数转向方向即“凸”方向
    concave = [index for index, value in enumerate(signs) if value != majority]  # 与多数相反者为凹角
    if len(concave) != 1:
        return None  # 必须恰好一个凹角
    notch_index = concave[0]  # 缺口顶点
    tip_index = (notch_index + 2) % 4  # 缺口的对角顶点即尖端
    return {
        "tip": [round(float(value), 6) for value in points[tip_index]],
        "notch": [round(float(value), 6) for value in points[notch_index]],
        "bbox": deepcopy(obj.get("bbox", [0, 0, 0, 0])),
    }


def _detect_separate_stealth_arrows(
    source_objects: Mapping[str, Mapping[str, Any]],
    labels: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """把独立直线与独立“隐形四边形箭头”配对，识别出分离式隐形箭头。

    返回 {line_id: {head_id, tip, notch, bbox}}。配对依据：颜色相近、z 序接近、
    直线端点与箭头中心足够近，最后按打分贪心地做一一匹配。
    """
    # 候选箭杆：只含两个端点的连接符（即直线段）。
    lines = [
        item
        for item in source_objects.values()
        if item.get("type") == "connector"
        and len(item.get("points", [])) == 2
    ]
    proposals: list[tuple[float, str, str, dict[str, Any]]] = []
    for head_id, label in labels.items():
        if label.get("ppt_native_label") != "polygon":
            continue  # 只考虑被标为多边形的对象
        head = source_objects.get(head_id)
        if head is None:
            continue
        geometry = _stealth_head_geometry(head)
        if geometry is None:
            continue  # 不是合格的隐形箭头四边形
        fill_color = str(head.get("style", {}).get("fill", "#000000"))
        head_center = np.mean(np.asarray(head["geometry"]["vertices_page"], dtype=float), axis=0)  # 箭头中心
        head_diagonal = math.hypot(
            geometry["bbox"][2] - geometry["bbox"][0],
            geometry["bbox"][3] - geometry["bbox"][1],
        )  # 箭头包围盒对角线长度（用作接触距离尺度）
        for line in lines:
            z_distance = abs(float(line.get("z", 0)) - float(head.get("z", 0)))  # z 序差
            if z_distance > 2:
                continue  # 绘制顺序相差太远，不太可能属于同一箭头
            line_color = str(line.get("style", {}).get("color", "#000000"))
            if _hex_distance(fill_color, line_color) > 0.03:
                continue  # 颜色差异过大
            endpoints = np.asarray(line["points"], dtype=float)
            endpoint_distances = np.linalg.norm(endpoints - head_center, axis=1)
            contact = float(np.min(endpoint_distances))  # 直线离箭头中心最近的端点距离
            if contact > max(2.0, 1.2 * head_diagonal):
                continue  # 端点离箭头太远，视为不相连
            score = 10.0 * z_distance + contact  # 打分：z 序差为主，接触距离为辅（越小越好）
            proposals.append((score, str(line["id"]), head_id, geometry))

    # 按分数从小到大贪心匹配，保证每条线/每个箭头至多用一次。
    pairs: dict[str, dict[str, Any]] = {}
    used_lines: set[str] = set()
    used_heads: set[str] = set()
    for _, line_id, head_id, geometry in sorted(proposals):
        if line_id in used_lines or head_id in used_heads:
            continue
        pairs[line_id] = {"head_id": head_id, **geometry}
        used_lines.add(line_id)
        used_heads.add(head_id)
    return pairs


def _detect_separate_triangle_arrows(
    source_objects: Mapping[str, Mapping[str, Any]],
    labels: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Pair a PDF line shaft with an adjacent open or filled triangle head.

    把一根 PDF 直线箭杆与相邻的空心或实心三角形箭头配对。配对依据：颜色相近、
    z 序接近、直线端点与三角形底边接触、以及箭杆方向与箭头方向的对齐度。
    返回 {line_id: {head_id, tip, notch, bbox, marker_type}}，其中 marker_type
    为 "arrow"（空心三角，开口箭头）或 "triangle"（实心三角）。
    """
    # 候选箭杆：两端点的连接符（直线段）。
    lines = [
        item
        for item in source_objects.values()
        if item.get("type") == "connector" and len(item.get("points", [])) == 2
    ]
    proposals: list[tuple[float, str, str, dict[str, Any]]] = []
    for head_id, label in labels.items():
        if label.get("ppt_native_label") != "triangle":
            continue  # 只考虑被标为三角形的对象
        head = source_objects.get(head_id)
        if head is None:
            continue
        vertices = head.get("geometry", {}).get("vertices_page")
        if not isinstance(vertices, Sequence) or len(vertices) != 3:
            continue  # 必须是三顶点三角形
        points = np.asarray(vertices, dtype=float)
        head_style = head.get("style", {})
        fill_color = str(head_style.get("fill", "none"))
        fill_alpha = float(head_style.get("fill_alpha", 1.0))
        is_open = fill_color.lower() == "none" or fill_alpha <= 0.001  # 无填充/全透明即空心箭头
        head_color = str(
            head_style.get("line", {}).get("color", "#000000")  # 空心时取描边色
            if is_open
            else fill_color  # 实心时取填充色
        )
        head_center = np.mean(points, axis=0)  # 三角形质心
        head_box = deepcopy(head.get("bbox", label.get("bbox", [0, 0, 0, 0])))
        head_diagonal = math.hypot(
            float(head_box[2]) - float(head_box[0]),
            float(head_box[3]) - float(head_box[1]),
        )  # 箭头包围盒对角线（接触距离尺度）
        for line in lines:
            z_distance = abs(float(line.get("z", 0)) - float(head.get("z", 0)))  # z 序差
            if z_distance > 2:
                continue
            line_color = str(line.get("style", {}).get("color", "#000000"))
            if _hex_distance(head_color, line_color) > 0.03:
                continue  # 颜色差异过大
            endpoints = np.asarray(line["points"], dtype=float)
            near_index = int(np.argmin(np.linalg.norm(endpoints - head_center, axis=1)))  # 离箭头较近的直线端点
            far_index = 1 - near_index  # 另一端（尾端）
            near = endpoints[near_index]
            distances = np.linalg.norm(points - near, axis=1)
            tip_index = int(np.argmax(distances))  # 三角形中离直线近端最远的顶点=尖端
            base = np.mean(np.delete(points, tip_index, axis=0), axis=0)  # 其余两顶点的中点=底边中点
            contact = float(np.linalg.norm(near - base))  # 直线近端到底边中点的接触距离
            if contact > max(1.5, 0.8 * head_diagonal):
                continue  # 接触太远，视为不相连
            shaft_direction = base - endpoints[far_index]  # 箭杆方向：尾端指向底边
            head_direction = points[tip_index] - base  # 箭头方向：底边指向尖端
            denominator = float(
                np.linalg.norm(shaft_direction) * np.linalg.norm(head_direction)
            )
            if denominator <= 1e-9:
                continue
            alignment = float(np.dot(shaft_direction, head_direction) / denominator)  # 两方向夹角余弦
            if alignment < 0.4:
                continue  # 方向不够一致（约夹角>66°）则不配对
            geometry = {
                "tip": [round(float(value), 6) for value in points[tip_index]],
                "notch": [round(float(value), 6) for value in base],  # 底边中点作为“缺口”/连接点
                "bbox": head_box,
                "marker_type": "arrow" if is_open else "triangle",  # 空心=开口箭头，实心=三角
            }
            score = 10.0 * z_distance + contact + (1.0 - alignment)  # 打分：z序、接触、方向对齐综合
            proposals.append((score, str(line["id"]), head_id, geometry))

    # 贪心一一匹配。
    pairs: dict[str, dict[str, Any]] = {}
    used_lines: set[str] = set()
    used_heads: set[str] = set()
    for _, line_id, head_id, geometry in sorted(proposals):
        if line_id in used_lines or head_id in used_heads:
            continue
        pairs[line_id] = {"head_id": head_id, **geometry}
        used_lines.add(line_id)
        used_heads.add(head_id)
    return pairs


def build_scene(
    scene: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    head_width: str,
    head_length: str,
    line_scale: float,
    arrow_mode: str,
    block_head_adjustment: str,
    freeform_policy: str,
    omit_ids: set[str],
    separate_arrow_policy: str,
    separate_head_width: str,
    separate_head_length: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把输入场景改写为“原生箭头”场景，并生成统计报告。

    关键参数：
        scene: 分类后的场景（含 objects 等）。
        manifest: 形状清单（含 visual_vectors 与 native_labels 识别结果）。
        head_width/head_length: 箭头头部宽/长档位（sm/med/lg）。
        line_scale: 连接符线宽缩放系数。
        arrow_mode: "connector" 转直线连接符，"block" 转 RIGHT_ARROW 形状。
        block_head_adjustment: block 模式下第二个调节量的取法（start_ratio/head_ratio）。
        freeform_policy: 自由曲线保留/省略策略。
        omit_ids: 显式省略的对象 id 集合。
        separate_arrow_policy: 分离式箭头检测策略（auto/preserve）。
        separate_head_width/length: 分离式箭头头部尺寸档位。
    返回 (result, report)：改写后的场景与统计报告。
    """
    source_objects = {
        str(item["id"]): item for item in scene.get("objects", [])
    }
    vector_nodes = {
        str(item["id"]): item for item in manifest.get("visual_vectors", [])
    }
    # 复合填充箭头标签：native_label 为 connector_arrow 的项。
    arrow_labels = {
        str(item["visual_id"]): item
        for item in manifest.get("native_labels", [])
        if item.get("ppt_native_label") == "connector_arrow"
    }
    all_labels = {
        str(item["visual_id"]): item for item in manifest.get("native_labels", [])
    }
    # 分离式箭头（直线 + 独立箭头）配对结果；仅在 auto 策略下检测。
    separate_pairs: dict[str, dict[str, Any]] = {}
    if separate_arrow_policy == "auto":
        separate_pairs.update(
            _detect_separate_stealth_arrows(source_objects, all_labels)  # 隐形箭头
        )
        for line_id, pair in _detect_separate_triangle_arrows(
            source_objects, all_labels  # 三角箭头
        ).items():
            separate_pairs.setdefault(line_id, pair)  # 隐形箭头优先，不覆盖已配对的直线
    separate_head_ids = {item["head_id"] for item in separate_pairs.values()}  # 已被吸收的箭头 id
    output_objects: list[dict[str, Any]] = []
    arrow_metrics: list[dict[str, Any]] = []
    omitted: list[dict[str, str]] = []

    for object_id, source in source_objects.items():
        object_type = str(source.get("type", ""))
        if object_id in omit_ids:
            omitted.append({"id": object_id, "reason": "explicitly_omitted"})  # 用户显式省略
        elif object_id in separate_head_ids:
            # 该对象是分离式箭头的“头”，已被并入连接符的箭头端，故此处省略。
            omitted.append(
                {"id": object_id, "reason": "absorbed_into_native_connector_arrowhead"}
            )
        elif object_id in separate_pairs:
            # 该对象是分离式箭头的“杆”（直线）：改写为带 end_arrow 的原生连接符。
            pair = separate_pairs[object_id]
            points = np.asarray(source.get("points", []), dtype=float)
            notch = np.asarray(pair["notch"], dtype=float)
            near_index = int(np.argmin(np.linalg.norm(points - notch, axis=1)))  # 靠近箭头的端点
            far_index = 1 - near_index  # 远端（作为连接符起点）
            replacement = deepcopy(source)
            replacement["points"] = [
                [round(float(value), 6) for value in points[far_index]],  # 起点=直线远端
                deepcopy(pair["tip"]),  # 终点=箭头尖端
            ]
            replacement.setdefault("style", {})["end_arrow"] = {
                "type": pair.get("marker_type", "stealth"),  # 箭头头型
                "width": separate_head_width,
                "length": separate_head_length,
            }
            replacement["export_policy"] = "native_connector"
            replacement["provenance"] = {
                "replacement": "separate_line_and_head_to_native_connector",
                "source_head_id": pair["head_id"],
                "source_notch": pair["notch"],
                "source_tip": pair["tip"],
                "native_marker_type": pair.get("marker_type", "stealth"),
            }
            output_objects.append(replacement)
        elif object_id in arrow_labels:
            # 复合填充箭头：按 arrow_mode 转连接符或 RIGHT_ARROW 形状。
            node = vector_nodes[object_id]
            geometry = _arrow_geometry(node, arrow_labels[object_id])  # 解析箭头几何
            source_style = source.get("style", {})
            fill_color = source_style.get("fill", "#000000")
            if arrow_mode == "connector":
                # 连接符模式：起止点即箭杆尾端到尖端，末端加三角箭头。
                replacement = {
                    "id": object_id,
                    "type": "connector",
                    "space": "page",
                    "bbox": deepcopy(source.get("bbox", node["bbox"])),
                    "z": source.get("z", node["z"]),
                    "points": [geometry["start"], geometry["end"]],
                    "connector_type": "STRAIGHT",
                    "bind": False,
                    "style": {
                        "color": fill_color,
                        "width_pt": round(
                            geometry["shaft_width_pt"] * line_scale, 6  # 线宽=箭杆宽×缩放
                        ),
                        "dash": "solid",
                        "end_arrow": {
                            "type": "triangle",
                            "width": head_width,
                            "length": head_length,
                        },
                    },
                    "source_atom_ids": deepcopy(source.get("source_atom_ids", [])),
                    "canonical_kind": "connector",
                    "export_policy": "native_connector",
                    "provenance": {
                        "replacement": "compound_filled_arrow_to_native_connector",
                        "exact_source_geometry": deepcopy(source.get("geometry")),
                    },
                }
            else:
                # block 模式：转为 PPT 原生 RIGHT_ARROW 形状，用 adjustments 调节箭杆/箭头比例。
                start = np.asarray(geometry["start"], dtype=float)
                end = np.asarray(geometry["end"], dtype=float)
                center = (start + end) / 2  # 箭头中心
                arrow_length = float(np.linalg.norm(end - start))  # 箭头总长
                arrow_height = geometry["source_head_width_pt"]  # 形状高度取箭头宽
                shaft_ratio = geometry["shaft_width_pt"] / max(arrow_height, 1e-9)  # 箭杆厚度占比
                head_ratio = geometry["source_head_length_pt"] / max(arrow_length, 1e-9)  # 箭头长度占比
                second_adjustment = (
                    1.0 - head_ratio  # start_ratio：以“箭杆起点比例”表达
                    if block_head_adjustment == "start_ratio"
                    else head_ratio  # head_ratio：直接用箭头长度比例
                )
                replacement = {
                    "id": object_id,
                    "type": "preset_shape",
                    "space": "page",
                    "bbox": [
                        round(float(center[0] - arrow_length / 2), 6),  # 以中心与长/高构造水平放置的包围盒
                        round(float(center[1] - arrow_height / 2), 6),
                        round(float(center[0] + arrow_length / 2), 6),
                        round(float(center[1] + arrow_height / 2), 6),
                    ],
                    "z": source.get("z", node["z"]),
                    "preset": "RIGHT_ARROW",
                    "adjustments": [
                        round(float(shaft_ratio), 6),
                        round(float(second_adjustment), 6),
                    ],
                    "style": {
                        "fill": fill_color,
                        "fill_alpha": 1.0,
                        "line": {"color": "none", "width_pt": 0.0},
                        "rotation": geometry["angle_deg"],  # 用朝向角旋转到实际方向
                    },
                    "source_atom_ids": deepcopy(source.get("source_atom_ids", [])),
                    "canonical_kind": "shape",
                    "export_policy": "native_preset",
                    "provenance": {
                        "replacement": "compound_filled_arrow_to_native_right_arrow",
                        "source_head_ratio": round(head_ratio, 6),
                        "source_shaft_ratio": round(shaft_ratio, 6),
                        "block_head_adjustment": block_head_adjustment,
                        "exact_source_geometry": deepcopy(source.get("geometry")),
                    },
                }
            output_objects.append(replacement)
            arrow_metrics.append({"id": object_id, **geometry})
        elif object_type in {"preset_shape", "image", "connector"}:
            output_objects.append(deepcopy(source))  # 这三类原样透传
        elif object_type == "freeform" and freeform_policy == "preserve":
            output_objects.append(deepcopy(source))  # 保留策略下透传自由曲线
        elif object_type == "text":
            omitted.append({"id": object_id, "reason": "text_deferred_by_user"})  # 文本一律省略
        else:
            omitted.append(
                {"id": object_id, "reason": f"complex_or_unsupported_{object_type}"}  # 其余复杂/不支持类型
            )

    output_objects.sort(key=lambda item: (float(item.get("z", 0)), str(item["id"])))  # 按 z 序稳定排序
    result = deepcopy(scene)
    result["objects"] = output_objects
    result["groups"] = []  # 清空分组/关系，输出扁平的原生对象集合
    result["relations"] = []
    result.setdefault("provenance", {})["native_arrow_conversion"] = {
        "arrow_mode": arrow_mode,
        "head_width": head_width,
        "head_length": head_length,
        "line_scale": line_scale,
        "block_head_adjustment": block_head_adjustment,
        "text_policy": "omit",
        "complex_freeform_policy": freeform_policy,
        "freeform_policy": freeform_policy,
        "explicitly_omitted_ids": sorted(omit_ids),
        "separate_arrow_policy": separate_arrow_policy,
        "separate_head_width": separate_head_width,
        "separate_head_length": separate_head_length,
        "image_policy": "pass_through_native_image",
    }
    # 汇总各类对象计数与样式参数，生成统计报告。
    report = {
        "schema_version": 1,
        "native_arrow_count": len(arrow_metrics),
        "native_separate_stealth_arrow_count": sum(
            item.get("marker_type", "stealth") == "stealth"
            for item in separate_pairs.values()
        ),
        "native_separate_open_arrow_count": sum(
            item.get("marker_type") == "arrow" for item in separate_pairs.values()
        ),
        "native_separate_triangle_arrow_count": sum(
            item.get("marker_type") == "triangle" for item in separate_pairs.values()
        ),
        "image_count": sum(item.get("type") == "image" for item in output_objects),
        "preset_shape_count": sum(
            item.get("type") == "preset_shape" for item in output_objects
        ),
        "text_count": sum(item.get("type") == "text" for item in output_objects),
        "other_freeform_count": sum(
            item.get("type") == "freeform" for item in output_objects
        ),
        "native_connector_or_line_count": sum(
            item.get("type") == "connector" for item in output_objects
        ),
        "arrow_style": {
            "arrow_mode": arrow_mode,
            "head_width": head_width,
            "head_length": head_length,
            "line_scale": line_scale,
            "block_head_adjustment": block_head_adjustment,
        },
        "separate_arrow_style": {
            "policy": separate_arrow_policy,
            "head_width": separate_head_width,
            "head_length": separate_head_length,
        },
        "arrow_geometry": arrow_metrics,
        "omitted_objects": omitted,
    }
    return result, report


def main() -> int:
    """命令行入口：读取 run_dir 下的场景与形状清单，改写并写出原生箭头场景与报告。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)  # 输入运行目录
    parser.add_argument("output_scene", type=Path)  # 输出场景路径
    parser.add_argument("--head-width", choices=("sm", "med", "lg"), default="lg")
    parser.add_argument("--head-length", choices=("sm", "med", "lg"), default="lg")
    parser.add_argument("--line-scale", type=float, default=1.0)
    parser.add_argument(
        "--arrow-mode",
        choices=("connector", "block"),  # connector：直线连接符；block：RIGHT_ARROW 形状
        default="connector",
    )
    parser.add_argument(
        "--block-head-adjustment",
        choices=("start_ratio", "head_ratio"),
        default="start_ratio",
    )
    parser.add_argument(
        "--freeform-policy",
        choices=("omit", "preserve"),
        default="omit",
    )
    parser.add_argument(
        "--omit-id",
        action="append",
        default=[],
        help="Object id to omit explicitly; may be repeated",
    )
    parser.add_argument(
        "--separate-arrow-policy",
        choices=("preserve", "auto"),
        default="preserve",
    )
    parser.add_argument(
        "--separate-head-width",
        choices=("sm", "med", "lg"),
        default="sm",
    )
    parser.add_argument(
        "--separate-head-length",
        choices=("sm", "med", "lg"),
        default="sm",
    )
    args = parser.parse_args()

    run_dir = args.run_dir.resolve()
    # 读取分类场景与形状清单。
    scene = json.loads((run_dir / "classified_scene.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / "shape_manifest.json").read_text(encoding="utf-8"))
    result, report = build_scene(
        scene,
        manifest,
        head_width=args.head_width,
        head_length=args.head_length,
        line_scale=args.line_scale,
        arrow_mode=args.arrow_mode,
        block_head_adjustment=args.block_head_adjustment,
        freeform_policy=args.freeform_policy,
        omit_ids=set(args.omit_id),
        separate_arrow_policy=args.separate_arrow_policy,
        separate_head_width=args.separate_head_width,
        separate_head_length=args.separate_head_length,
    )
    output_scene = args.output_scene.resolve()
    _write_json(output_scene, result)  # 写出改写后的场景
    _write_json(output_scene.with_suffix(".report.json"), report)  # 写出统计报告
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
