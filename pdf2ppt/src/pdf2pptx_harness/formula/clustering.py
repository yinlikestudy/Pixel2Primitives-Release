"""Spatial clustering for vector-path formula fragments."""
# 中文模块概述：
# 本模块负责对“公式的矢量路径碎片”进行空间聚类（spatial clustering）。
# 公式在 PDF 中往往由许多细小的矢量绘制片段组成（如笔画、符号、分数线等），
# 需要把在空间上邻近/同一行/上下堆叠的片段归为同一个公式区域，再据此渲染。
# 核心手段：
#   - 包围盒(bbox)：用 (x0, y0, x1, y1) 描述每个片段的矩形范围（PDF 坐标系，单位为点 pt）。
#   - 邻近判定：基于水平/垂直间距(gap)与重叠(overlap)判断两个 bbox 是否应归为一组。
#   - 并查集(Union-Find)：把有邻接关系的片段传递地合并到同一簇。
#   - 均匀网格空间索引：避免 O(n^2) 两两比较，只比较落在相同网格单元的片段。

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
from statistics import median
from typing import Iterable, Sequence


# 包围盒类型别名：四元组 (x0, y0, x1, y1)。
BBox = tuple[float, float, float, float]


@dataclass(frozen=True)
class FormulaCluster:
    """A formula region and the source drawing indices it owns."""

    # 中文说明：表示一个公式区域（一个聚类簇）。
    # bbox：该簇合并后的整体包围盒；
    # source_indices：属于该簇的源绘制片段的索引（指向输入 boxes 的下标）。
    bbox: BBox
    source_indices: tuple[int, ...]


class _UnionFind:
    # 中文说明：并查集数据结构，用于把有邻接关系的片段合并成连通分量（即聚类簇）。
    def __init__(self, size: int) -> None:
        self.parents = list(range(size))  # 每个元素初始各自为根
        self.ranks = [0] * size  # 按秩合并所用的秩（近似树高）
        self.union_count = 0  # 记录成功合并的次数（用于审计）

    def find(self, index: int) -> int:
        # 查找根节点，并做路径压缩以加速后续查询。
        parent = self.parents[index]
        if parent != index:
            self.parents[index] = self.find(parent)
        return self.parents[index]

    def union(self, first: int, second: int) -> bool:
        # 合并两个元素所在集合；若本已同根则返回 False（不计入合并次数）。
        first_root = self.find(first)
        second_root = self.find(second)
        if first_root == second_root:
            return False
        # 按秩合并：把较矮的树挂到较高的树下，保持树平衡。
        if self.ranks[first_root] < self.ranks[second_root]:
            first_root, second_root = second_root, first_root
        self.parents[second_root] = first_root
        if self.ranks[first_root] == self.ranks[second_root]:
            self.ranks[first_root] += 1
        self.union_count += 1
        return True


def normalize_bbox(box: Sequence[float]) -> BBox:
    """Validate and normalize a four-number, non-empty rectangle."""

    # 中文说明：校验并规范化一个包围盒。要求恰好 4 个数、均为有限值、且面积为正
    # （x1>x0 且 y1>y0）。返回 float 四元组。
    if len(box) != 4:
        raise ValueError(f"bbox must contain four values, got {len(box)}")
    values = tuple(float(value) for value in box)
    if not all(math.isfinite(value) for value in values):
        raise ValueError(f"bbox contains a non-finite value: {box!r}")
    x0, y0, x1, y1 = values
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"bbox must have positive area: {box!r}")
    return values


def union_bbox(boxes: Iterable[BBox]) -> BBox:
    # 中文说明：计算多个包围盒的并集（外接矩形）——取所有盒子的最小 x0/y0 与最大 x1/y1。
    materialized = list(boxes)
    if not materialized:
        raise ValueError("cannot union an empty bbox collection")
    return (
        min(box[0] for box in materialized),
        min(box[1] for box in materialized),
        max(box[2] for box in materialized),
        max(box[3] for box in materialized),
    )


def _gap(first_min: float, first_max: float, second_min: float, second_max: float) -> float:
    # 计算两个一维区间之间的“间隙”：若相交则为 0，否则为两区间的最近距离。
    return max(0.0, max(first_min, second_min) - min(first_max, second_max))


