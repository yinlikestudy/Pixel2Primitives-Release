"""Convert outlined compound arrows into editable shaft/head PowerPoint groups."""
# 中文模块概述：
# 本模块把 PDF 中以“轮廓填充多边形”形式绘制的复合箭头，还原为可在 PowerPoint 中
# 编辑的“线体(shaft) + 箭头头(head)”组合对象。
#
# 图形学背景：PDF 里的箭头通常不是真正的线段，而是被“描边成实心多边形”的图形——
# 即一条有一定宽度的、被填充的封闭路径（线体），外加一个三角形（箭头头）。这种表示
# 在 PPT 中无法作为可编辑箭头使用。本模块的核心工作是：
#   1) 从填充多边形还原出线体的“中心线(centerline)”与“线宽(width)”；
#   2) 识别/保留三角形箭头头，并确定箭头指向（方向向量）；
#   3) 组装成带描边中心线 + 三角形头的 PowerPoint 分组对象。
#
# 涉及的主要图形学概念：有符号面积(signed area)、包围盒(bbox)、绕数(winding number)、
# 多边形骨架(skeleton)/中轴中心线、折线采样、直线求交、方向向量与夹角(点积余弦)、
# 路径分组判定等。
#
# 两种输入形态：
#   - compound（复合）：线体与三角形在同一个 freeform 对象的两个子路径中；
#   - separate（分离）：线体与三角形是相邻但独立的两个对象，需按颜色/位置配对。

from __future__ import annotations

from collections import deque
from copy import deepcopy
import math
from typing import Any, Mapping, Sequence

import cv2
import numpy as np
from shapely.geometry import LineString
from shapely.ops import polygonize, unary_union
from skimage.morphology import skeletonize


def _split_linear_subpaths(
    commands: Sequence[Mapping[str, Any]],
) -> list[list[list[float]]] | None:
    """把纯直线路径命令拆分为若干闭合子路径（每个子路径是一组顶点）。

    仅接受由 M（移动起点）/ L（画直线）/ Z（闭合）构成、且不含曲线的路径。
    参数 commands：路径绘制命令序列，每条含 op（操作符）与 points（坐标点）。
    返回：子路径列表，每个子路径为顶点坐标列表；若路径含曲线、结构非法、
    或存在未闭合的残留路径，则返回 None（表示不适用于本箭头识别流程）。
    """
    subpaths: list[list[list[float]]] = []
    current: list[list[float]] = []
    for command in commands:
        op = str(command.get("op", "")).upper()
        points = command.get("points", [])
        if op == "M":
            # M 只能出现在一个子路径的开头：此前必须没有未闭合路径，且只带 1 个点
            if current or len(points) != 1:
                return None
            current = [[float(value) for value in points[0]]]
        elif op == "L":
            # L 必须接在已有路径之后，且只带 1 个点
            if not current or len(points) != 1:
                return None
            current.append([float(value) for value in points[0]])
        elif op == "Z":
            # 闭合时至少要有 3 个顶点才能构成多边形
            if len(current) < 3:
                return None
            subpaths.append(current)
            current = []
        else:
            # 出现 M/L/Z 之外的命令（如曲线）则判定不适用
            return None
    # 必须至少有一个子路径，且没有未闭合(current 非空)的残留
    return subpaths if subpaths and not current else None


def _distance(first: Sequence[float], second: Sequence[float]) -> float:
    """计算平面上两点间的欧氏距离。"""
    return math.hypot(float(first[0]) - float(second[0]), float(first[1]) - float(second[1]))


def _signed_area(points: Sequence[Sequence[float]]) -> float:
    """用鞋带公式(shoelace)计算多边形的有符号面积。

    符号表示顶点环绕方向：正值为逆时针，负值为顺时针；绝对值为面积大小。
    后续用它来判断线体与三角形头的环绕方向是否相反（见 _arrow_group）。
    """
    return 0.5 * sum(
        float(points[index][0]) * float(points[(index + 1) % len(points)][1])
        - float(points[(index + 1) % len(points)][0]) * float(points[index][1])
        for index in range(len(points))
    )


def _estimated_width(ring: Sequence[Sequence[float]]) -> float | None:
    """由填充多边形(线体)估算其“线宽”。

    图形学思路：把线体近似为一个细长矩形，已知面积 area 与周长 perimeter，
    则长 L 与宽 W 满足 L*W=area、2*(L+W)=perimeter。以半周长 s=perimeter/2 代入
    解一元二次方程，取较小的根即为宽度 W。
    判别式(discriminant)<0 或面积非正时无法求解，返回 None。
    """
    area = abs(_signed_area(ring))
    perimeter = sum(_distance(ring[index], ring[(index + 1) % len(ring)]) for index in range(len(ring)))
    half_perimeter = perimeter / 2.0
    # 二次方程 W^2 - s*W + area = 0 的判别式
    discriminant = half_perimeter * half_perimeter - 4.0 * area
    if area <= 0 or discriminant < 0:
        return None
    # 取较小根作为宽度（细长矩形的短边）
    width = (half_perimeter - math.sqrt(discriminant)) / 2.0
    return width if width > 0 else None


