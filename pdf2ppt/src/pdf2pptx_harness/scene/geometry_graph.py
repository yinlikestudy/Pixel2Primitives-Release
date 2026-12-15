"""Extract a PDF page into a serializable geometry graph.

The graph deliberately separates physical PDF primitives from semantic groups.
It is therefore useful both as an audit artifact and as input to the Codex
review protocol for labels, arrows, panels and other higher-level objects.

中文模块概述：
本模块把单个 PDF 页面提取成一张“可序列化的几何图（geometry graph）”。
它借助 PyMuPDF（fitz）读取页面中的三类物理图元——矢量路径（path，由
line/cubic/rect/quad 等路径命令构成）、文本（text）与位图图像（image），
并把每个图元描述成一个带有包围盒（bbox）、绘制顺序（z）、几何数据与样式
（颜色、描边、透明度等）的节点（node）。在此基础上再用空间网格构建节点之间
的“邻接/重叠/包含”关系边（edge）。

设计上刻意把“物理 PDF 图元”与“语义分组（如标签、箭头、面板等更高层对象）”
分离：本模块只负责物理层的忠实提取，输出既可作为审计产物，也可作为后续
语义识别流程的输入。最终产物包括 geometry_graph.json（几何图）、
source.png（页面预览）以及 review_overlay.png（带编号标注的复核叠加图）。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

import fitz
from PIL import Image, ImageDraw, ImageFont


def _number(value: float) -> float:
    """把数值统一转为浮点并保留 4 位小数，避免序列化出现冗长的浮点误差。"""
    return round(float(value), 4)


def _point(value: fitz.Point | Iterable[float]) -> list[float]:
    """把一个二维点（fitz.Point 或可迭代的 x, y）规整为 [x, y] 列表。"""
    x, y = value
    return [_number(x), _number(y)]


def _rect(value: fitz.Rect | Iterable[float]) -> list[float]:
    """把矩形/包围盒规整为 [x0, y0, x1, y1]（左上、右下两角）列表。"""
    x0, y0, x1, y1 = value
    return [_number(x0), _number(y0), _number(x1), _number(y1)]


def _color(value: Any) -> list[float] | None:
    """把 PyMuPDF 各种颜色表示统一成 0~1 的 RGB 三元组（无颜色则返回 None）。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # PyMuPDF text traces sometimes return a packed gray or RGB integer.
        # PyMuPDF 的文本 trace 有时返回打包成整数的灰度或 RGB 值。
        if isinstance(value, int) and value > 1:
            # 大于 1 的整数视为 0xRRGGBB 打包色，按位拆出 R、G、B 再归一化到 0~1。
            return [((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255]
        # 否则视为灰度值，复制成三通道灰色。
        return [float(value)] * 3
    values = [float(item) for item in value]
    if len(values) == 1:
        # 单分量即灰度，扩展成 RGB。
        return values * 3
    if len(values) >= 3:
        # 取前三个分量作为 RGB（忽略可能存在的 alpha 或 CMYK 多余分量）。
        return values[:3]
    return None


def _path_commands(items: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """把 PyMuPDF 绘图项列表解析成结构化的路径命令列表。

    PyMuPDF 用元组表示每条路径命令，首元素为操作符：
    "l" 直线、"c" 三次贝塞尔曲线、"re" 矩形、"qu" 四边形（quad）。
    本函数将它们转换为带有起止点/控制点的字典，便于序列化与复核。
    """
    commands: list[dict[str, Any]] = []
    for item in items:
        operator = item[0]
        if operator == "l":
            # 直线：item[1] 起点、item[2] 终点。
            commands.append({"op": "line", "from": _point(item[1]), "to": _point(item[2])})
        elif operator == "c":
            # 三次贝塞尔曲线：起点、两个控制点、终点。
            commands.append(
                {
                    "op": "cubic",
                    "from": _point(item[1]),
                    "control1": _point(item[2]),
                    "control2": _point(item[3]),
                    "to": _point(item[4]),
                }
            )
        elif operator == "re":
            # 矩形：item[1] 为 fitz.Rect。
            commands.append({"op": "rect", "rect": _rect(item[1])})
        elif operator == "qu":
            # 四边形（quad）：取其四个角（左上、右上、右下、左下），转为闭合多边形。
            quad = item[1]
            points = [_point(quad.ul), _point(quad.ur), _point(quad.lr), _point(quad.ll)]
            commands.append({"op": "polygon", "points": points, "closed": True})
    return commands


def _bbox_area(bbox: list[float]) -> float:
    """计算包围盒面积（宽、高分别取非负值，退化情形返回 0）。"""
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _intersection(a: list[float], b: list[float]) -> float:
    """计算两个轴对齐包围盒的相交面积（不相交则为 0）。"""
    # 相交宽 = 两右边界较小者 - 两左边界较大者，负数截断为 0；高同理。
    width = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    return width * height


def _distance(a: list[float], b: list[float]) -> float:
    """计算两个轴对齐包围盒之间的最小间隙距离（相交或接触时为 0）。"""
    # dx/dy 分别为水平、垂直方向上的间隙（重叠则为 0），再取欧氏距离。
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def _spatial_edges(nodes: list[dict[str, Any]], page_bbox: list[float]) -> list[dict[str, Any]]:
    """Build a bounded local relation graph without an O(n^2) all-pairs pass.

    用空间网格（uniform grid）构建“局部”关系图，避免 O(n^2) 的两两比较。
    把页面划分成正方形网格，每个节点登记到它覆盖的网格单元；只在同一或相邻
    网格单元内寻找候选节点，从而把比较量控制在局部范围。对每对候选节点计算
    重叠比例与最小间隙距离，据此判定关系类型（near/touches/overlaps/
    contains_or_overlaps），并限制边总数不超过 max_edges。
    """
    width = max(1.0, page_bbox[2] - page_bbox[0])
    height = max(1.0, page_bbox[3] - page_bbox[1])
    cell = max(12.0, min(width, height) / 20.0)  # 网格单元边长：页面较短边的 1/20，且不小于 12pt
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)  # 网格单元 -> 落入其中的节点下标
    edges: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()  # 已处理过的节点对，避免重复建边
    max_edges = 50_000

    for index, node in enumerate(nodes):
        bbox = node["bbox"]
        # 把包围盒四角映射到网格坐标，得到它覆盖的网格单元范围。
        x0 = math.floor(bbox[0] / cell)
        y0 = math.floor(bbox[1] / cell)
        x1 = math.floor(bbox[2] / cell)
        y1 = math.floor(bbox[3] / cell)
        # Very large background objects should not occupy thousands of cells.
        # 超大背景对象若逐格登记会占用成千上万个网格单元，改为只登记其中心格。
        if (x1 - x0 + 1) * (y1 - y0 + 1) > 400:
            cells = [(math.floor((bbox[0] + bbox[2]) / 2 / cell), math.floor((bbox[1] + bbox[3]) / 2 / cell))]
        else:
            cells = [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

        # 收集候选：本节点所占单元及其 3x3 邻域内已登记的节点。
        candidates: set[int] = set()
        for x, y in cells:
            for gx in range(x - 1, x + 2):
                for gy in range(y - 1, y + 2):
                    candidates.update(grid.get((gx, gy), ()))
        for other_index in candidates:
            pair = (other_index, index)
            if pair in seen:
                continue
            seen.add(pair)
            other = nodes[other_index]
            other_bbox = other["bbox"]
            overlap = _intersection(bbox, other_bbox)  # 两包围盒相交面积
            minimum_area = max(1e-6, min(_bbox_area(bbox), _bbox_area(other_bbox)))  # 取较小者作分母，防除零
            overlap_ratio = overlap / minimum_area  # 重叠比例（相对较小盒的占比）
            distance = _distance(bbox, other_bbox)  # 最小间隙距离
            near_limit = max(2.0, 0.012 * math.hypot(width, height))  # “邻近”阈值：约页面对角线的 1.2%
            if not overlap and distance > near_limit:
                # 既不重叠、又超出邻近阈值：视为无关系，跳过。
                continue
            # 依据重叠比例/距离由强到弱判定关系类型。
            relation = "near"
            if overlap_ratio >= 0.9:
                relation = "contains_or_overlaps"  # 几乎完全覆盖：包含或高度重叠
            elif overlap_ratio >= 0.1:
                relation = "overlaps"  # 部分重叠
            elif distance <= 0.75:
                relation = "touches"  # 几乎贴合：接触
            edges.append(
                {
                    "source": other["id"],
                    "target": node["id"],
                    "relation": relation,
                    "distance": _number(distance),
                    "overlap_ratio": round(overlap_ratio, 4),
                }
            )
            if len(edges) >= max_edges:
                return edges  # 边数超过上限，提前返回以控制规模
        # 处理完当前节点后再把它登记进网格，保证每对只在后来者一侧建立。
        for key in cells:
            grid[key].append(index)
    return edges


def _save_image_asset(
    doc: fitz.Document, xref: int, asset_dir: Path, soft_mask_xref: int = 0
) -> dict[str, Any] | None:
    """把 PDF 中某个图像对象（按 xref 引用）抽取并落盘为图片资源。

    参数：
        doc: 打开的 PDF 文档。
        xref: 图像对象的交叉引用号（<=0 表示无效/内联图像）。
        asset_dir: 资源输出目录（约定为 graph 同级的 assets/）。
        soft_mask_xref: 关联的软蒙版（透明通道）对象号，>0 时合成 alpha。
    返回：图片资源的元信息字典（相对路径、xref、sha256、像素尺寸、扩展名），
        无法抽取时返回 None。
    """
    if xref <= 0:
        return None
    try:
        payload = doc.extract_image(xref)
    except Exception:
        return None
    data = payload.get("image")
    if not data:
        return None
    extension = payload.get("ext", "bin")
    if soft_mask_xref > 0:
        # 存在软蒙版时，把基础图与蒙版合成为带透明通道的 PNG。
        try:
            base = fitz.Pixmap(doc, xref)
            if base.alpha:
                base = fitz.Pixmap(base, 0)  # 去掉已有 alpha 再与蒙版合成
            mask = fitz.Pixmap(doc, soft_mask_xref)
            data = fitz.Pixmap(base, mask).tobytes("png")
            extension = "png"
        except Exception:
            pass
    if extension.lower() not in {"png", "jpg", "jpeg", "gif", "tif", "tiff"}:
        # 非常见位图格式（如某些专有色彩空间），统一转码为 PNG。
        try:
            data = fitz.Pixmap(doc, xref).tobytes("png")
            extension = "png"
        except Exception:
            return None
    digest = hashlib.sha256(data).hexdigest()  # 用内容哈希去重并命名，相同图片只存一份
    path = asset_dir / f"image_xref{xref}_{digest[:16]}.{extension}"
    if not path.exists():
        path.write_bytes(data)
    return {
        # The graph is stored beside ``assets/``. Keep this relative contract
        # intact so copied runs never retain an experiment-machine path.
        # 图与 assets/ 同级存放；这里刻意用相对路径，保证运行结果拷贝到别处时
        # 不会残留实验机器上的绝对路径。
        "path": (Path("assets") / path.name).as_posix(),
        "xref": xref,
        "sha256": digest,
        "width_px": payload.get("width"),
        "height_px": payload.get("height"),
        "extension": extension,
    }


def _save_inline_image_asset(
    info: dict[str, Any], blocks: list[dict[str, Any]], asset_dir: Path
) -> dict[str, Any] | None:
    """Recover xref=0 placements from raw image blocks, including soft masks.

    Match source block number AND placement geometry; never treat xref=0 as
    a shared asset identity. Virtual/unmatched records remain diagnostics.
    """
    matches = [
        block for block in blocks
        if block.get("number") == info.get("number")
        and block.get("width") == info.get("width")
        and block.get("height") == info.get("height")
        and len(block.get("bbox", ())) == 4
        and all(abs(float(a) - float(b)) < 0.01
                for a, b in zip(block["bbox"], info["bbox"]))
    ]
    if len(matches) != 1 or not matches[0].get("image"):
        return None
    block = matches[0]
    try:
        base = fitz.Pixmap(block["image"])
        if base.colorspace is None:
            return None
        if base.colorspace.n not in (1, 3):
            base = fitz.Pixmap(fitz.csRGB, base)
        if block.get("mask"):
            if base.alpha:
                base = fitz.Pixmap(base, 0)
            base = fitz.Pixmap(base, fitz.Pixmap(block["mask"]))
        elif info.get("has-mask") and not base.alpha:
            return None  # Do not silently replace transparency with opaque pixels.
        data = base.tobytes("png")
    except (ValueError, RuntimeError):
        return None
    digest = hashlib.sha256(data).hexdigest()
    path = asset_dir / f"image_inline_{digest[:16]}.png"
    if not path.exists():
        path.write_bytes(data)
    return {
        "path": (Path("assets") / path.name).as_posix(),
        "xref": 0,
        "source_block_number": block["number"],
        "extraction_method": "rawdict_inline_image",
        "sha256": digest,
        "width_px": base.width,
        "height_px": base.height,
        "extension": "png",
    }


def extract_page_graph(
    pdf_path: Path,
    output_dir: Path,
    page_number: int = 0,
    preview_scale: float = 2.0,
) -> dict[str, Any]:
    """Extract one PDF page and write graph, assets and review overview files.

    提取单个 PDF 页面，生成并写出：几何图 JSON、图像资源、页面预览与复核叠加图。
    流程：依次提取矢量路径节点、文本节点、图像节点，按绘制顺序 z 排序后构建
    空间关系边，再汇总页面信息与统计量，最后落盘 geometry_graph.json、
    source.png 与 review_overlay.png。

    参数：
        pdf_path: 输入 PDF 路径。
        output_dir: 输出目录。
        page_number: 页码（从 0 开始）。
        preview_scale: 预览位图的渲染放大倍数。
    返回：完整的几何图字典。
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    asset_dir = output_dir / "assets"
    asset_dir.mkdir(exist_ok=True)

    with fitz.open(pdf_path) as doc:
        if not doc.is_pdf:
            raise ValueError(f"not a real PDF: {pdf_path}")
        page = doc[page_number]
        page_bbox = _rect(page.rect)
        nodes: list[dict[str, Any]] = []

        # ---- 第一类：矢量绘图路径 ----
        for index, drawing in enumerate(page.get_drawings(extended=False)):
            commands = _path_commands(drawing.get("items", []))
            if not commands:
                continue  # 无可解析命令的绘图跳过
            kind = "path"
            node = {
                "id": f"P{index:05d}",  # 路径节点 id 前缀 P
                "kind": kind,
                "bbox": _rect(drawing["rect"]),
                "z": int(drawing.get("seqno", index)),  # 绘制顺序（越大越靠上）
                "geometry": commands,
                "style": {
                    "paint": drawing.get("type", "s"),  # 绘制方式：s 描边 / f 填充 / fs 两者
                    "fill": _color(drawing.get("fill")),  # 填充色
                    "stroke": _color(drawing.get("color")),  # 描边色
                    "fill_opacity": _number(drawing.get("fill_opacity") or 0.0),
                    "stroke_opacity": _number(drawing.get("stroke_opacity") or 0.0),
                    "stroke_width": _number(drawing.get("width") or 0.0),  # 线宽
                    "line_cap": drawing.get("lineCap"),  # 线端样式
                    "line_join": drawing.get("lineJoin"),  # 折点样式
                    "dashes": drawing.get("dashes"),  # 虚线模式
                    "even_odd": bool(drawing.get("even_odd")),  # 填充规则：奇偶 or 非零环绕
                    "close_path": bool(drawing.get("closePath")),
                    "layer": drawing.get("layer", ""),
                },
            }
            nodes.append(node)

        # ---- 第二类：文本 ----
        text_index = 0
        for trace in page.get_texttrace():
            # Rendering mode 3 is an invisible search/accessibility layer. It
            # must not participate in visible Scene recovery or overlays.
            # 渲染模式 3 是不可见的搜索/无障碍文本层，透明度<=0 亦不可见，
            # 二者都不应参与可见场景重建，跳过。
            if int(trace.get("type", 0)) == 3 or float(trace.get("opacity", 1.0)) <= 0:
                continue
            characters = trace.get("chars", [])
            # 逐字符还原文本；越界或代理区码位用替换符 � 兜底。
            text = "".join(
                chr(item[0])
                if 0 <= item[0] <= 0x10FFFF and not 0xD800 <= item[0] <= 0xDFFF
                else "�"
                for item in characters
            )
            if not text.strip() or not characters:
                continue
            bbox = trace.get("bbox")
            if not bbox:
                # 若无整体包围盒，则由各字符包围盒（item[3]）取并集。
                boxes = [item[3] for item in characters]
                bbox = (
                    min(box[0] for box in boxes), min(box[1] for box in boxes),
                    max(box[2] for box in boxes), max(box[3] for box in boxes),
                )
            nodes.append(
                {
                    "id": f"T{text_index:05d}",  # 文本节点 id 前缀 T
                    "kind": "text",
                    "bbox": _rect(bbox),
                    "z": int(trace.get("seqno", 1_000_000 + text_index)),
                    "text": text,
                    "origin": _point(characters[0][2]),  # 首字符基线起点
                    "style": {
                        "font": trace.get("font", "Arial"),
                        "font_size": _number(trace.get("size", 10.0)),
                        "color": _color(trace.get("color")),
                        "opacity": _number(trace.get("opacity", 1.0)),
                        "flags": int(trace.get("flags", 0)),  # 字体位标志（粗体/斜体等）
                        "direction": _point(trace.get("dir", (1, 0))),  # 文本方向向量
                        "writing_mode": int(trace.get("wmode", 0)),  # 书写模式：0 横排 / 1 竖排
                        "layer": trace.get("layer", ""),
                    },
                }
            )
            text_index += 1

        # ---- 第三类：位图图像 ----
        # get_images(full=True) 每项含 (xref, smask, ...)；建立 xref->软蒙版 映射。
        soft_masks = {int(item[0]): int(item[1]) for item in page.get_images(full=True)}
        assets: dict[int, dict[str, Any] | None] = {}  # xref -> 抽取结果（缓存，避免重复抽取）
        image_blocks = None  # Only load byte payloads if inline placements exist.
        skipped_unextractable_image_placements: list[dict[str, Any]] = []
        for image_index, info in enumerate(page.get_image_info(xrefs=True)):
            xref = int(info.get("xref", 0))
            if xref > 0:
                if xref not in assets:
                    assets[xref] = _save_image_asset(doc, xref, asset_dir, soft_masks.get(xref, 0))
                asset = assets[xref]
            else:
                if image_blocks is None:
                    image_blocks = [b for b in page.get_text("dict")["blocks"]
                                    if b.get("type") == 1]
                asset = _save_inline_image_asset(info, image_blocks, asset_dir)
            # Inline/virtual image records can have xref=0 and no extractable
            # asset. Keeping them as Scene nodes consumes a real bboxlog
            # fill-image slot during z-order matching and shifts every later
            # image. They are diagnostics, not renderable placements.
            # 内联/虚拟图像记录可能 xref=0 且无法抽取资源；若仍当作场景节点，会在
            # z-order 匹配时占掉一个真实的填充图像槽位，导致后续所有图像错位。
            # 因此把它们仅记入诊断信息，而不作为可渲染的图像放置。
            if asset is None:
                skipped_unextractable_image_placements.append(
                    {
                        "source_index": image_index,
                        "xref": xref,
                        "bbox": _rect(info["bbox"]),
                    }
                )
                continue
            node = {
                "id": f"I{image_index:05d}",  # 图像节点 id 前缀 I
                "kind": "image",
                "bbox": _rect(info["bbox"]),
                "z": 2_000_000 + image_index,  # 图像 z 基数最大，默认叠在路径/文本之上
                "transform": [_number(value) for value in info.get("transform", ())],  # 放置变换矩阵
                "asset": asset,
                "style": {
                    "width_px": info.get("width"),
                    "height_px": info.get("height"),
                    "colorspace": info.get("cs-name"),  # 颜色空间名称
                    "bits_per_component": info.get("bpc"),  # 每通道位深
                    "has_mask": bool(info.get("has-mask")),
                },
            }
            nodes.append(node)

        nodes.sort(key=lambda item: (item["z"], item["id"]))  # 按绘制顺序（z）稳定排序
        edges = _spatial_edges(nodes, page_bbox)  # 构建空间关系边

        # 统计裁剪/组等结构信息（extended=True 会额外返回 clip/group 记录）。
        extended = page.get_drawings(extended=True)
        structural = {
            "clip_count": sum(item.get("type") == "clip" for item in extended),  # 裁剪区数量
            "form_or_transparency_group_count": sum(item.get("type") == "group" for item in extended),  # 表单/透明组数量
            "maximum_nesting_level": max((int(item.get("level", 0)) for item in extended), default=0),  # 最大嵌套层级
        }
        graph = {
            "schema_version": 1,
            "source_pdf": pdf_path.name,
            "page_number": page_number + 1,  # 对外用 1 起始的页码
            "page": {
                "bbox_pt": page_bbox,
                "width_pt": _number(page.rect.width),
                "height_pt": _number(page.rect.height),
                "rotation": page.rotation,
            },
            "statistics": {
                "node_count": len(nodes),
                "path_count": sum(item["kind"] == "path" for item in nodes),
                "text_count": sum(item["kind"] == "text" for item in nodes),
                "image_placement_count": sum(item["kind"] == "image" for item in nodes),
                "skipped_unextractable_image_placement_count": len(
                    skipped_unextractable_image_placements
                ),
                "edge_count": len(edges),
                **structural,
            },
            "nodes": nodes,
            "edges": edges,
            "diagnostics": {
                "skipped_unextractable_image_placements": skipped_unextractable_image_placements,
            },
        }

        graph_path = output_dir / "geometry_graph.json"
        graph_path.write_text(json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 按放大倍数渲染页面预览位图（不含 alpha 通道）。
        pixmap = page.get_pixmap(matrix=fitz.Matrix(preview_scale, preview_scale), alpha=False)
        preview_path = output_dir / "source.png"
        pixmap.save(preview_path)
        # 在预览图上叠加带编号的节点方框，生成复核用叠加图。
        _write_numbered_overlay(preview_path, output_dir / "review_overlay.png", nodes, preview_scale)
        return graph


def _write_numbered_overlay(
    source_path: Path,
    output_path: Path,
    nodes: list[dict[str, Any]],
    scale: float,
) -> None:
    """在页面预览图上为各节点画出带编号的包围盒，生成人工复核叠加图。

    参数 scale 为预览渲染倍数（几何坐标为 pt，需乘以 scale 转到像素）。
    路径节点数量可能极多，仅挑选面积最大的 200 个绘制以保持可读性；
    文本与图像节点始终绘制。不同类型用不同颜色区分。
    """
    image = Image.open(source_path).convert("RGB")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    # Text and images are always shown. For paths, select the visually largest
    # 200 so an overview remains legible on path-heavy scientific figures.
    # 文本与图像始终显示；路径只取面积最大的 200 个，避免密集图形上不可读。
    paths = sorted(
        (node for node in nodes if node["kind"] == "path"),
        key=lambda node: _bbox_area(node["bbox"]), reverse=True,
    )[:200]
    selected = paths + [node for node in nodes if node["kind"] != "path"]
    colors = {"path": (0, 110, 255), "text": (230, 40, 40), "image": (20, 160, 60)}  # 路径蓝/文本红/图像绿
    for node in selected:
        x0, y0, x1, y1 = [value * scale for value in node["bbox"]]  # pt 坐标乘以 scale 转为像素
        color = colors[node["kind"]]
        draw.rectangle((x0, y0, x1, y1), outline=color, width=1)  # 画包围盒
        label = node["id"]
        box = draw.textbbox((x0, y0), label, font=font)
        draw.rectangle(box, fill=(255, 255, 255))  # 编号底色填白，保证可读
        draw.text((x0, y0), label, fill=color, font=font)  # 写节点编号
    image.save(output_path)
