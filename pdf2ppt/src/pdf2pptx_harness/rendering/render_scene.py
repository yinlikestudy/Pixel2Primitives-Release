#!/usr/bin/env python3
"""Render the constrained Scene IR as native, editable PowerPoint objects.

The renderer deliberately accepts JSON rather than generated Python.  Geometry
is expressed either in canonical page coordinates or in component-local
coordinates with an explicit affine transform back to the page.

中文模块概述：
本模块把受约束的“场景中间表示”（Scene IR，以 JSON 描述）渲染为可编辑的原生
PowerPoint 对象（形状、文本框、连接线、图片、自由曲线等），用于将 PDF/SVG 页面
还原为 PPTX。核心图形学任务包括：
  * 坐标变换：把页面/组件局部坐标经仿射变换（affine）映射到页面坐标，再线性缩放
    到 PowerPoint 的 EMU 画布坐标（EMU = English Metric Unit，PowerPoint 的内部长度单位）。
  * 路径/几何构建：把 SVG 风格的路径命令（M/L/C/Q/Z）转换为 DrawingML 自由几何。
  * 样式与填充：纯色填充、线性渐变填充、描边（含虚线、端点、连接样式）、箭头。
  * 透明度：渐变支持 alpha 通道（本文件），整体不透明度另由 render_scene_alpha.py 补充。
本文件不做像素级光栅化，而是生成矢量的原生 PPTX 对象；后续对比校验时才由外部工具把
PPTX 光栅化为位图。坐标系约定：页面 y 轴向下为正（与 PDF/SVG 一致）。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.dml import MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Emu, Pt

from ..utils import powerpoint_compatible_slide_size


# 长度单位换算：1 点(pt) = 12700 EMU，PowerPoint 内部一律用 EMU 表示坐标与尺寸。
EMU_PER_PT = 12_700
# 匹配 6 位十六进制颜色（可带可不带前导 #）。
HEX_COLOR = re.compile(r"^#?([0-9a-fA-F]{6})$")
# 连接线端口名到 DrawingML 连接点索引的映射（上/左/下/右）。
PORT_INDEX = {"top": 0, "left": 1, "bottom": 2, "right": 3}


def _hex_color(value: str | None, default: str = "#000000") -> RGBColor:
    """把十六进制颜色字符串解析为 python-pptx 的 RGBColor 对象。

    参数 value 为形如 "#RRGGBB" 或 "RRGGBB" 的颜色；为空时使用 default。
    校验不通过时抛出 ValueError。
    """
    match = HEX_COLOR.match(value or default)
    if not match:
        raise ValueError(f"invalid RGB color: {value!r}")
    raw = match.group(1)
    return RGBColor.from_string(raw.upper())


def _as_emu(value: float) -> Emu:
    """把浮点长度四舍五入取整并封装为 EMU 单位。"""
    return Emu(int(round(value)))


def _set_metadata(shape: Any, object_id: str, metadata: dict[str, Any]) -> None:
    """在形状上写入对象 id 及元数据（存到 XML 的 cNvPr@descr 属性中）。

    形状名用作对象 id；元数据以紧凑 JSON 序列化后写入非视觉属性节点，
    便于后续从生成的 PPTX 反向追溯来源原子/组件。
    """
    shape.name = object_id
    nodes = shape._element.xpath(".//p:cNvPr")
    if nodes:
        nodes[0].set(
            "descr",
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
        )


def _set_solid_fill(shape: Any, color: str | None) -> None:
    """设置形状的纯色填充；color 为空或 "none" 时设为无填充（透明背景）。"""
    if not color or color.lower() == "none":
        shape.fill.background()
        return
    shape.fill.solid()
    shape.fill.fore_color.rgb = _hex_color(color)


def _set_line(shape: Any, style: dict[str, Any]) -> None:
    """按样式字典设置形状/连接线的描边：颜色、线宽、虚线、端点(cap)、连接(join)。

    style 关键字段：color(描边色，"none" 表示无描边)、width_pt(线宽，单位点)、
    dash(虚线样式名)、cap(线端点样式)、join(拐角连接：round/bevel/miter)。
    miter(尖角)连接额外设置尖角限制 lim。
    """
    color = style.get("color")
    if not color or str(color).lower() == "none":
        shape.line.fill.background()
        return
    shape.line.color.rgb = _hex_color(color)
    shape.line.width = Pt(float(style.get("width_pt", 1.0)))
    dash = str(style.get("dash", "solid")).upper()
    if dash != "SOLID" and hasattr(MSO_LINE_DASH_STYLE, dash):
        shape.line.dash_style = getattr(MSO_LINE_DASH_STYLE, dash)
    ln = shape._element.spPr.get_or_add_ln()
    if style.get("cap"):
        ln.set("cap", str(style["cap"]))
    join = str(style.get("join", "")).lower()
    if join:
        # 移除已有的拐角连接节点，避免与新设置冲突。
        for child in list(ln):
            if child.tag.endswith(("}round", "}bevel", "}miter")):
                ln.remove(child)
        element = OxmlElement(f"a:{join}")
        if join == "miter":
            element.set("lim", "800000")  # 尖角连接的斜接长度上限
        ln.append(element)


def _set_gradient_fill(shape: Any, gradient: dict[str, Any]) -> None:
    """Write a native DrawingML linear gradient fill.

    写入原生 DrawingML 线性渐变填充。
    gradient 字段：stops(渐变色标列表，每项含 position 归一化位置 0..1、color、
    可选 alpha 透明度)、angle_deg(渐变方向角，单位度)。
    位置按 0..100000 的千分制映射，角度按 60000 单位/度映射到 DrawingML 的角度值。
    """

    sppr = shape._element.spPr
    # 先移除已有的各类填充节点，保证只保留本次写入的渐变填充。
    for child in list(sppr):
        if child.tag.endswith(("}solidFill", "}noFill", "}gradFill", "}pattFill")):
            sppr.remove(child)
    grad = OxmlElement("a:gradFill")
    grad.set("rotWithShape", "1")  # 渐变随形状旋转
    stops = OxmlElement("a:gsLst")
    for stop in gradient.get("stops", []):
        gs = OxmlElement("a:gs")
        # 色标位置钳制到 [0,1] 后转为千分制（0..100000）。
        position = max(0.0, min(1.0, float(stop.get("position", 0.0))))
        gs.set("pos", str(int(round(position * 100000))))
        clr = OxmlElement("a:srgbClr")
        clr.set("val", str(stop.get("color", "#000000")).lstrip("#").upper())
        # alpha < 1 时写入透明度节点（<a:alpha>），实现色标级透明。
        alpha = max(0.0, min(1.0, float(stop.get("alpha", 1.0))))
        if alpha < 0.999999:
            alpha_node = OxmlElement("a:alpha")
            alpha_node.set("val", str(int(round(alpha * 100000))))
            clr.append(alpha_node)
        gs.append(clr)
        stops.append(gs)
    grad.append(stops)
    linear = OxmlElement("a:lin")
    # 渐变方向角：度 → DrawingML 角度单位(60000/度)，并对一整圈(21600000)取模。
    angle = int(round(float(gradient.get("angle_deg", 0.0)) * 60000))
    linear.set("ang", str(angle % 21600000))
    linear.set("scaled", "1" if gradient.get("scaled", True) else "0")
    grad.append(linear)
    # CT_ShapeProperties requires fill BEFORE line/effects/3D properties.
    sppr.insert_element_before(
        grad, "a:ln", "a:effectLst", "a:effectDag", "a:scene3d", "a:sp3d", "a:extLst"
    )


def _rebase_gradient(gradient: dict[str, Any], shape: Any,
                     mapper: PageMapper, rotation: float) -> dict[str, Any]:
    """Map a recovered PDF stop field into the actual unrotated shape frame.

    Generic Scene gradients keep their existing shape-local convention. PDF
    gradients instead carry an affine page-space stop position; projecting
    the rotated shape corners also handles fitted presets and Bezier bounds.
    """
    if "position_plane_page" not in gradient:
        return gradient
    result = copy.deepcopy(gradient)
    gx, gy, offset = result["position_plane_page"]
    x0, y0, x1, y1 = mapper.view_box
    sx = mapper.slide_width / (x1 - x0)
    sy = mapper.slide_height / (y1 - y0)
    cx = float(shape.left) + float(shape.width) / 2
    cy = float(shape.top) + float(shape.height) / 2
    angle = math.radians(rotation)
    cosine, sine = math.cos(angle), math.sin(angle)
    qx = gx * cosine / sx + gy * sine / sy
    qy = -gx * sine / sx + gy * cosine / sy
    center = gx * (cx / sx + x0) + gy * (cy / sy + y0) + offset
    extent = (abs(qx) * float(shape.width) + abs(qy) * float(shape.height)) / 2
    if extent <= 1e-12:
        raise ValueError("PDF gradient has no extent in the rendered shape")
    low, high = center - extent, center + extent
    stops = sorted(result["stops"], key=lambda stop: stop["position"])

    def sample(position: float) -> dict[str, Any]:
        if position <= stops[0]["position"]:
            return dict(stops[0])
        if position >= stops[-1]["position"]:
            return dict(stops[-1])
        for left, right in zip(stops, stops[1:]):
            if left["position"] <= position < right["position"]:
                ratio = (position-left["position"]) / (right["position"]-left["position"])
                a, b = str(left["color"]).lstrip("#"), str(right["color"]).lstrip("#")
                color = "#" + "".join(
                    f"{round(int(a[i:i+2], 16)*(1-ratio)+int(b[i:i+2], 16)*ratio):02X}"
                    for i in (0, 2, 4)
                )
                return {"color": color, "alpha": left.get("alpha", 1)*(1-ratio)
                        + right.get("alpha", 1)*ratio}
        raise ValueError("invalid gradient stop range")

    result["stops"] = [
        {**sample(low), "position": 0.0},
        *[{**stop, "position": (stop["position"]-low)/(high-low)}
          for stop in stops if low < stop["position"] < high],
        {**sample(high), "position": 1.0},
    ]
    result["angle_deg"] = math.degrees(math.atan2(qy, qx)) % 360
    result["scaled"] = False
    return result


def _set_shape_style(shape: Any, style: dict[str, Any]) -> None:
    """综合应用形状样式：阴影、主题效果、填充(纯色或渐变)、描边、旋转。"""
    try:
        shape.shadow.inherit = False  # 关闭继承的主题阴影
    except (AttributeError, NotImplementedError):
        pass
    # LibreOffice may still apply the theme's effectRef even when an empty
    # a:effectLst is present. idx=0 selects no theme effect and keeps renders
    # deterministic across PowerPoint and LibreOffice.
    # 将 effectRef 的 idx 置 0，选择“无主题效果”，确保在 PowerPoint 与
    # LibreOffice 下渲染结果一致（避免 LibreOffice 仍套用主题效果）。
    for effect_ref in shape._element.xpath("./p:style/a:effectRef"):
        effect_ref.set("idx", "0")
    gradient = style.get("gradient")
    if isinstance(gradient, dict) and gradient.get("type") == "linear_gradient":
        _set_gradient_fill(shape, gradient)  # 线性渐变填充
    else:
        _set_solid_fill(shape, style.get("fill", "#FFFFFF"))  # 默认纯色填充
    _set_line(shape, style.get("line", {"color": "none"}))
    if "rotation" in style:
        shape.rotation = float(style["rotation"])  # 形状旋转角(度)


def _replace_line_end(ln: Any, tag: str, spec: dict[str, Any] | None) -> None:
    """替换描边的箭头端点节点(headEnd/tailEnd)。

    spec 为空或 type=="none" 时仅删除已有端点；否则按 type(箭头形状)、
    w(宽度)、len(长度)写入新的箭头节点。
    """
    for child in list(ln):
        if child.tag.endswith("}" + tag):
            ln.remove(child)
    if not spec or spec.get("type", "none") == "none":
        return
    element = OxmlElement(f"a:{tag}")
    element.set("type", str(spec.get("type", "triangle")))
    element.set("w", str(spec.get("width", "med")))
    element.set("len", str(spec.get("length", "med")))
    ln.append(element)


def _set_arrowheads(connector: Any, style: dict[str, Any]) -> None:
    """设置连接线两端箭头。DrawingML 中起点箭头叫 headEnd、终点箭头叫 tailEnd。"""
    # DrawingML calls the start marker headEnd and the end marker tailEnd.
    ln = connector._element.spPr.get_or_add_ln()
    _replace_line_end(ln, "headEnd", style.get("start_arrow"))
    _replace_line_end(ln, "tailEnd", style.get("end_arrow"))


def _format_text_frame(
    text_frame: Any, text: str, spec: dict[str, Any], *, scale: float = 1.0
) -> None:
    """按样式规格格式化文本框：自动尺寸、换行、边距、对齐、字体、字距等。

    关键点：显式关闭 auto_size，保留从 PDF 还原出的几何 bbox，防止 LibreOffice
    在字体替换后围绕中心撑大文本框而使文字偏离原始位置。
    spec 字段包含 word_wrap、margin_pt、vertical(垂直锚点)、align(水平对齐)、
    font/size_pt/bold/italic/color(字体样式)、character_spacing_pt(字距)。
    """
    text_frame.clear()
    # ``add_textbox`` defaults to ``spAutoFit``. LibreOffice may then expand
    # the box around its centre when a source PDF font is substituted, moving
    # text away from the authoritative PDF bbox and even beyond the slide.
    # Explicit no-autofit preserves the recovered geometry. With wrapping off,
    # wider substituted glyphs can still overflow instead of moving the box.
    text_frame.auto_size = MSO_AUTO_SIZE.NONE  # 关闭自动缩放，锁定还原出的几何
    text_frame.word_wrap = bool(spec.get("word_wrap", False))
    text_frame.margin_left = Pt(float(spec.get("margin_pt", 2)) * scale)
    text_frame.margin_right = Pt(float(spec.get("margin_pt", 2)) * scale)
    text_frame.margin_top = Pt(float(spec.get("margin_pt", 1)) * scale)
    text_frame.margin_bottom = Pt(float(spec.get("margin_pt", 1)) * scale)
    text_frame.vertical_anchor = getattr(
        MSO_ANCHOR, str(spec.get("vertical", "MIDDLE")).upper()
    )

    paragraph = text_frame.paragraphs[0]
    paragraph.alignment = getattr(
        PP_ALIGN, str(spec.get("align", "CENTER")).upper()
    )
    paragraph.space_before = Pt(0)
    paragraph.space_after = Pt(0)
    layout = spec.get("pdf_text_layout", {})
    if layout.get("baseline_compensated"):
        # PDF spans are single baseline runs. Automatic paragraph line spacing
        # adds renderer-dependent leading before that baseline (also after
        # rotation). Use the same font metrics as the recovered frame instead.
        line_height = scale * float(spec.get("size_pt", 14)) * (
            float(layout["target_ascender"]) - float(layout["target_descender"])
        )
        if 0 < line_height <= 1584:
            paragraph.line_spacing = Pt(line_height)
    run = paragraph.add_run()
    run.text = text
    family = str(spec.get("font", "Arial"))
    run.font.name = family
    # DrawingML font sizes are limited to 1..4000 pt. Tiny PDF labels can
    # legitimately fall below 1 pt after page scaling; retain the text rather
    # than aborting the entire slide.
    run.font.size = Pt(max(1.0, min(4000.0, float(spec.get("size_pt", 14)) * scale)))
    run.font.bold = bool(spec.get("bold", False))
    run.font.italic = bool(spec.get("italic", False))
    run.font.color.rgb = _hex_color(spec.get("color", "#000000"))
    properties = run._r.get_or_add_rPr()
    # 显式为东亚字体(ea)与复杂脚本(cs)指定同一字体，避免回退到默认字体。
    for tag in ("ea", "cs"):
        for child in list(properties):
            if child.tag.endswith("}" + tag):
                properties.remove(child)
        face = OxmlElement(f"a:{tag}")
        face.set("typeface", family)
        properties.append(face)
    # 字距(character spacing)：点 → DrawingML 的百分点单位(spc，100/点)。
    spacing_pt = float(spec.get("character_spacing_pt", 0.0)) * scale
    if abs(spacing_pt) > 1e-6:
        properties.set("spc", str(int(round(spacing_pt * 100))))


def _append_point(parent: Any, x: int, y: int) -> None:
    """向路径/几何节点追加一个坐标点 <a:pt x= y=>（坐标为 EMU 或路径局部单位）。"""
    point = OxmlElement("a:pt")
    point.set("x", str(x))
    point.set("y", str(y))
    parent.append(point)


def _recalculate_group_extent(group: Any) -> None:
    """重新计算 PowerPoint 组合(group)的整体外接框(extent)及子坐标系。

    遍历所有子形状的偏移(off)与尺寸(ext)，取并集得到最小外接矩形，
    并同步写回组合的 off/ext 以及子坐标系 chOff/chExt，保证组合几何自洽。
    这里 off/ext 描述组合在页面上的位置与大小，chOff/chExt 描述子元素所用的
    局部坐标系原点与范围（两者一致即为 1:1 映射，无额外缩放）。
    """
    boxes: list[tuple[int, int, int, int]] = []
    for child in group._element.xpath("./p:sp | ./p:cxnSp | ./p:pic | ./p:grpSp"):
        transforms = child.xpath("./p:spPr/a:xfrm | ./p:grpSpPr/a:xfrm")
        if not transforms:
            continue
        transform = transforms[0]
        offsets = transform.xpath("./a:off")
        extents = transform.xpath("./a:ext")
        if not offsets or not extents:
            continue
        x = int(offsets[0].get("x", "0"))
        y = int(offsets[0].get("y", "0"))
        width = max(1, int(extents[0].get("cx", "0")))
        height = max(1, int(extents[0].get("cy", "0")))
        boxes.append((x, y, x + width, y + height))  # 累积子形状的外接框
    if not boxes:
        return
    # 取所有子框的并集作为组合外接矩形。
    x0 = min(box[0] for box in boxes)
    y0 = min(box[1] for box in boxes)
    x1 = max(box[2] for box in boxes)
    y1 = max(box[3] for box in boxes)
    width = max(1, x1 - x0)
    height = max(1, y1 - y0)
    transform = group._element.grpSpPr.get_or_add_xfrm()
    for tag, values in (
        ("off", (x0, y0)),      # 组合在页面上的偏移
        ("ext", (width, height)),   # 组合的尺寸
        ("chOff", (x0, y0)),    # 子坐标系原点（与 off 一致）
        ("chExt", (width, height)),  # 子坐标系范围（与 ext 一致，1:1 映射）
    ):
        nodes = transform.xpath(f"./a:{tag}")
        node = nodes[0] if nodes else OxmlElement(f"a:{tag}")
        if not nodes:
            transform.append(node)
        node.set("x" if tag in {"off", "chOff"} else "cx", str(values[0]))
        node.set("y" if tag in {"off", "chOff"} else "cy", str(values[1]))


@dataclass(frozen=True)
class PageMapper:
    """页面坐标 → PPTX 画布(EMU)坐标的线性映射器。

    view_box 为源页面的可视区域 (x0, y0, x1, y1)；slide_width/slide_height 为
    幻灯片在 EMU 下的宽高。映射本质是把 view_box 归一化后线性缩放到画布尺寸。
    """
    view_box: tuple[float, float, float, float]
    slide_width: int
    slide_height: int

    def to_emu(self, point: tuple[float, float]) -> tuple[int, int]:
        """把单个页面坐标点映射到 EMU 画布坐标并取整。"""
        x0, y0, x1, y1 = self.view_box
        # 相对 view_box 归一化(0..1) 再按画布尺寸缩放。
        x = (point[0] - x0) / (x1 - x0) * self.slide_width
        y = (point[1] - y0) / (y1 - y0) * self.slide_height
        return int(round(x)), int(round(y))

    def bbox_to_emu(self, bbox: list[float]) -> tuple[int, int, int, int]:
        """把页面 bbox [x0,y0,x1,y1] 映射为 EMU 的 (left, top, width, height)。

        宽高至少取 1，避免出现零尺寸形状。
        """
        x0, y0 = self.to_emu((bbox[0], bbox[1]))
        x1, y1 = self.to_emu((bbox[2], bbox[3]))
        return x0, y0, max(1, x1 - x0), max(1, y1 - y0)


def _apply_affine(matrix: list[float], point: Iterable[float]) -> tuple[float, float]:
    """对点施加 2x3 仿射变换。

    matrix = [a, b, c, d, e, f] 表示 x' = a*u + c*v + e, y' = b*u + d*v + f
    （与 PDF/SVG 的变换矩阵约定一致：a,d 缩放，b,c 错切/旋转，e,f 平移）。
    """
    a, b, c, d, e, f = [float(value) for value in matrix]
    u, v = [float(value) for value in point]
    return a * u + c * v + e, b * u + d * v + f


def _bbox_through_affine(matrix: list[float], bbox: list[float]) -> list[float]:
    """把 bbox 经仿射变换后取其四角的轴对齐外接框(AABB)。

    因为仿射变换可能含旋转/错切，需对四个角点分别变换再取 min/max，
    得到变换后仍轴对齐的包围盒。
    """
    corners = (
        (bbox[0], bbox[1]),
        (bbox[2], bbox[1]),
        (bbox[2], bbox[3]),
        (bbox[0], bbox[3]),
    )
    points = [_apply_affine(matrix, point) for point in corners]
    return [
        min(point[0] for point in points),
        min(point[1] for point in points),
        max(point[0] for point in points),
        max(point[1] for point in points),
    ]


def _component_matrix(component: dict[str, Any]) -> list[float]:
    """得到组件局部坐标 → 页面坐标的仿射矩阵。

    若组件显式提供 to_page(6 元)则直接使用；否则由 crop_bbox 推导：把归一化的
    [0,1]×[0,1] 局部坐标映射到裁剪框在页面上的位置与尺寸(纯缩放+平移)。
    """
    if "to_page" in component:
        matrix = component["to_page"]
        if len(matrix) != 6:
            raise ValueError(f"component {component['id']} has invalid to_page")
        return [float(value) for value in matrix]
    crop = component["crop_bbox"]
    # 由裁剪框构造缩放+平移矩阵：宽=crop宽, 高=crop高, 平移到 crop 左上角。
    return [
        float(crop[2] - crop[0]),
        0.0,
        0.0,
        float(crop[3] - crop[1]),
        float(crop[0]),
        float(crop[1]),
    ]


def _resolve_object(
    raw: dict[str, Any],
    component: dict[str, Any] | None,
) -> dict[str, Any]:
    """解析对象：记录所属组件、局部→页面矩阵、坐标空间，并预计算页面 bbox。

    _space 取值：component_normalized(组件归一化局部坐标) 或 page(直接页面坐标)。
    若为组件归一化坐标，则把 bbox 经仿射矩阵转换为页面坐标下的外接框。
    """
    obj = copy.deepcopy(raw)
    obj["_component_id"] = component["id"] if component else None
    obj["_matrix"] = _component_matrix(component) if component else None
    space = obj.get("space", "component_normalized" if component else "page")
    obj["_space"] = space

    if "bbox" in obj:
        # 组件坐标需过仿射变换到页面坐标；页面坐标则直接使用。
        obj["_page_bbox"] = (
            _bbox_through_affine(obj["_matrix"], obj["bbox"])
            if space == "component_normalized"
            else [float(value) for value in obj["bbox"]]
        )
    return obj


def _point_to_page(obj: dict[str, Any], point: Iterable[float]) -> tuple[float, float]:
    """把对象内的一个坐标点转换到页面坐标（组件坐标过仿射，页面坐标原样返回）。"""
    if obj["_space"] == "component_normalized":
        return _apply_affine(obj["_matrix"], point)
    x, y = point
    return float(x), float(y)


def _anchor(bbox: list[float], port: str) -> tuple[float, float]:
    """返回 bbox 指定端口(上/左/下/右)的锚点坐标（各边中点）。"""
    x0, y0, x1, y1 = bbox
    return {
        "top": ((x0 + x1) / 2, y0),
        "left": (x0, (y0 + y1) / 2),
        "bottom": ((x0 + x1) / 2, y1),
        "right": (x1, (y0 + y1) / 2),
    }[port]


def _choose_ports(
    source_bbox: list[float], target_bbox: list[float]
) -> tuple[str, str]:
    """根据源/目标框中心的相对位置，自动选择连接线两端最合适的端口。

    比较水平与垂直方向的中心距：水平差更大则走左右端口，否则走上下端口，
    再依据方向确定具体是 left/right 或 top/bottom。
    """
    sx, sy = (source_bbox[0] + source_bbox[2]) / 2, (
        source_bbox[1] + source_bbox[3]
    ) / 2
    tx, ty = (target_bbox[0] + target_bbox[2]) / 2, (
        target_bbox[1] + target_bbox[3]
    ) / 2
    if abs(tx - sx) >= abs(ty - sy):
        return ("right", "left") if tx >= sx else ("left", "right")
    return ("bottom", "top") if ty >= sy else ("top", "bottom")


class SceneRenderer:
    """场景渲染器：把 Scene IR 渲染为一页 PPTX 幻灯片上的原生对象。

    负责初始化演示文稿、建立页面坐标到 EMU 的映射(PageMapper)、按 z 序渲染
    各对象/组件，并处理连接线的绑定。
    """

    def __init__(
        self, scene: dict[str, Any], scene_path: Path, *, base_dir: Path | None = None
    ) -> None:
        """初始化渲染器：设置画布尺寸、坐标映射、单张空白版式幻灯片。

        base_dir 为图片等外部资源的根目录（默认取场景文件所在目录），
        用于校验并加载图片资源、防止路径越界。
        """
        self.scene = scene
        self.scene_path = scene_path
        self.base_dir = (base_dir or scene_path.parent).resolve()
        canvas = scene["canvas"]
        view_box = tuple(float(v) for v in canvas["view_box"])
        width_pt, height_pt = [float(v) for v in canvas["slide_size_pt"]]
        # PowerPoint restricts slide dimensions to 1..56 inches. Parsed
        # PDF/SVG pages can be outside that range; preserve aspect ratio.
        # PowerPoint 幻灯片尺寸限制在 1..56 英寸；解析出的 PDF/SVG 页面可能超出
        # 该范围，这里在保持宽高比的前提下把尺寸夹到合法区间。
        (width_pt, height_pt), self.style_scale = powerpoint_compatible_slide_size(
            width_pt, height_pt
        )
        self.presentation = Presentation()
        # 点 → EMU 设置幻灯片宽高。
        self.presentation.slide_width = Emu(round(width_pt * EMU_PER_PT))
        self.presentation.slide_height = Emu(round(height_pt * EMU_PER_PT))
        self.mapper = PageMapper(
            view_box=view_box,
            slide_width=int(self.presentation.slide_width),
            slide_height=int(self.presentation.slide_height),
        )
        # 版式 6 通常为空白版式(blank)，避免自带占位符干扰。
        self.slide = self.presentation.slides.add_slide(
            self.presentation.slide_layouts[6]
        )
        self.shape_by_id: dict[str, Any] = {}       # 对象 id → 已生成形状
        self.object_by_id: dict[str, dict[str, Any]] = {}  # 对象 id → 解析后的对象
        self.pending_connectors: list[tuple[dict[str, Any], Any]] = []  # 待绑定连接线
        self.rendered_types: dict[str, int] = {}    # 各类型渲染计数

    def _register(self, obj: dict[str, Any], shape: Any) -> Any:
        """登记已渲染的形状：查重、记录索引、计数并写入元数据。"""
        object_id = obj["id"]
        if object_id in self.shape_by_id:
            raise ValueError(f"duplicate object id: {object_id}")
        self.shape_by_id[object_id] = shape
        self.object_by_id[object_id] = obj
        self.rendered_types[obj["type"]] = self.rendered_types.get(obj["type"], 0) + 1
        _set_metadata(
            shape,
            object_id,
            {
                "component_id": obj.get("_component_id"),
                "source_atom_ids": obj.get("source_atom_ids", []),
                "primitive_type": obj["type"],
            },
        )
        return shape

    def _render_preset(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """渲染预设形状(preset_shape)：按页面 bbox 定位并套用 MSO 预设几何。"""
        left, top, width, height = self.mapper.bbox_to_emu(obj["_page_bbox"])
        preset_name = str(obj["preset"]).upper()
        try:
            preset = getattr(MSO_SHAPE, preset_name)
        except AttributeError as exc:
            raise ValueError(f"unknown PowerPoint preset: {preset_name}") from exc
        shape = shapes.add_shape(preset, left, top, width, height)
        self._apply_shape_style(shape, obj)
        if obj.get("text") is not None:
            _format_text_frame(
                shape.text_frame,
                str(obj["text"]),
                obj.get("text_style", {}),
                scale=self.style_scale,
            )
        return self._register(obj, shape)

    def _apply_shape_style(self, shape: Any, obj: dict[str, Any]) -> None:
        style = copy.deepcopy(obj.get("style", {}))
        if style.get("line"):
            style["line"]["width_pt"] = float(style["line"].get("width_pt", 1.0)) * self.style_scale
        if isinstance(style.get("gradient"), dict):
            style["gradient"] = _rebase_gradient(
                style["gradient"], shape, self.mapper, float(style.get("rotation", 0))
            )
        _set_shape_style(shape, style)

    def _render_text(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """渲染文本框(text)：按页面 bbox 定位并格式化文字，支持旋转。"""
        left, top, width, height = self.mapper.bbox_to_emu(obj["_page_bbox"])
        shape = shapes.add_textbox(left, top, width, height)
        _format_text_frame(
            shape.text_frame,
            str(obj.get("text", "")),
            obj.get("text_style", {}),
            scale=self.style_scale,
        )
        if "rotation" in obj:
            shape.rotation = float(obj["rotation"])
        return self._register(obj, shape)

    def _custom_geometry_commands(
        self, obj: dict[str, Any]
    ) -> tuple[list[tuple[str, list[tuple[int, int]]]], list[tuple[int, int]]]:
        """把对象的路径命令转换为 EMU 坐标的命令序列，并收集全部控制点。

        支持的操作及其点数：M(移动,1)、L(直线,1)、C(三次贝塞尔,3)、Q(二次贝塞尔,2)、
        Z(闭合,0)。每个点先由局部/页面坐标转到页面坐标，再映射到 EMU。
        圆弧需事先转换为三次贝塞尔，否则报错。
        """
        converted: list[tuple[str, list[tuple[int, int]]]] = []
        all_points: list[tuple[int, int]] = []
        expected_points = {"M": 1, "L": 1, "C": 3, "Q": 2, "Z": 0}
        for command in obj.get("commands", []):
            op = str(command["op"]).upper()
            if op not in expected_points:
                raise ValueError(
                    f"unsupported custom path operation {op}; convert arcs to cubic first"
                )
            raw_points = command.get("points", [])
            if len(raw_points) != expected_points[op]:
                raise ValueError(f"{op} expects {expected_points[op]} point(s)")
            # 逐点：局部/页面坐标 → 页面坐标 → EMU 坐标。
            points = [
                self.mapper.to_emu(_point_to_page(obj, point))
                for point in raw_points
            ]
            converted.append((op, points))
            all_points.extend(points)
        return converted, all_points

    def _render_freeform(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """渲染自由曲线/自定义几何(freeform)：把路径命令写入 DrawingML custGeom。

        路径必须以 M 开始。以全部控制点计算局部坐标域的外接框(min/max)，作为
        custGeom 的路径宽高 w/h，并把每个点平移到以 (min_x,min_y) 为原点的局部坐标。
        支持把多段子路径拆分为多个 <a:path>（drawingml_path_mode=separate_a_paths）。
        """
        commands, all_points = self._custom_geometry_commands(obj)
        if not all_points or not commands or commands[0][0] != "M":
            raise ValueError(f"freeform {obj['id']} must start with M")

        # 计算所有控制点的局部坐标外接框，用作自定义几何的坐标域。
        min_x = min(point[0] for point in all_points)
        min_y = min(point[1] for point in all_points)
        max_x = max(point[0] for point in all_points)
        max_y = max(point[1] for point in all_points)
        if min_x == max_x or min_y == max_y:
            # PowerPoint custom geometry cannot have a zero-sized local domain.
            # 自定义几何的局部坐标域不能为零尺寸，退化时强制加 1。
            max_x = max(max_x, min_x + 1)
            max_y = max(max_y, min_y + 1)

        # Use the public builder to allocate a valid p:sp/custGeom shell and
        # calculate xfrm. Include every control point so the bbox is exact.
        # 借助公开的 freeform 构建器生成合法的 custGeom 外壳并自动计算 xfrm；
        # 把所有控制点都喂进去以保证包围盒精确。
        builder = shapes.build_freeform(*commands[0][1][0])
        for point in all_points[1:]:
            builder.add_line_segments([point], close=False)
        shape = builder.convert_to_shape()
        path_list = shape._element.spPr.custGeom.pathLst
        paths = path_list.xpath("./a:path")
        path_groups = [commands]
        # 可选：按 M 命令把命令流拆分为多段独立子路径。
        if obj.get("geometry", {}).get("drawingml_path_mode") == "separate_a_paths":
            path_groups = []
            current: list[tuple[str, list[tuple[int, int]]]] = []
            for command in commands:
                if command[0] == "M" and current:
                    path_groups.append(current)
                    current = []
                current.append(command)
            if current:
                path_groups.append(current)

        # 清空构建器生成的占位路径内容，改为按我们的命令重建。
        for extra in paths[1:]:
            path_list.remove(extra)
        base_path = paths[0]
        for child in list(base_path):
            base_path.remove(child)
        output_paths = [base_path]
        for _ in path_groups[1:]:
            output_path = OxmlElement("a:path")
            path_list.append(output_path)
            output_paths.append(output_path)

        for path, group in zip(output_paths, path_groups):
            # 路径宽高即局部坐标域尺寸。
            path.set("w", str(max_x - min_x))
            path.set("h", str(max_y - min_y))
            for op, points in group:
                if op == "Z":
                    path.append(OxmlElement("a:close"))  # 闭合路径
                    continue
                # SVG 命令 → DrawingML 路径节点。
                tag = {
                    "M": "a:moveTo",
                    "L": "a:lnTo",
                    "C": "a:cubicBezTo",
                    "Q": "a:quadBezTo",
                }[op]
                element = OxmlElement(tag)
                for x, y in points:
                    # 把点平移到以外接框左上角为原点的局部坐标系。
                    _append_point(element, x - min_x, y - min_y)
                path.append(element)

        self._apply_shape_style(shape, obj)
        return self._register(obj, shape)

    def _render_image(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """渲染图片(image)：校验路径与 SHA256、按 bbox 定位，支持裁剪/旋转/翻转。

        安全约束：路径必须相对且不能逃出 base_dir；资源需存在且内容哈希与场景中
        记录的 asset_sha256 完全匹配，防止篡改或错配。
        """
        raw_path = Path(str(obj["path"]))
        if raw_path.is_absolute():
            raise ValueError(f"image {obj['id']} uses a non-portable absolute path")
        source = (self.base_dir / raw_path).resolve()
        try:
            source.relative_to(self.base_dir)  # 防止路径越界访问 base_dir 之外
        except ValueError as error:
            raise ValueError(f"image {obj['id']} escapes the asset base") from error
        if not source.is_file():
            raise FileNotFoundError(f"image asset not found: {raw_path.as_posix()}")
        expected_digest = str(obj.get("asset_sha256") or "")
        if len(expected_digest) != 64:
            raise ValueError(f"image {obj['id']} is missing a full asset_sha256")
        # 分块计算文件 SHA256，与场景记录比对，确保资源一致。
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected_digest:
            raise ValueError(f"image {obj['id']} asset SHA256 does not match Scene")
        left, top, width, height = self.mapper.bbox_to_emu(obj["_page_bbox"])
        shape = shapes.add_picture(str(source), left, top, width, height)
        crop = obj.get("crop")
        if crop:
            # 四边裁剪比例（0..1，相对原图尺寸）。
            shape.crop_left = float(crop.get("left", 0.0))
            shape.crop_top = float(crop.get("top", 0.0))
            shape.crop_right = float(crop.get("right", 0.0))
            shape.crop_bottom = float(crop.get("bottom", 0.0))
        if "rotation" in obj:
            shape.rotation = float(obj["rotation"])
        transform = shape._element.spPr.get_or_add_xfrm()
        # 水平/垂直翻转标志(flipH/flipV)。
        for attribute, enabled in (
            ("flipH", bool(obj.get("flip_horizontal", False))),
            ("flipV", bool(obj.get("flip_vertical", False))),
        ):
            if enabled:
                transform.set(attribute, "1")
            elif attribute in transform.attrib:
                del transform.attrib[attribute]
        return self._register(obj, shape)

    def _connector_geometry(self, obj: dict[str, Any]) -> tuple[str, str, tuple[int, int], tuple[int, int]]:
        """计算连接线两端的端口与起止 EMU 坐标。

        若指定 source/target：取两框中心自动选端口(可被显式端口覆盖)，端口锚点经
        映射得到起止点。否则要求恰好两个显式端点(points)，直接映射为起止坐标。
        """
        source_id = obj.get("source")
        target_id = obj.get("target")
        if source_id and target_id:
            source_bbox = self.object_by_id[source_id]["_page_bbox"]
            target_bbox = self.object_by_id[target_id]["_page_bbox"]
            auto_source, auto_target = _choose_ports(source_bbox, target_bbox)
            source_port = obj.get("source_port", auto_source)
            target_port = obj.get("target_port", auto_target)
            begin = self.mapper.to_emu(_anchor(source_bbox, source_port))
            end = self.mapper.to_emu(_anchor(target_bbox, target_port))
            return source_port, target_port, begin, end
        points = obj.get("points")
        if not points or len(points) != 2:
            raise ValueError(
                f"connector {obj['id']} needs source/target or exactly two points"
            )
        begin = self.mapper.to_emu(_point_to_page(obj, points[0]))
        end = self.mapper.to_emu(_point_to_page(obj, points[1]))
        return "right", "left", begin, end

    def _render_connector(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """渲染连接线(connector)：定位起止点、设置线型与箭头，并登记待绑定。

        实际端点绑定推迟到所有形状渲染完成后统一处理，因为绑定需要目标形状已存在。
        """
        source_port, target_port, begin, end = self._connector_geometry(obj)
        connector_name = str(obj.get("connector_type", "STRAIGHT")).upper()
        try:
            connector_type = getattr(MSO_CONNECTOR, connector_name)
        except AttributeError as exc:
            raise ValueError(f"unknown connector type: {connector_name}") from exc
        connector = shapes.add_connector(
            connector_type, begin[0], begin[1], end[0], end[1]
        )
        style = dict(obj.get("style", {}))
        style["width_pt"] = float(style.get("width_pt", 1.0)) * self.style_scale
        _set_line(connector, style)
        _set_arrowheads(connector, style)
        obj["_resolved_source_port"] = source_port
        obj["_resolved_target_port"] = target_port
        self.pending_connectors.append((obj, connector))  # 记录以便稍后绑定端点
        return self._register(obj, connector)

    def _render_object(self, shapes: Any, obj: dict[str, Any]) -> Any:
        """根据对象 type 分派到相应渲染方法。"""
        renderers = {
            "preset_shape": self._render_preset,
            "text": self._render_text,
            "freeform": self._render_freeform,
            "image": self._render_image,
            "connector": self._render_connector,
        }
        try:
            return renderers[obj["type"]](shapes, obj)
        except KeyError as exc:
            raise ValueError(f"unsupported object type: {obj.get('type')}") from exc

    def _prepare_units(self) -> list[tuple[float, str, Any]]:
        """把顶层对象与组件展开为按 z 值排序的渲染单元列表。

        返回元素为 (z, kind, payload)，kind 为 "object" 或 "group"。仅当组件请求
        powerpoint_group 且标记 safe_group 时才作为真正的 PPTX 组合渲染，否则把其子
        对象平铺为独立对象。最终按 z(绘制顺序，值小者先画、位于底层)升序排序。
        """
        units: list[tuple[float, str, Any]] = []
        resolved: list[dict[str, Any]] = []
        for raw in self.scene.get("objects", []):
            obj = _resolve_object(raw, None)
            resolved.append(obj)
            self.object_by_id[obj["id"]] = obj
            units.append((float(obj.get("z", 0)), "object", obj))

        for component in self.scene.get("components", []):
            children = [
                _resolve_object(raw, component)
                for raw in component.get("objects", [])
            ]
            for child in children:
                if child["id"] in self.object_by_id:
                    raise ValueError(f"duplicate object id: {child['id']}")
                self.object_by_id[child["id"]] = child
            if component.get("powerpoint_group", False):
                if not component.get("safe_group", False):
                    raise ValueError(
                        f"component {component['id']} requests a PowerPoint group "
                        "without safe_group=true"
                    )
                units.append(
                    (
                        float(component.get("z", min(c.get("z", 0) for c in children))),
                        "group",
                        (component, sorted(children, key=lambda item: item.get("z", 0))),
                    )
                )
            else:
                units.extend(
                    (float(child.get("z", component.get("z", 0))), "object", child)
                    for child in children
                )
        return sorted(units, key=lambda item: item[0])

    def _resolve_connector_bindings(self) -> None:
        """把待绑定连接线的两端连接到目标形状的指定端口。

        跳过 bind=false 或缺少 source/target 的连接线；引用形状缺失时报错。
        端口名经 PORT_INDEX 映射为 DrawingML 连接点索引。
        """
        for obj, connector in self.pending_connectors:
            if not obj.get("bind", True):
                continue
            source_id, target_id = obj.get("source"), obj.get("target")
            if not source_id or not target_id:
                continue
            source = self.shape_by_id.get(source_id)
            target = self.shape_by_id.get(target_id)
            if source is None or target is None:
                raise ValueError(
                    f"connector {obj['id']} references missing shape(s): "
                    f"{source_id}, {target_id}"
                )
            connector.begin_connect(
                source, PORT_INDEX[obj["_resolved_source_port"]]
            )
            connector.end_connect(
                target, PORT_INDEX[obj["_resolved_target_port"]]
            )

    def render(self, output_path: Path) -> dict[str, Any]:
        """执行渲染主流程并保存 PPTX，同时写出清单(manifest) JSON。

        依 z 序渲染每个单元：普通对象直接画到幻灯片；组合则新建 group，逐个渲染子
        对象后重算组合外接框并写元数据。最后解析连接线绑定、保存文件，返回含尺寸、
        对象数量、类型统计等信息的清单。
        """
        for _, kind, payload in self._prepare_units():
            if kind == "object":
                self._render_object(self.slide.shapes, payload)
                continue
            component, children = payload
            group = self.slide.shapes.add_group_shape()
            group.name = component["id"]
            for child in children:
                self._render_object(group.shapes, child)
            _recalculate_group_extent(group)  # 依子形状重算组合外接框
            _set_metadata(
                group,
                component["id"],
                component.get("metadata", {"strategy": "powerpoint_group"}),
            )

        self._resolve_connector_bindings()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self.presentation.save(output_path)
        # 生成渲染清单：尺寸(EMU)、原生对象数量、类型统计与对象 id 列表。
        manifest = {
            "schema_version": 1,
            "scene": self.scene_path.name,
            "output": output_path.name,
            "slide_size_emu": [
                int(self.presentation.slide_width),
                int(self.presentation.slide_height),
            ],
            "native_object_count": len(self.shape_by_id),
            "types": self.rendered_types,
            "object_ids": list(self.shape_by_id),
        }
        output_path.with_suffix(".manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest


def parse_args() -> argparse.Namespace:
    """解析命令行参数：场景 JSON 输入路径与输出 PPTX 路径。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene", type=Path)
    parser.add_argument("output", type=Path)
    return parser.parse_args()


def main() -> int:
    """命令行入口：读取场景 → 渲染为 PPTX → 打印清单。"""
    args = parse_args()
    scene = json.loads(args.scene.read_text(encoding="utf-8"))
    manifest = SceneRenderer(scene, args.scene.resolve()).render(args.output.resolve())
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