def _ring_chain(ring: list[list[float]], start: int, end: int) -> list[list[float]]:
    """沿多边形顶点环，从索引 start 顺序遍历到 end，返回途经的顶点链。

    索引按环形取模递增；结果包含 start 和 end 两端顶点。
    """
    output = [ring[start]]
    index = start
    while index != end:
        index = (index + 1) % len(ring)
        output.append(ring[index])
    return output


def _cap_edges(ring: list[list[float]], width: float) -> tuple[int, int] | None:
    """在线体多边形上找出两条“端帽(cap)”边，即线体两头的短边。

    线体近似为细长矩形：两条短边（端帽）长度约等于线宽 width，两条长边即线体两侧。
    先筛选出长度在 [0.5*width, 1.5*width] 内的候选边，再对每一对候选边打分：
    分数越低越像一对真正的端帽——要求两条边长都接近 width，且两条边分隔出的
    两条“侧链(side chain)”长度尽量相等（细长矩形两侧长度应相当）。
    返回得分最优的两条端帽边的起始顶点索引；无候选则返回 None。
    """
    candidates = [
        index
        for index in range(len(ring))
        if 0.5 * width
        <= _distance(ring[index], ring[(index + 1) % len(ring)])
        <= 1.5 * width
    ]
    best: tuple[float, int, int] | None = None
    for position, first in enumerate(candidates):
        for second in candidates[position + 1 :]:
            # 由这两条边把环切成两条侧链，分别计算两侧的折线长度
            first_chain = _ring_chain(ring, (first + 1) % len(ring), second)
            second_chain = _ring_chain(ring, (second + 1) % len(ring), first)
            first_length = sum(_distance(a, b) for a, b in zip(first_chain, first_chain[1:]))
            second_length = sum(_distance(a, b) for a, b in zip(second_chain, second_chain[1:]))
            # 打分：两端帽边长与 width 的偏差 + 两侧链长度差(权重0.3)
            score = (
                abs(_distance(ring[first], ring[(first + 1) % len(ring)]) - width)
                + abs(_distance(ring[second], ring[(second + 1) % len(ring)]) - width)
                + 0.3 * abs(first_length - second_length)
            )
            if best is None or score < best[0]:
                best = (score, first, second)
    return (best[1], best[2]) if best else None


def _cap_midpoint(ring: list[list[float]], edge: int) -> list[float]:
    """返回指定端帽边(edge 与其下一顶点构成的边)的中点坐标。

    该中点即线体某一端中心线的端点。
    """
    following = ring[(edge + 1) % len(ring)]
    return [
        (ring[edge][0] + following[0]) / 2.0,
        (ring[edge][1] + following[1]) / 2.0,
    ]


def _sample_polyline(points: Sequence[Sequence[float]], fraction: float) -> list[float]:
    """按弧长比例 fraction(0~1) 在折线 points 上采样一个点。

    先累计各段长度得到累积弧长，再定位 fraction 对应的目标弧长所在线段，
    在该线段内做线性插值。用于两侧链等比例对齐采样以求中心线。
    """
    lengths = [0.0]
    for first, second in zip(points, points[1:]):
        lengths.append(lengths[-1] + _distance(first, second))
    target = fraction * lengths[-1]  # 目标累积弧长
    for index in range(len(points) - 1):
        if target <= lengths[index + 1]:
            span = lengths[index + 1] - lengths[index]
            ratio = (target - lengths[index]) / span if span else 0.0
            return [
                float(points[index][0]) + ratio * (float(points[index + 1][0]) - float(points[index][0])),
                float(points[index][1]) + ratio * (float(points[index + 1][1]) - float(points[index][1])),
            ]
    return [float(points[-1][0]), float(points[-1][1])]