def _overlap(first_min: float, first_max: float, second_min: float, second_max: float) -> float:
    # 计算两个一维区间的“重叠长度”：不相交则为 0。
    return max(0.0, min(first_max, second_max) - max(first_min, second_min))


def _formula_neighbors(
    first: BBox,
    second: BBox,
    *,
    horizontal_gap_pt: float,
    vertical_gap_pt: float,
) -> bool:
    # 中文说明：判断两个公式片段的包围盒是否互为“邻居”（应归为同一公式）。
    # 分别计算水平/垂直方向的间隙与重叠，并结合各自的宽高来做相对比例判定。
    horizontal_gap = _gap(first[0], first[2], second[0], second[2])
    vertical_gap = _gap(first[1], first[3], second[1], second[3])
    vertical_overlap = _overlap(first[1], first[3], second[1], second[3])
    horizontal_overlap = _overlap(first[0], first[2], second[0], second[2])
    first_height = max(1e-9, first[3] - first[1])  # 防止除零的下限保护
    second_height = max(1e-9, second[3] - second[1])
    first_width = max(1e-9, first[2] - first[0])
    second_width = max(1e-9, second[2] - second[0])
    # 同一行：水平间隙足够小，且垂直方向重叠占较矮者高度 ≥20%（即大致在同一水平带内）。
    same_line = (
        horizontal_gap <= horizontal_gap_pt
        and vertical_overlap / min(first_height, second_height) >= 0.2
    )
    # 上下堆叠（如分式、上下标）：垂直间隙足够小，且水平重叠占较窄者宽度 ≥15%（列对齐）。
    stacked_math = (
        vertical_gap <= vertical_gap_pt
        and horizontal_overlap / min(first_width, second_width) >= 0.15
    )
    # 满足其一即视为邻居。
    return same_line or stacked_math


def _cell_size(boxes: Sequence[BBox], horizontal_gap_pt: float, vertical_gap_pt: float) -> tuple[float, float]:
    """Choose stable grid cells without depending on the page dimensions."""

    # 中文说明：为均匀网格空间索引选择稳定的单元格尺寸，且不依赖页面整体尺寸。
    # 取“间距阈值的 2 倍”与“片段宽/高中位数的 2 倍”的较大者（并有 1.0 的下限），
    # 使单元格既不至于太小（导致索引失效），也能覆盖典型片段与间距。
    widths = [box[2] - box[0] for box in boxes]
    heights = [box[3] - box[1] for box in boxes]
    return (
        max(1.0, horizontal_gap_pt * 2.0, median(widths) * 2.0),
        max(1.0, vertical_gap_pt * 2.0, median(heights) * 2.0),
    )


def _grid_cells(box: BBox, cell_width: float, cell_height: float) -> Iterable[tuple[int, int]]:
    # 中文说明：枚举一个包围盒覆盖到的所有网格单元坐标 (x_cell, y_cell)。
    x_start = math.floor(box[0] / cell_width)
    # Include the boundary cell: padded clusters that touch exactly must be
    # candidates for the post-padding merge.
    # 含右/下边界单元：这样“恰好相接”的加边后簇也能成为合并候选，避免漏合并。
    x_end = math.floor(box[2] / cell_width)
    y_start = math.floor(box[1] / cell_height)
    y_end = math.floor(box[3] / cell_height)
    for x_cell in range(x_start, x_end + 1):
        for y_cell in range(y_start, y_end + 1):
            yield x_cell, y_cell


