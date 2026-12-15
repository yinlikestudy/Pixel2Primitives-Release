"""Repair nonzero compound fills that DrawingML renders as even-odd holes.

中文模块概述：
本模块修复“复合填充”(compound fill，即一个图形含多个子路径)在填充规则上的
不一致问题。

图形学背景：
- 填充规则有两种：非零环绕(nonzero)与奇偶(even-odd)。对于同一组重叠子路径，
  两种规则可能给出不同的“内部/外部”判定。
- PDF 原始图形使用 nonzero 规则；但 DrawingML(PPT) 对含多个子路径的单一 path
  往往按 even-odd 渲染——于是本应实心的重叠区域会被错误地挖成“洞”。
- 关键概念“环绕方向/绕向”(winding)：由子路径顶点的有符号面积(signed area)符号
  决定（正=逆时针 CCW，负=顺时针 CW）。同向(same-winding)子路径若在 nonzero 下
  重叠，其重叠区应为实心；用几何并集(union)把它们合并成一个环，即可让 even-odd
  渲染出正确的实心结果。

修复策略（仅处理不透明、纯填充无描边的 freeform）：
1. 若存在无效/退化子多边形但整体同向且不透明：改用“分离的多条 a:path”模式，
   让每个子路径各自成路径，规避 even-odd 挖洞。
2. 否则用并查集(union-find)把相互重叠的同向子路径归组，对每组做多边形并集，
   得到外环+内环(孔洞)的合并几何，重写为新的绘制命令。
3. 若同向组与反向(opposite-winding)子路径存在相交等不安全情形，则跳过不修复。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping, Sequence

from shapely.geometry import Polygon
from shapely.errors import GEOSException
from shapely.ops import unary_union


def _split_linear_subpaths(commands: Sequence[Mapping[str, Any]]) -> list[list[list[float]]] | None:
    """把绘制命令拆分为若干闭合的折线子路径（仅支持 M/L/Z 的直线路径）。

    每个子路径以 M(移动到起点) 开始、若干 L(直线到) 延伸、以 Z(闭合) 结束。
    出现曲线等其它命令、子路径未闭合、或顶点少于 3 个时返回 None（放弃修复）。
    返回：子路径列表，每个子路径为 [[x,y], ...] 顶点序列。
    """
    subpaths: list[list[list[float]]] = []
    current: list[list[float]] = []
    for command in commands:
        op = str(command.get("op", "")).upper()
        points = command.get("points", [])
        if op == "M":
            if current:  # 上一个子路径尚未闭合就又开始新的，视为不支持
                return None
            current = [[float(value) for value in points[0]]]
        elif op == "L":
            current.append([float(value) for value in points[0]])
        elif op == "Z":
            if len(current) < 3:  # 少于 3 点无法构成多边形
                return None
            subpaths.append(current)
            current = []
        else:  # 含曲线等非直线命令，不处理
            return None
    return subpaths if subpaths and not current else None  # 必须全部闭合


def _signed_area(points: Sequence[Sequence[float]]) -> float:
    """用鞋带公式(shoelace) 计算多边形有符号面积。

    符号表示绕向：正为逆时针(CCW)，负为顺时针(CW)；绝对值为面积。
    """
    return 0.5 * sum(
        float(points[index][0]) * float(points[(index + 1) % len(points)][1])
        - float(points[(index + 1) % len(points)][0]) * float(points[index][1])
        for index in range(len(points))
    )


def _commands_from_ring(points: Sequence[Sequence[float]]) -> list[dict[str, Any]]:
    """把一个环(顶点序列) 转回 M/L.../Z 绘制命令列表。"""
    coordinates = [[float(x), float(y)] for x, y in points]
    return [
        {"op": "M", "points": [coordinates[0]]},  # 起点
        *({"op": "L", "points": [point]} for point in coordinates[1:]),  # 其余点连线
        {"op": "Z", "points": []},  # 闭合
    ]


def _commands_from_geometry(geometry: Any) -> list[dict[str, Any]]:
    """把 shapely 几何(Polygon 或 MultiPolygon) 转为绘制命令。

    每个多边形先输出外环(exterior)，再输出各内环(interior，即孔洞)。
    coords 末点与首点重复，故用 [:-1] 去掉重复的闭合点。
    """
    polygons = [geometry] if geometry.geom_type == "Polygon" else list(geometry.geoms)
    commands: list[dict[str, Any]] = []
    for polygon in polygons:
        commands.extend(_commands_from_ring(list(polygon.exterior.coords)[:-1]))  # 外环
        for interior in polygon.interiors:
            commands.extend(_commands_from_ring(list(interior.coords)[:-1]))  # 孔洞
    return commands


def _exact_commands(commands: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """把内部命令格式(points 列表) 转成精确路径的紧凑格式(单点 p)。"""
    output: list[dict[str, Any]] = []
    for command in commands:
        op = str(command["op"]).upper()
        if op == "Z":
            output.append({"op": "Z"})
        else:
            output.append({"op": op, "p": list(command["points"][0])})
    return output


def repair_nonzero_compound_overlaps(
    scene: Mapping[str, Any], *, overlap_epsilon: float = 1e-8
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalize opaque nonzero compound fills for DrawingML rendering.

    中文说明：把不透明的 nonzero 复合填充规范化，使其在 DrawingML(even-odd)
    下正确渲染。返回 (修复后的场景副本, 报告字典)。
    overlap_epsilon 为面积/重叠判定的容差阈值。
    """

    result = deepcopy(scene)  # 深拷贝，避免修改传入场景
    records: list[dict[str, Any]] = []   # 已修复对象记录
    skipped: list[dict[str, Any]] = []   # 因不安全/无效被跳过的对象记录
    for obj in result.get("objects", []):
        canonical = obj.get("canonical_style", {})
        fill = canonical.get("fill", {})
        stroke = canonical.get("stroke", {})
        # 仅处理：freeform 类型、nonzero 填充规则、有填充、且无描边的对象。
        if (
            obj.get("type") != "freeform"
            or canonical.get("fill_rule") != "nonzero"
            or fill.get("type") == "none"
            or stroke.get("type") != "none"
        ):
            continue
        subpaths = _split_linear_subpaths(obj.get("commands", []))
        if subpaths is None or len(subpaths) < 2:  # 需至少两个子路径才谈得上复合重叠
            continue
        polygons = [Polygon(points) for points in subpaths]
        signed_areas = [_signed_area(points) for points in subpaths]
        # 是否所有子路径同向（全 CCW 或全 CW）。
        same_winding = all(area > overlap_epsilon for area in signed_areas) or all(
            area < -overlap_epsilon for area in signed_areas
        )
        # 找出退化/无效多边形（空、自相交无效、或面积近零）。
        invalid = [
            index
            for index, polygon in enumerate(polygons)
            if polygon.is_empty or not polygon.is_valid or polygon.area <= overlap_epsilon
        ]
        if invalid:
            # 同向且不透明时，退而求其次：改为分离的多条 a:path 规避挖洞。
            if same_winding and float(fill.get("alpha", 1.0)) >= 1.0 - overlap_epsilon:
                obj.setdefault("geometry", {})["drawingml_path_mode"] = "separate_a_paths"
                obj.setdefault("provenance", {})["compound_fill_fix"] = {
                    "strategy": "separate DrawingML paths",
                    "subpath_count": len(subpaths),
                    "reason": "same-winding opaque compound contains invalid polygon",
                }
                records.append(
                    {
                        "object_id": obj.get("id"),
                        "strategy": "separate_a_paths",
                        "subpath_count": len(subpaths),
                        "invalid_subpaths": invalid,
                    }
                )
                continue
            # 否则无法安全修复，记录跳过。
            skipped.append(
                {
                    "object_id": obj.get("id"),
                    "reason": "invalid_or_degenerate_subpath",
                    "subpaths": invalid,
                }
            )
            continue
        signs = [1 if area > 0 else -1 for area in signed_areas]  # 各子路径绕向符号
        parents = list(range(len(polygons)))  # 并查集父指针，初始各自为根

        def find(index: int) -> int:
            # 并查集查找根（带路径压缩）。
            while parents[index] != index:
                parents[index] = parents[parents[index]]
                index = parents[index]
            return index

        def union(first: int, second: int) -> None:
            # 并查集合并两个子路径所在集合。
            first_root, second_root = find(first), find(second)
            if first_root != second_root:
                parents[second_root] = first_root

        overlaps: list[dict[str, Any]] = []
        # 两两检查同向子路径是否重叠；重叠则归入同一组并记录重叠面积。
        for first in range(len(polygons)):
            for second in range(first + 1, len(polygons)):
                if signs[first] != signs[second]:  # 仅合并同向子路径
                    continue
                try:
                    area = float(polygons[first].intersection(polygons[second]).area)
                except GEOSException:  # 几何拓扑异常，放弃该对象
                    skipped.append(
                        {
                            "object_id": obj.get("id"),
                            "reason": "topology_exception",
                            "subpaths": [first, second],
                        }
                    )
                    overlaps = []
                    break
                if area > overlap_epsilon:  # 存在有效重叠
                    union(first, second)
                    overlaps.append(
                        {"subpaths": [first, second], "intersection_area_pt2": area}
                    )
            else:
                continue  # 内层未 break 则继续下一 first
            break  # 内层 break（异常）传导到外层，终止扫描
        if not overlaps:  # 无重叠则无需修复
            continue

        # 依据并查集把子路径聚成连通分量(component)。
        components: dict[int, list[int]] = {}
        for index in range(len(polygons)):
            components.setdefault(find(index), []).append(index)

        # 安全性检查：某同向分量若与反向子路径相交，合并会破坏 nonzero 语义，需跳过。
        unsafe_components: list[dict[str, Any]] = []
        for indices in components.values():
            if len(indices) == 1:
                continue
            opposite = [
                index
                for index in range(len(polygons))
                if signs[index] != signs[indices[0]]  # 反向子路径
            ]
            interacting = [
                index
                for index in opposite
                if any(
                    polygons[index].intersects(polygons[member])
                    for member in indices
                )
            ]
            if interacting:
                unsafe_components.append(
                    {
                        "same_winding_component": indices,
                        "opposite_winding_subpaths": interacting,
                    }
                )
        if unsafe_components:
            skipped.append(
                {
                    "object_id": obj.get("id"),
                    "reason": "opposite_winding_interaction",
                    "components": unsafe_components,
                }
            )
            continue

        # 为每个分量生成替换命令：单元素分量原样保留，多元素分量做并集合并。
        replacement: dict[int, list[dict[str, Any]]] = {}
        consumed: set[int] = set()  # 被合并吸收、不再单独输出的子路径下标
        for indices in components.values():
            first = min(indices)  # 以最小下标代表该分量，保持稳定顺序
            if len(indices) == 1:
                replacement[first] = _commands_from_ring(subpaths[first])
                continue
            merged = unary_union([polygons[index] for index in indices])  # 同向子路径并集
            replacement[first] = _commands_from_geometry(merged)
            consumed.update(index for index in indices if index != first)

        # 按原顺序拼接命令：跳过被吸收的子路径，其余用替换命令输出。
        commands: list[dict[str, Any]] = []
        for index in range(len(subpaths)):
            if index not in consumed:
                commands.extend(replacement[index])
        before_count = len(subpaths)
        after_count = sum(command["op"] == "M" for command in commands)  # 以 M 数量计子路径数
        obj["commands"] = commands
        # 同步更新精确路径几何信息。
        exact = obj.setdefault("geometry", {}).setdefault("exact_path", {})
        exact["commands"] = _exact_commands(commands)
        exact["subpath_count"] = after_count
        exact["closed_subpaths"] = [True] * after_count
        obj.setdefault("provenance", {})["compound_fill_fix"] = {
            "strategy": "same-winding polygon union",
            "before_subpath_count": before_count,
            "after_subpath_count": after_count,
        }
        records.append(
            {
                "object_id": obj.get("id"),
                "strategy": "polygon_union",
                "before_subpath_count": before_count,
                "after_subpath_count": after_count,
                "overlaps": overlaps,
            }
        )

    # 汇总报告：修复/合并/分离路径/跳过 各自的对象数量及明细。
    return result, {
        "format": "compound-nonzero-fill-fix-v2",
        "repaired_object_count": len(records),
        "unioned_object_count": sum(
            record.get("strategy") == "polygon_union" for record in records
        ),
        "separate_path_object_count": sum(
            record.get("strategy") == "separate_a_paths" for record in records
        ),
        "skipped_object_count": len(skipped),
        "records": records,
        "skipped": skipped,
    }