def _side_average_centerline(
    ring: list[list[float]], cap_edges: tuple[int, int], width: float
) -> list[list[float]]:
    """“两侧平均法”求线体中心线：适用于弯曲/非直角的线体。

    以两条端帽边为界，把线体轮廓分成两条侧链 side_a 与 side_b（side_b 需反向，
    使两侧走向一致）。对二者按相同弧长比例采样并取中点，得到中心线折线，
    最后用 shapely 的 simplify 按容差(与 width 相关)简化冗余顶点。
    """
    first, second = cap_edges
    side_a = _ring_chain(ring, (first + 1) % len(ring), second)
    # side_b 反向，保证与 side_a 从同一端走向另一端
    side_b = list(reversed(_ring_chain(ring, (second + 1) % len(ring), first)))
    count = max(len(side_a), len(side_b))
    centerline: list[list[float]] = []
    for index in range(count):
        fraction = index / (count - 1)
        a = _sample_polyline(side_a, fraction)  # 一侧等比例采样点
        b = _sample_polyline(side_b, fraction)  # 另一侧对应采样点
        centerline.append([(a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0])  # 取两侧中点
    # 简化容差随线宽放大，去掉抖动小拐点
    simplified = LineString(centerline).simplify(max(0.02, 0.08 * width), preserve_topology=False)
    return [[float(x), float(y)] for x, y in simplified.coords]


def _winding_number(point: tuple[float, float], ring: list[list[float]]) -> int:
    """计算点相对于多边形环的绕数(winding number)。

    绕数表示环围绕该点旋转的净圈数；不为 0 表示点在“非零填充规则(nonzero)”下
    位于图形内部。此处对每条边用叉积判断点在其左/右侧并累加。
    """
    x, y = point
    winding = 0
    for first, second in zip(ring, ring[1:] + ring[:1]):
        # cross>0/<0 表示点在有向边的左/右侧
        cross = (second[0] - first[0]) * (y - first[1]) - (x - first[0]) * (second[1] - first[1])
        if first[1] <= y < second[1] and cross > 0:  # 边向上穿过且点在左侧：+1
            winding += 1
        elif second[1] <= y < first[1] and cross < 0:  # 边向下穿过且点在右侧：-1
            winding -= 1
    return winding


def _nonzero_region(ring: list[list[float]]) -> Any:
    """按“非零填充规则”提取多边形环实际填充的区域。

    先将各边联合(unary_union)并多边形化(polygonize)成若干面，再用代表点的绕数
    是否非零筛选出真正被填充的面，联合后返回。用于自相交/复杂环的正确填充。
    """
    edges = [LineString([ring[index], ring[(index + 1) % len(ring)]]) for index in range(len(ring))]
    faces = list(polygonize(unary_union(edges)))
    selected = []
    for face in faces:
        point = face.representative_point()
        if _winding_number((point.x, point.y), ring) != 0:  # 非零绕数即为填充区域
            selected.append(face)
    return unary_union(selected) if selected else None


def _nearest_skeleton_pixel(coords: np.ndarray, point: Sequence[float], origin: tuple[float, float], scale: int) -> tuple[int, int]:
    """在骨架像素集合 coords 中，找到与给定页面坐标 point 最近的像素(行,列)。

    先把页面坐标按 origin(栅格原点) 与 scale(缩放) 变换到栅格坐标(注意行=y、列=x)，
    再取欧氏距离平方最小的骨架像素。
    """
    # 注意：栅格是 (行=y, 列=x) 顺序，故这里先 y 后 x
    target = np.array([(float(point[1]) - origin[1]) * scale, (float(point[0]) - origin[0]) * scale])
    return tuple(int(value) for value in coords[np.argmin(((coords - target) ** 2).sum(axis=1))])


def _skeleton_centerline(
    ring: list[list[float]], cap_edges: tuple[int, int], width: float
) -> list[list[float]] | None:
    """“骨架法”求线体中心线：适用于直角/矩形线体(如折线箭头)。

    步骤：把填充区域栅格化为二值掩膜 -> 形态学骨架化(skeletonize)得到单像素中轴 ->
    以两端帽中点最近的骨架像素为起终点，在骨架像素图上做 BFS 求连通路径 ->
    回溯路径并映射回页面坐标 -> simplify 简化。无法求解时返回 None。
    """
    region = _nonzero_region(ring)
    if region is None or region.is_empty:
        return None
    # Keep roughly eighteen raster pixels across the shaft.  A fixed minimum
    # scale of 64 makes large slide-scale arrows allocate enormous masks even
    # though their stroke is already several points wide.
    # 中文：令线体宽度方向上约保留 18 个栅格像素，scale 据此确定并夹在 [8,256]，
    # 避免大尺寸箭头分配过大的掩膜。
    scale = max(8, min(256, math.ceil(18.0 / width)))
    margin = 2.0 * width  # 栅格四周留出 2 倍线宽的边距
    min_x, min_y, max_x, max_y = region.bounds
    origin = (min_x - margin, min_y - margin)  # 栅格原点(页面坐标)
    raster_width = math.ceil((max_x - min_x + 2.0 * margin) * scale) + 1
    raster_height = math.ceil((max_y - min_y + 2.0 * margin) * scale) + 1
    mask = np.zeros((raster_height, raster_width), dtype=np.uint8)
    polygons = [region] if region.geom_type == "Polygon" else list(region.geoms)
    for polygon in polygons:
        # 填充外轮廓为 1
        exterior = np.array(
            [[(round((x - origin[0]) * scale), round((y - origin[1]) * scale)) for x, y in polygon.exterior.coords]],
            dtype=np.int32,
        )
        cv2.fillPoly(mask, exterior, 1)
        for interior in polygon.interiors:
            # 内环(孔洞)填充为 0，挖空
            hole = np.array(
                [[(round((x - origin[0]) * scale), round((y - origin[1]) * scale)) for x, y in interior.coords]],
                dtype=np.int32,
            )
            cv2.fillPoly(mask, hole, 0)

    skeleton = skeletonize(mask.astype(bool))  # 形态学骨架化得到单像素宽中轴
    coords = np.argwhere(skeleton)
    if not len(coords):
        return None
    # 两端帽中点对应中心线两端，找到离其最近的骨架像素作为 BFS 起终点
    endpoints = [_cap_midpoint(ring, edge) for edge in cap_edges]
    start = _nearest_skeleton_pixel(coords, endpoints[0], origin, scale)
    finish = _nearest_skeleton_pixel(coords, endpoints[1], origin, scale)
    available = set(map(tuple, coords.tolist()))
    # 在骨架像素上做广度优先搜索(8 邻域)找 start 到 finish 的连通路径
    queue = deque([start])
    previous: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
    while queue:
        current = queue.popleft()
        if current == finish:
            break
        for row_offset in (-1, 0, 1):
            for column_offset in (-1, 0, 1):
                if not row_offset and not column_offset:
                    continue  # 跳过自身
                neighbor = (current[0] + row_offset, current[1] + column_offset)
                if neighbor in available and neighbor not in previous:
                    previous[neighbor] = current  # 记录前驱以便回溯
                    queue.append(neighbor)
    if finish not in previous:
        return None  # 起终点不连通
    # 从终点沿前驱回溯得到像素路径
    pixels: list[tuple[int, int]] = []
    current: tuple[int, int] | None = finish
    while current is not None:
        pixels.append(current)
        current = previous[current]
    pixels.reverse()
    # 像素坐标(行=y,列=x)映射回页面坐标
    points = [[origin[0] + column / scale, origin[1] + row / scale] for row, column in pixels]
    points[0], points[-1] = endpoints  # 两端强制对齐到精确的端帽中点
    simplified = LineString(points).simplify(max(0.02, 0.08 * width), preserve_topology=False)
    return [[float(x), float(y)] for x, y in simplified.coords]


def _is_rectilinear(ring: list[list[float]]) -> bool:
    """判断线体轮廓是否为“直角/轴对齐”型（用于选择中心线求法）。

    统计每条边方向角对 45 度取模后是否接近 0 或 45（即接近水平/垂直/45度对角）的边长占比，
    占比 >= 90% 判为 rectilinear（走骨架法），否则视为弯曲（走两侧平均法）。
    """
    aligned_length = 0.0
    total_length = 0.0
    for first, second in zip(ring, ring[1:] + ring[:1]):
        length = _distance(first, second)
        total_length += length
        angle = math.degrees(math.atan2(second[1] - first[1], second[0] - first[0])) % 45.0
        if min(angle, 45.0 - angle) <= 1.0:  # 与最近的 45 度倍数方向偏差 <=1 度即算对齐
            aligned_length += length
    return total_length > 0.0 and aligned_length / total_length >= 0.9


def _bbox(points: Sequence[Sequence[float]]) -> list[float]:
    """计算点集的轴对齐包围盒 [min_x, min_y, max_x, max_y]。"""
    return [
        min(float(point[0]) for point in points),
        min(float(point[1]) for point in points),
        max(float(point[0]) for point in points),
        max(float(point[1]) for point in points),
    ]


def _line_intersection(
    first_start: Sequence[float],
    first_end: Sequence[float],
    second_start: Sequence[float],
    second_end: Sequence[float],
) -> list[float] | None:
    """求两条直线(各由两点确定)的交点，用向量叉积解参数方程。

    denominator 为两方向向量叉积；接近 0 表示平行/共线，返回 None。
    否则解出参数 ratio 并代入第一条直线得到交点。
    """
    first_direction = np.asarray(first_end, dtype=float) - np.asarray(first_start, dtype=float)
    second_direction = np.asarray(second_end, dtype=float) - np.asarray(second_start, dtype=float)
    denominator = float(np.cross(first_direction, second_direction))  # 方向向量叉积
    if abs(denominator) <= 1e-9:
        return None  # 近似平行，无唯一交点
    offset = np.asarray(second_start, dtype=float) - np.asarray(first_start, dtype=float)
    ratio = float(np.cross(offset, second_direction) / denominator)  # 第一条直线上的参数
    point = np.asarray(first_start, dtype=float) + ratio * first_direction
    return [float(point[0]), float(point[1])]


def _clean_rectilinear_centerline(
    points: list[list[float]], width: float
) -> list[list[float]]:
    """清理直角线体骨架中心线，去除骨架化引入的“阶梯/斜切”噪点，还原为纯直角折线。

    两个阶段：
    1) 合并短斜段：若中间存在一段很短(<= 0.75*width)、且前后两段都足够长的“斜切”，
       用其前后两段直线的交点替换这两点，把拐角还原为尖角。
    2) 规整正交：把每段判定为水平('h')或垂直('v')，取其恒定坐标(constant)，
       在相邻朝向切换处按“前段常量、后段常量”重建纯直角拐点；若出现非正交段则放弃清理。
    """
    cleaned = [list(point) for point in points]
    index = 1
    while index + 2 < len(cleaned):
        short_length = _distance(cleaned[index], cleaned[index + 1])
        previous_length = _distance(cleaned[index - 1], cleaned[index])
        following_length = _distance(cleaned[index + 1], cleaned[index + 2])
        # 中间短段 + 前后长段：判为需要合并的斜切拐角
        if (
            short_length <= max(0.05, 0.75 * width)
            and previous_length >= 2.0 * short_length
            and following_length >= 2.0 * short_length
        ):
            # 用前段直线与后段直线的交点还原尖角
            intersection = _line_intersection(
                cleaned[index - 1],
                cleaned[index],
                cleaned[index + 1],
                cleaned[index + 2],
            )
            if intersection is not None and max(
                _distance(intersection, cleaned[index]),
                _distance(intersection, cleaned[index + 1]),
            ) <= 2.0 * width:
                cleaned[index : index + 2] = [intersection]  # 两点合并为交点
                index = max(1, index - 1)  # 回退一步以便重新检查
                continue
        index += 1

    if len(cleaned) < 3:
        return cleaned
    orientations: list[str] = []  # 每段朝向：'h' 水平 / 'v' 垂直
    constants: list[float] = []   # 每段的恒定坐标（水平段记 y，垂直段记 x）
    for segment_index, (first, second) in enumerate(zip(cleaned, cleaned[1:])):
        dx = abs(float(second[0]) - float(first[0]))
        dy = abs(float(second[1]) - float(first[1]))
        if dx >= 4.0 * max(dy, 1e-9):  # 明显水平段
            orientations.append("h")
            constants.append(
                # 端段取端点纵坐标，中间段取两端纵坐标均值，降低噪声
                float(first[1])
                if segment_index == 0
                else float(second[1])
                if segment_index == len(cleaned) - 2
                else (float(first[1]) + float(second[1])) / 2.0
            )
        elif dy >= 4.0 * max(dx, 1e-9):  # 明显垂直段
            orientations.append("v")
            constants.append(
                float(first[0])
                if segment_index == 0
                else float(second[0])
                if segment_index == len(cleaned) - 2
                else (float(first[0]) + float(second[0])) / 2.0
            )
        else:
            return cleaned  # 存在非正交段，放弃清理，返回原折线

    output = [cleaned[0]]
    for segment_index in range(len(orientations) - 1):
        previous = orientations[segment_index]
        following = orientations[segment_index + 1]
        if previous == following:
            continue  # 同朝向相邻段无需插入拐点
        # 朝向切换处：由前后两段的恒定坐标交汇出直角拐点
        if previous == "h":
            output.append([constants[segment_index + 1], constants[segment_index]])
        else:
            output.append([constants[segment_index], constants[segment_index + 1]])
    output.append(cleaned[-1])
    return output


def _recover_shaft(
    shaft: list[list[float]], head: list[list[float]]
) -> tuple[float, list[list[float]], str] | None:
    """从线体填充多边形还原线宽、中心线，并确定其相对箭头头的走向。

    参数 shaft：线体多边形顶点；head：三角形箭头头的 3 个顶点。
    流程：估算线宽 -> 找端帽边 -> 校验线体某端确实靠近三角形头（否则不是同一箭头）->
    按是否直角选择骨架法或两侧平均法求中心线 -> 直角线体再做正交清理 ->
    调整中心线方向使末端指向箭头头（语义上的箭头终点）。
    返回 (线宽, 中心线点列, 中心线求法名称)；不满足条件时返回 None。
    """
    width = _estimated_width(shaft)
    if width is None:
        return None
    caps = _cap_edges(shaft, width)
    if caps is None:
        return None
    cap_midpoints = [_cap_midpoint(shaft, edge) for edge in caps]
    # 三角形头的重心(三个顶点平均)
    head_center = [sum(point[0] for point in head) / 3.0, sum(point[1] for point in head) / 3.0]
    # 校验：线体两端至少有一端离三角形头足够近，否则二者不构成同一箭头
    if min(_distance(midpoint, head_center) for midpoint in cap_midpoints) > 2.0 * max(width, max(_distance(a, b) for a, b in zip(head, head[1:] + head[:1]))):
        return None

    rectilinear = _is_rectilinear(shaft)  # 直角线体走骨架法，弯曲线体走两侧平均法
    centerline = (
        _skeleton_centerline(shaft, caps, width)
        if rectilinear
        else _side_average_centerline(shaft, caps, width)
    )
    if centerline is None or len(centerline) < 2:
        return None
    if rectilinear:
        centerline = _clean_rectilinear_centerline(centerline, width)

    # The end nearest the preserved triangle is the semantic arrow end.  This
    # has no visual effect while native markers are set to none, but it makes
    # PowerPoint's Begin/End Arrow Type controls intuitive after ungrouping.
    # 中文：让中心线“末端”朝向三角形头，即语义上的箭头终点。在原生箭头标记
    # 设为 none 时无视觉影响，但取消分组后 PPT 的起/终点箭头类型控件更直观。
    if _distance(centerline[0], head_center) < _distance(centerline[-1], head_center):
        centerline.reverse()  # 若起点更靠近头，则反转使末端朝向头
    return width, centerline, "skeleton" if rectilinear else "side_average"


def _fill_rgb(obj: Mapping[str, Any]) -> tuple[float, float, float] | None:
    """从对象样式中解析填充色，返回归一化到 0~1 的 (r,g,b)。

    仅接受 "#RRGGBB" 形式的 7 字符十六进制颜色，非法则返回 None。
    """
    value = obj.get("style", {}).get("fill")
    if not isinstance(value, str) or not value.startswith("#") or len(value) != 7:
        return None
    try:
        return tuple(int(value[index : index + 2], 16) / 255.0 for index in (1, 3, 5))
    except ValueError:
        return None


def _same_fill(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """判断两个对象填充是否“同色同透明度”，用于分离箭头的配对。

    以 RGB 欧氏距离 <= 0.03 且 fill_alpha 差 <= 0.03 视为相同填充。
    """
    first_rgb = _fill_rgb(first)
    second_rgb = _fill_rgb(second)
    if first_rgb is None or second_rgb is None:
        return False
    color_distance = math.sqrt(sum((a - b) ** 2 for a, b in zip(first_rgb, second_rgb)))  # RGB 空间距离
    first_alpha = float(first.get("style", {}).get("fill_alpha", 1.0))
    second_alpha = float(second.get("style", {}).get("fill_alpha", 1.0))
    return color_distance <= 0.03 and abs(first_alpha - second_alpha) <= 0.03


def _triangle_points(obj: Mapping[str, Any]) -> list[list[float]] | None:
    """提取对象所代表的三角形(箭头头)的 3 个顶点。

    优先取几何字段 geometry.vertices_page（恰 3 个顶点）；否则回退到解析路径命令，
    要求恰为 1 个含 3 顶点的闭合子路径。都不满足返回 None。
    """
    vertices = obj.get("geometry", {}).get("vertices_page")
    if isinstance(vertices, Sequence) and len(vertices) == 3:
        return [[float(value) for value in point] for point in vertices]
    subpaths = _split_linear_subpaths(obj.get("commands", []))
    if subpaths is not None and len(subpaths) == 1 and len(subpaths[0]) == 3:
        return subpaths[0]
    return None


def _make_arrow_group(
    shaft_source: Mapping[str, Any],
    shaft: list[list[float]],
    head: list[list[float]],
    *,
    head_source: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """把线体与三角形头组装成 PowerPoint 分组对象及其转换记录。

    参数：
        shaft_source：线体源对象(提供颜色/线型/z 序等样式与元信息)；
        shaft：线体多边形顶点；head：三角形头 3 顶点；
        head_source：分离型箭头时的三角形源对象(复合型为 None，此时头由本函数新建)。
    返回 (component 分组组件, record 转换记录)；若线体还原失败返回 None。
    生成的组件包含两个子对象：描边中心线的线体(shaft_obj) 与三角形头(head_obj)。
    """
    recovered = _recover_shaft(shaft, head)
    if recovered is None:
        return None
    width, centerline, centerline_method = recovered
    color = str(shaft_source.get("style", {}).get("fill", "#000000"))
    alpha = float(shaft_source.get("style", {}).get("fill_alpha", 1.0))
    source_line = deepcopy(shaft_source.get("style", {}).get("line", {}))
    canonical_style = deepcopy(shaft_source.get("canonical_style", {}))
    source_style = canonical_style.get("source_style", {})
    source_dash = source_style.get("dashes")
    source_cap = source_style.get("line_cap")
    # 线端帽样式可能是序列，取首元素
    if isinstance(source_cap, Sequence) and not isinstance(source_cap, (str, bytes)):
        source_cap = next(iter(source_cap), None)
    # 把 PDF 线端帽编码(0/1/2)映射为渲染端帽(flat/rnd/sq)
    rendered_cap = {0: "flat", 1: "rnd", 2: "sq"}.get(
        source_cap, source_line.get("cap", "flat")
    )
    shaft_id = str(shaft_source.get("id"))
    head_id = str(head_source.get("id")) if head_source is not None else shaft_id
    group_base_id = shaft_id if head_source is None else f"{shaft_id}_{head_id}"
    z = float(shaft_source.get("z", 0.0))  # 绘制层序(z-order)
    # 线体子对象：以中心线为路径、按线宽描边的 freeform
    shaft_obj = {
        "id": f"{shaft_id}__shaft",
        "type": "freeform",
        "space": "page",
        "bbox": _bbox(centerline),
        "z": z,
        "commands": [
            {"op": "M", "points": [centerline[0]]},
            *({"op": "L", "points": [point]} for point in centerline[1:]),
        ],
        "style": {
            "fill": "none",
            "line": {
                "color": color,
                "width_pt": width,
                # ``a:custDash`` is injected later from canonical source style.
                # Keep a portable preset fallback only for undashed sources.
                # 中文：虚线稍后由规范源样式注入 a:custDash，此处仅为无虚线源保留预设回退。
                "dash": source_line.get("dash", "solid"),
                "alpha": alpha,
                "cap": rendered_cap,
                "join": "miter",
            },
        },
        "canonical_style": canonical_style,
        "provenance": {
            "source_object_id": shaft_id,
            "role": "shaft",
            "semantic_role": "arrow_shaft",
            "is_arrow": True,
            "source_pdf_dash": source_dash,
            "strategy": "medial_centerline_stroke",
            "native_begin_arrow": "none",
            "native_end_arrow": "none",
        },
    }
    if head_source is None:
        # 复合型：三角形头由线体源新建，作为实心填充闭合三角形，z 略高于线体使其压在上层
        head_obj = {
            "id": f"{shaft_id}__head",
            "type": "freeform",
            "space": "page",
            "bbox": _bbox(head),
            "z": z + 0.00001,
            "commands": [
                {"op": "M", "points": [head[0]]},
                *({"op": "L", "points": [point]} for point in head[1:]),
                {"op": "Z", "points": []},
            ],
            "style": {
                "fill": color,
                "fill_alpha": alpha,
                "line": {"color": "none", "width_pt": 0.0, "dash": "solid", "alpha": 0.0},
            },
            "provenance": {
                "source_object_id": shaft_id,
                "role": "head",
                "semantic_role": "arrow_head",
                "is_arrow": True,
                "strategy": "exact_triangle",
            },
        }
    else:
        # 分离型：直接复用原三角形对象，仅改 id/z 与来源标记，保留其原有几何与样式
        head_obj = deepcopy(head_source)
        head_obj["id"] = f"{head_id}__head"
        head_obj["z"] = max(z + 0.00001, float(head_source.get("z", z)))
        head_obj["provenance"] = {
            **deepcopy(head_source.get("provenance", {})),
            "source_object_id": head_id,
            "role": "head",
            "semantic_role": "arrow_head",
            "is_arrow": True,
            "strategy": "preserved_separate_triangle",
        }
    # 组装 PowerPoint 分组：包含线体与头两个可编辑子对象
    component = {
        "id": f"GROUP_{group_base_id}",
        "z": z,
        "to_page": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "safe_group": True,
        "powerpoint_group": True,
        "objects": [shaft_obj, head_obj],
        "metadata": {
            "source_object_id": shaft_id,
            "source_head_object_id": head_id if head_source is not None else shaft_id,
            "semantic_role": "arrow",
            "is_arrow": True,
            "strategy": "stroked_shaft_exact_head",
        },
    }
    # 同时返回一条转换记录，供上层统计与调试
    return component, {
        "source_object_id": shaft_id,
        "source_head_object_id": head_id if head_source is not None else shaft_id,
        "component_id": component["id"],
        "shaft_width_pt": width,
        "centerline_point_count": len(centerline),
        "centerline_method": centerline_method,
        "source_representation": "separate" if head_source is not None else "compound",
    }


def _arrow_group(obj: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """识别“复合型”箭头：线体与三角形头在同一 freeform 对象的两个子路径中。

    几何判定链：对象须为 freeform -> 恰含 2 个子路径 -> 其中恰 1 个是三角形(3 顶点) ->
    另一个作为线体(顶点数>=4) -> 线体与头的有符号面积符号相反(环绕方向相反，
    这是“外框+内三角”复合填充的典型特征)。全部满足才交给 _make_arrow_group 组装。
    任一不满足返回 None。
    """
    # Do not require ``drawingml_path_mode=separate_a_paths`` here.  That hint
    # can be added later by compound-fill repair, while arrow grouping runs on
    # the stable raw shape scene.  The geometric checks below are deliberately
    # strict enough to recognize the compound arrow without relying on a
    # pipeline-order-dependent hint.
    # 中文：此处不依赖 drawingml_path_mode 等流水线顺序相关的提示，纯靠下述几何判定
    # 在原始形状场景上稳定识别复合箭头。
    if obj.get("type") != "freeform":
        return None
    subpaths = _split_linear_subpaths(obj.get("commands", []))
    if subpaths is None or len(subpaths) != 2:
        return None
    triangle_indices = [index for index, points in enumerate(subpaths) if len(points) == 3]
    if len(triangle_indices) != 1:
        return None  # 必须恰有一个三角形子路径
    head_index = triangle_indices[0]
    head = subpaths[head_index]
    shaft = subpaths[1 - head_index]  # 另一子路径即线体
    # 线体顶点须 >=4，且线体与头的有符号面积符号相反(环绕方向相反)
    if len(shaft) < 4 or _signed_area(head) * _signed_area(shaft) <= 0:
        return None
    return _make_arrow_group(obj, shaft, head)


def _bbox_distance(first: Sequence[float], second: Sequence[float]) -> float:
    """计算两个轴对齐包围盒之间的最近距离(相交/包含时为 0)。

    分别在 x、y 轴上取两盒的间隙(负则截为 0)，再取欧氏合成。用于分离箭头的邻近判定。
    """
    dx = max(float(first[0]) - float(second[2]), float(second[0]) - float(first[2]), 0.0)
    dy = max(float(first[1]) - float(second[3]), float(second[1]) - float(first[3]), 0.0)
    return math.hypot(dx, dy)


def _separate_arrow_group(
    shaft_source: Mapping[str, Any], head_source: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """识别“分离型”箭头：线体与三角形头是两个独立对象。

    判定：线体须为 freeform 且与头同填充 -> 线体恰含 1 个子路径且顶点 >=4 ->
    头能解析出 3 顶点三角形 -> 组装 -> 再做方向一致性校验：
    三角形应“背对”线体末端指出。取离线体末端最近的三角形边为底边(base_edge)，
    对顶点为尖端(tip)。用线体末段方向向量与“底边中点->尖端”方向向量的夹角余弦
    (点积/模长)判断是否同向(>=0.4)，且线体末端到底边中点距离不宜过大，方视为有效箭头。
    """
    if shaft_source.get("type") != "freeform" or not _same_fill(shaft_source, head_source):
        return None
    shaft_subpaths = _split_linear_subpaths(shaft_source.get("commands", []))
    head = _triangle_points(head_source)
    if shaft_subpaths is None or len(shaft_subpaths) != 1 or head is None:
        return None
    shaft = shaft_subpaths[0]
    if len(shaft) < 4:
        return None
    converted = _make_arrow_group(
        shaft_source, shaft, head, head_source=head_source
    )
    if converted is None:
        return None

    # Confirm that the triangle points away from the recovered shaft endpoint.
    # 中文：确认三角形确实从线体末端向外指出(方向一致性校验)。
    component, _ = converted
    centerline = [
        list(command["points"][0])
        for command in component["objects"][0]["commands"]
    ]
    endpoint = np.asarray(centerline[-1], dtype=float)  # 线体末端(朝向头的一端)
    previous = np.asarray(centerline[-2], dtype=float)  # 末段前一点，用于求末段方向
    triangle = np.asarray(head, dtype=float)
    # 离线体末端最近的三角形边即“底边”
    base_edge = min(
        ((index, (index + 1) % 3) for index in range(3)),
        key=lambda pair: float(
            np.linalg.norm(endpoint - np.mean(triangle[list(pair)], axis=0))
        ),
    )
    tip_index = next(index for index in range(3) if index not in base_edge)  # 对顶点=尖端
    base = np.mean(triangle[list(base_edge)], axis=0)  # 底边中点
    shaft_direction = endpoint - previous  # 线体末段方向向量
    head_direction = triangle[tip_index] - base  # 箭头头指向(底边中点->尖端)
    denominator = float(np.linalg.norm(shaft_direction) * np.linalg.norm(head_direction))
    # 方向余弦 <0.4(夹角过大)则不认为箭头由该线体指出
    if denominator <= 1e-9 or float(np.dot(shaft_direction, head_direction) / denominator) < 0.4:
        return None
    head_diagonal = max(_distance(a, b) for a, b in zip(head, head[1:] + head[:1]))
    # 线体末端与底边中点须足够贴近，否则头与线体衔接不上
    if float(np.linalg.norm(endpoint - base)) > max(2.0, 0.8 * head_diagonal):
        return None
    return converted


def group_compound_arrows(scene: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """模块主入口：扫描场景，把复合型与分离型箭头都转换为 PowerPoint 分组。

    参数 scene：包含 objects(图形对象) 与 components(已有分组) 的场景字典。
    流程：
      1) 先逐个尝试复合型识别(_arrow_group)，命中者移入 components，未命中留在 objects；
      2) 再对剩余对象两两配对，寻找“同色、z 序接近、包围盒邻近”的线体+三角形，
         用 _separate_arrow_group 校验并生成候选提案(proposals)，附带匹配分数；
      3) 按分数贪心选取互不冲突(不复用同一对象 id)的提案落地为分组；
      4) 从 objects 中移除已被用掉的对象，写回 components。
    返回 (更新后的场景, 汇总信息字典[含分组数量与逐条记录])。
    """
    result = deepcopy(scene)
    objects: list[dict[str, Any]] = []
    components = list(result.get("components", []))
    records: list[dict[str, Any]] = []
    for obj in result.get("objects", []):
        converted = _arrow_group(obj)  # 尝试复合型识别
        if converted is None:
            objects.append(obj)  # 非箭头，原样保留
            continue
        component, record = converted
        components.append(component)
        records.append(record)

    # PDF producers may emit the same visual arrow as two adjacent paint
    # operations: one filled shaft polygon and one triangle.  Pair only
    # geometrically compatible, same-color, nearby objects, then preserve the
    # triangle as its own editable child of the PowerPoint group.
    # 中文：某些 PDF 会把同一箭头拆成相邻两次绘制(填充线体多边形 + 三角形)。
    # 仅对几何兼容、同色、邻近的对象配对，并把三角形保留为分组内独立可编辑子对象。
    proposals: list[
        tuple[float, str, str, dict[str, Any], dict[str, Any]]
    ] = []
    for shaft_source in objects:
        if shaft_source.get("type") != "freeform":
            continue
        shaft_box = shaft_source.get("bbox", [0.0, 0.0, 0.0, 0.0])
        for head_source in objects:
            # 跳过自身，以及无法解析为三角形的候选头
            if shaft_source is head_source or _triangle_points(head_source) is None:
                continue
            # z 序相差过大(>4)则不属于同一次绘制，跳过
            if abs(float(shaft_source.get("z", 0.0)) - float(head_source.get("z", 0.0))) > 4.0:
                continue
            head_box = head_source.get("bbox", [0.0, 0.0, 0.0, 0.0])
            head_diagonal = math.hypot(
                float(head_box[2]) - float(head_box[0]),
                float(head_box[3]) - float(head_box[1]),
            )
            box_distance = _bbox_distance(shaft_box, head_box)
            # 包围盒间距须小于阈值(与头对角线成比例)，否则不相邻
            if box_distance > max(2.0, 0.25 * head_diagonal):
                continue
            converted = _separate_arrow_group(shaft_source, head_source)
            if converted is None:
                continue
            component, record = converted
            # 匹配分数：z 序差(权重10)加包围盒间距，越小越优
            score = (
                10.0
                * abs(
                    float(shaft_source.get("z", 0.0))
                    - float(head_source.get("z", 0.0))
                )
                + box_distance
            )
            proposals.append(
                (
                    score,
                    str(shaft_source.get("id")),
                    str(head_source.get("id")),
                    component,
                    record,
                )
            )

    # 贪心配对：按分数(及 id)排序，每个对象至多参与一次分组，避免冲突
    used_ids: set[str] = set()
    for _, shaft_id, head_id, component, record in sorted(
        proposals, key=lambda item: (item[0], item[1], item[2])
    ):
        if shaft_id in used_ids or head_id in used_ids:
            continue  # 线体或头已被更优提案占用
        used_ids.update((shaft_id, head_id))
        components.append(component)
        records.append(record)
    if used_ids:
        # 移除已成组的源对象
        objects = [obj for obj in objects if str(obj.get("id")) not in used_ids]
    result["objects"] = objects
    result["components"] = components
    return result, {
        "format": "grouped-compound-arrow-v1",
        "grouped_arrow_count": len(records),
        "records": records,
    }