def _candidate_pairs(
    boxes: Sequence[BBox],
    *,
    expand_x: float,
    expand_y: float,
) -> tuple[set[tuple[int, int]], dict[str, float | int]]:
    # 中文说明：见下方 docstring；expand_x/expand_y 为盒子向外扩张量（把间距阈值并入几何）。
    """Return local candidate pairs using a uniform-grid spatial index.

    The old implementation examined every possible pair. Here each expanded
    rectangle is compared only with rectangles sharing a spatial cell. The
    exact relation is still checked by the caller, so the grid cannot create a
    false union.
    """

    # 中文说明：用均匀网格空间索引返回“候选配对”，避免 O(n^2) 两两比较。
    # 做法：把每个盒子先向外扩张 (expand_x, expand_y)（相当于把间距阈值并入盒子），
    # 只将与之共享同一网格单元的、之前已入网格的盒子作为候选。
    # 注意：网格只做“粗筛”，精确的邻接关系仍由调用方复核，因此网格不会造成误合并。
    if not boxes:
        return set(), {"cell_width_pt": 0.0, "cell_height_pt": 0.0, "occupied_cell_count": 0}
    cell_width, cell_height = _cell_size(boxes, expand_x, expand_y)
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)  # 网格单元 -> 已放入的盒子下标
    pairs: set[tuple[int, int]] = set()
    for index, box in enumerate(boxes):
        # 将盒子向四周扩张，把间距阈值折算进几何范围。
        expanded = (
            box[0] - expand_x,
            box[1] - expand_y,
            box[2] + expand_x,
            box[3] + expand_y,
        )
        prior: set[int] = set()
        cells = tuple(_grid_cells(expanded, cell_width, cell_height))
        # 收集所有落入这些单元、且此前已登记的盒子作为候选邻居。
        for cell in cells:
            prior.update(grid[cell])
        pairs.update((other, index) for other in prior)
        # 再把当前盒子登记到它覆盖的所有单元，供后续盒子查询。
        for cell in cells:
            grid[cell].append(index)
    return pairs, {
        "cell_width_pt": cell_width,
        "cell_height_pt": cell_height,
        "occupied_cell_count": len(grid),
    }


def cluster_formula_records(
    boxes: Sequence[Sequence[float]],
    *,
    horizontal_gap_pt: float = 5.0,
    vertical_gap_pt: float = 2.0,
) -> tuple[list[FormulaCluster], dict[str, object]]:
    """Group same-line and vertically stacked formula drawing boxes."""

    # 中文说明：主聚类入口。把“同一行”与“上下堆叠”的公式绘制盒归为若干簇。
    # 参数 horizontal_gap_pt / vertical_gap_pt 为水平/垂直方向的间距阈值（单位 pt）。
    # 返回：聚类簇列表 + 审计字典（含各类统计量，便于调试与可复现）。
    if horizontal_gap_pt < 0 or vertical_gap_pt < 0:
        raise ValueError("formula clustering gaps must be non-negative")
    normalized = [normalize_bbox(box) for box in boxes]
    # 第一步：用网格索引粗筛候选配对（扩张量取间距阈值）。
    candidates, grid_audit = _candidate_pairs(
        normalized,
        expand_x=horizontal_gap_pt,
        expand_y=vertical_gap_pt,
    )
    union_find = _UnionFind(len(normalized))
    relation_count = 0
    # 第二步：对候选配对逐一做精确邻接判定，命中则并入同一簇。
    # 排序候选以获得确定性的合并顺序（结果可复现）。
    for first_index, second_index in sorted(candidates):
        if _formula_neighbors(
            normalized[first_index],
            normalized[second_index],
            horizontal_gap_pt=horizontal_gap_pt,
            vertical_gap_pt=vertical_gap_pt,
        ):
            relation_count += 1
            union_find.union(first_index, second_index)

    # 第三步：按并查集的根把各片段分组，形成连通分量。
    groups: dict[int, list[int]] = defaultdict(list)
    for index in range(len(normalized)):
        groups[union_find.find(index)].append(index)
    # 每个分组合并成一个簇：整体包围盒 = 组内所有盒子的并集。
    clusters = [
        FormulaCluster(
            bbox=union_bbox(normalized[index] for index in indices),
            source_indices=tuple(sorted(indices)),
        )
        for indices in groups.values()
    ]
    # 按 (y0, x0, y1, x1) 排序，得到稳定的自上而下、自左而右顺序。
    clusters.sort(key=lambda cluster: (cluster.bbox[1], cluster.bbox[0], cluster.bbox[3], cluster.bbox[2]))
    audit: dict[str, object] = {
        "algorithm": "uniform_grid_union_find",
        "input_bbox_count": len(normalized),
        "all_pair_count": len(normalized) * (len(normalized) - 1) // 2,  # 朴素两两比较的总对数（对照）
        "candidate_pair_count": len(candidates),  # 网格粗筛后的候选对数
        "neighbor_pair_count": relation_count,  # 精确判定命中的邻接对数
        "union_count": union_find.union_count,
        "cluster_count": len(clusters),
        "horizontal_gap_pt": horizontal_gap_pt,
        "vertical_gap_pt": vertical_gap_pt,
        **grid_audit,
    }
    return clusters, audit


def cluster_formula_boxes(
    boxes: Sequence[Sequence[float]],
    *,
    horizontal_gap_pt: float = 5.0,
    vertical_gap_pt: float = 2.0,
) -> list[list[float]]:
    """Compatibility API returning only clustered bounding boxes."""

    # 中文说明：兼容旧接口的封装，只返回聚类后的包围盒列表（丢弃源索引与审计）。
    clusters, _ = cluster_formula_records(
        boxes,
        horizontal_gap_pt=horizontal_gap_pt,
        vertical_gap_pt=vertical_gap_pt,
    )
    return [list(cluster.bbox) for cluster in clusters]


def pad_and_merge_clusters(
    clusters: Sequence[FormulaCluster],
    *,
    page_bbox: Sequence[float],
    padding_pt: float,
) -> tuple[list[FormulaCluster], dict[str, int | float | str]]:
    # 中文说明：对聚类结果做“加边距 + 相交合并”的后处理，返回合并后簇与审计字典。
    """Pad clusters, then merge intersecting regions transitively.

    Merging after padding guarantees that one source drawing belongs to a
    single rendered overlay even when independently clustered regions acquire
    overlapping render clips.
    """

    # 中文说明：先给每个簇加“外边距(padding)”，再把相交的簇传递地合并。
    # 目的：加边距会用于渲染时的裁剪区域，若两个原本独立的簇加边后裁剪区相交，
    # 就必须合并，以确保同一个源绘制片段只归属于单一渲染叠加层（避免重复/割裂）。
    # 参数：page_bbox 用于把加边后的盒子夹紧在页面范围内；padding_pt 为外扩量(pt)。
    if padding_pt < 0:
        raise ValueError("formula padding must be non-negative")
    page = normalize_bbox(page_bbox)
    padded: list[BBox] = []
    for cluster in clusters:
        box = cluster.bbox
        # 四周外扩 padding_pt，并用页面边界夹紧（不超出页面）。
        padded.append(
            (
                max(page[0], box[0] - padding_pt),
                max(page[1], box[1] - padding_pt),
                min(page[2], box[2] + padding_pt),
                min(page[3], box[3] + padding_pt),
            )
        )
    # 用网格索引找候选对；此处不再扩张（expand=0），因为边距已加进盒子本身。
    candidates, _ = _candidate_pairs(padded, expand_x=0.0, expand_y=0.0)
    union_find = _UnionFind(len(padded))
    intersection_count = 0
    for first_index, second_index in sorted(candidates):
        first, second = padded[first_index], padded[second_index]
        # 矩形相交判定：在 x、y 两个方向上区间都有交叠（含相接边界）即相交。
        intersects = (
            min(first[2], second[2]) >= max(first[0], second[0])
            and min(first[3], second[3]) >= max(first[1], second[1])
        )
        if intersects:
            intersection_count += 1
            union_find.union(first_index, second_index)

    # 按并查集根分组，得到合并后的簇。
    groups: dict[int, list[int]] = defaultdict(list)
    for index in range(len(padded)):
        groups[union_find.find(index)].append(index)
    merged: list[FormulaCluster] = []
    for indices in groups.values():
        merged.append(
            FormulaCluster(
                bbox=union_bbox(padded[index] for index in indices),  # 合并后整体包围盒
                source_indices=tuple(
                    sorted(
                        # 汇总组内各原簇的源片段索引并去重，保证片段归属唯一。
                        {
                            source_index
                            for index in indices
                            for source_index in clusters[index].source_indices
                        }
                    )
                ),
            )
        )
    # 同样按 (y0, x0, y1, x1) 排序，输出稳定顺序。
    merged.sort(key=lambda cluster: (cluster.bbox[1], cluster.bbox[0], cluster.bbox[3], cluster.bbox[2]))
    return merged, {
        "algorithm": "padded_intersection_uniform_grid_union_find",
        "input_cluster_count": len(clusters),
        "candidate_pair_count": len(candidates),
        "intersecting_pair_count": intersection_count,
        "union_count": union_find.union_count,
        "output_cluster_count": len(merged),
        "padding_pt": padding_pt,
    }
