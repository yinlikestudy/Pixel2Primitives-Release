"""High-level recovery service for a completed shape-extraction case.

This module is deliberately orchestration-neutral. It consumes the immutable
extraction contract, builds editable Scene candidates, and renders one chosen
candidate. Formula layers are merged by the caller before rendering.

中文模块概述
============
本模块是 recovery（图形恢复）层的高层"编排/服务"入口，负责把一份已完成的
"形状抽取案例"（extraction case，只含矢量图形的 PDF）转换为可在 PowerPoint 中
编辑的 Scene（场景）候选，并最终渲染为 PPTX。它本身不关心上层如何调度，只做两件事：
消费上游 extraction 阶段产出的不可变契约（elements.json / selection_state.json /
input.pdf 等），据此重建可编辑的场景；对外提供两个入口函数。

它把多个"恢复子模块"按固定顺序编排在一起，构成完整的恢复管线：
  - preflight_case            输入案例预检（校验矢量清单是否可用于重建）
  - geometry_graph            从 PDF 提取页面几何图（仅用于图片放置与页面尺寸）
  - pptx_scene_adapter        把几何图/节点转换为 Scene 对象
  - pdf_core                  运行时清单收集、路径命令、仿射矩阵等底层几何支持
  - extract_path_gradients    恢复轴向渐变填充
  - _transformed_stroke_style 将被仿射变换过的 PDF 画笔宽度折算成 PowerPoint 单一线宽
  - _dedupe_fill_stroke       合并同一矢量轮廓的独立"填充/描边"对象
  - repair_nonzero_compound_overlaps  修复 nonzero 复合填充路径的自重叠
  - group_compound_arrows / build_native_arrow_scene  复合箭头分组与原生箭头生成
  - restore_rectangular_image_clips   恢复图片的矩形裁剪
  - native_text_objects / rasterize_unreliable_text_spans  原生文本对象与不可靠文本栅格化
  - inject_custom_dashes      渲染后把精确的 PDF 自定义虚线数组注入 PPTX

两个对外入口：
  - recover_scene()               编排全部恢复步骤，产出 exact_scene（精确基线）与
                                  多个候选（candidates）及各步骤报告（reports）。
  - render_recovery_candidate()   渲染选定的某个候选为 PPTX，并注入精确虚线。

坐标/单位说明：PDF 内部以点（pt）为单位；本模块在计算线宽时会考虑仿射变换（CTM）
对画笔宽度和虚线的影响，并把方向相关的线宽折算为 PowerPoint 支持的单一标量线宽。
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
from typing import Any, Mapping, Sequence

import fitz
import numpy as np

from ..extraction import pdf_core  # 底层几何：路径命令/仿射矩阵/运行时清单
from ..rendering import render_scene_alpha  # 场景渲染为 pptx
from ..scene import geometry_graph, pptx_scene_adapter  # 页面几何图与"几何图->场景"适配
from ..validation.preflight import preflight_case  # 输入案例预检
from . import pdf_shape_harness  # 形状分类/子路径归一化/场景预处理等工具
from ..scene.build_native_arrow_scene import build_scene as build_native_arrow_scene  # 生成原生箭头场景
from .compound_fill_fix import repair_nonzero_compound_overlaps  # 修复复合填充自重叠
from .dash_ooxml import inject_custom_dashes  # 注入精确自定义虚线
from .drawing_evidence import (
    command_segments, contour_error, drawing_segments, recover_group_opacity,
)
from .group_arrow_representation import group_compound_arrows  # 复合箭头分组
from .group_cuboids import group_cuboids
from .image_clip_restore import restore_rectangular_image_clips  # 恢复图片矩形裁剪
from .native_text import native_text_objects, rasterize_unreliable_text_spans  # 原生文本与栅格化兜底
from .pdf_gradient import extract_clipped_shadings, extract_path_gradients
from .source_paint import reconcile_source_paints
from .config import RecoveryConfig, load_recovery_config  # 恢复阈值配置


# 匹配抽取器输出的 SVG 路径子集的分词正则：命令字母 M/L/C/Z 或一个数字字面量
SVG_TOKEN_RE = re.compile(
    r"[MLCZ]|[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
)
def _assign_text_layer_z(
    texts: list[dict[str, Any]], fallbacks: list[dict[str, Any]], top_z: float
) -> dict[str, int]:
    """Do not expose proven occluded text; source-PDF crops stay on top.

    Keep visible text on the existing fidelity layer: vector recovery does not
    yet preserve every PDF clip, so globally restoring paint order could hide
    visible text behind an incorrectly unclipped shape.
    """
    restored = 0
    for index, item in enumerate(texts):
        seqno = item.get("source_paint_seqno")
        if seqno is not None and item.get("source_occluded_by_rect_seqno") is not None:
            item["z"] = float(seqno) + index / 1_000_000.0
            restored += 1
        else:
            item["z"] = top_z + index / 1_000.0
    fallback_z = max([top_z, *(float(item["z"]) for item in texts)]) + 1.0
    for index, item in enumerate(fallbacks):
        item["z"] = fallback_z + index / 1_000.0
    return {"source_order_restored_count": restored,
            "visible_or_unproven_top_layer_count": len(texts) - restored}


def _read_json(path: Path) -> Any:
    # 读取 UTF-8 编码的 JSON 文件并解析为 Python 对象
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Any) -> None:
    # 将对象写为 JSON 文件（不转义非 ASCII，缩进 2，末尾补换行），必要时创建父目录
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _bbox_distance(first: Sequence[float], second: Sequence[float]) -> float:
    # 计算两个包围盒（bbox）之间的 L1 距离（各分量绝对差之和），用于几何就近匹配
    return sum(abs(float(left) - float(right)) for left, right in zip(first, second))


def _round_floats(value: Any, digits: int = 4) -> Any:
    # 递归地对嵌套结构（float/list/dict）中的浮点数做四舍五入，
    # 用于生成稳定、可比较的签名或输出（消除浮点微小差异）
    if isinstance(value, float):
        return round(value, digits)
    if isinstance(value, list):
        return [_round_floats(item, digits) for item in value]
    if isinstance(value, dict):
        return {key: _round_floats(item, digits) for key, item in value.items()}
    return value


def _sha256(path: Path) -> str:
    # 分块（每块 1MB）计算文件的 SHA-256 摘要，用于资源去重与溯源
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_case(
    extraction_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate the stable vector inventory used by reconstruction.

    Legacy extraction versions wrote disabled PyMuPDF one-to-one diagnostics
    and shape-only passthrough mismatches into ``validation.errors`` while
    still marking the reviewed partition complete. ``preflight_case`` is the
    single source of truth that demotes those known diagnostics to warnings.

    中文说明：
    校验用于重建的"稳定矢量清单"是否可用。这是恢复管线的第一步（输入预检）。
    - 以 preflight_case 作为唯一权威，把已知的历史诊断信息降级为警告；
    - 额外在 recovery 边界显式复核 selection_state 的完成状态；
    - 限制 v1 只接受未加密、且恰好为单页的 PDF。
    参数 extraction_dir：上游 extraction 阶段产出目录。
    返回 (state, validation, audit)：选择状态、校验结果、预检审计三元组。
    """

    audit = preflight_case(extraction_dir)  # 运行输入案例预检，得到审计结果
    if not audit.get("ok"):
        # 预检失败：汇总所有错误信息并抛出异常，阻止后续重建
        messages = "; ".join(
            str(item.get("message", item)) for item in audit.get("errors", [])
        )
        raise ValueError(f"prepared vector inventory failed preflight: {messages}")
    state = _read_json(extraction_dir / "selection_state.json")  # 选择/审阅状态
    validation = _read_json(extraction_dir / "validation.json")  # 校验记录
    # These checks intentionally remain explicit at the recovery boundary even
    # though preflight also verifies them.
    # 即便 preflight 已校验过，这里仍在恢复边界显式复核"矢量准备是否完成"
    if (
        state.get("status") != "complete"
        or state.get("unreviewed_ids")
        or state.get("unresolved")
    ):
        raise ValueError("vector preparation is not complete")
    with fitz.open(extraction_dir / "input.pdf") as document:
        if document.needs_pass:  # 加密 PDF 不支持
            raise ValueError("encrypted PDF is not supported")
        if document.page_count != 1:  # v1 恢复只接受恰好一页
            raise ValueError("v1 recovery accepts exactly one PDF page")
    return state, validation, audit


def _svg_commands(path_data: str) -> list[dict[str, Any]]:
    """Parse the extraction harness's absolute M/L/C/Z path subset.

    中文说明：解析抽取器输出的"绝对坐标 SVG 路径"子集（只含 M/L/C/Z 命令），
    把路径字符串转换为结构化命令列表：
      M -> move（移动到点）、L -> line（直线到点）、
      C -> cubic（三次贝塞尔，含两个控制点与终点）、Z -> close（闭合子路径）。
    参数 path_data：SVG 路径字符串；返回：命令字典列表。
    """

    tokens = SVG_TOKEN_RE.findall(path_data or "")  # 分词为命令字母与数字
    commands: list[dict[str, Any]] = []
    index = 0
    sizes = {"M": 2, "L": 2, "C": 6, "Z": 0}  # 每个命令期望的数值参数个数
    while index < len(tokens):
        op = tokens[index].upper()
        if op not in sizes:  # 当前 token 必须是已知命令，否则路径非法
            raise ValueError(
                f"SVG path expected command at token {index}: {tokens[index]!r}"
            )
        index += 1
        count = sizes[op]
        values = [float(value) for value in tokens[index : index + count]]
        if len(values) != count:  # 参数不足说明命令被截断
            raise ValueError(f"truncated SVG command {op}")
        index += count
        if op == "M":
            commands.append({"op": "move", "point": values})
        elif op == "L":
            commands.append({"op": "line", "to": values})
        elif op == "C":
            # 三次贝塞尔：前两对为控制点，最后一对为终点
            commands.append(
                {
                    "op": "cubic",
                    "control1": values[0:2],
                    "control2": values[2:4],
                    "to": values[4:6],
                }
            )
        else:
            commands.append({"op": "close"})
    return commands


def _color(value: Any) -> list[float] | None:
    # 归一化颜色为 RGB 三分量列表：None 原样返回；单值（灰度）复制成三分量；
    # 序列取前三个分量
    if value is None:
        return None
    values = list(value) if isinstance(value, (list, tuple)) else [float(value)] * 3
    if len(values) == 1:
        values *= 3
    return [float(item) for item in values[:3]]


def _raw_paint_style(element: Mapping[str, Any]) -> dict[str, Any]:
    # 从元素原始 PDF 内容流（base64 编码）中解析绘制样式：
    # 直接扫描 PDF 内容流算符，作为 PyMuPDF 匹配缺失时的兜底样式来源
    try:
        # 原始内容流以 base64 存储，解码为 latin1 文本以便正则扫描算符
        text = base64.b64decode(str(element.get("raw_content_base64", ""))).decode(
            "latin1"
        )
    except (ValueError, UnicodeDecodeError):
        text = ""

    def last_color(operator: str) -> list[float] | None:
        # 取内容流中最后一次出现的某着色算符（rg=填充色，RG=描边色）的 RGB 值
        matches = re.findall(
            rf"([-+\d.]+)\s+([-+\d.]+)\s+([-+\d.]+)\s+{operator}\b", text
        )
        return [float(value) for value in matches[-1]] if matches else None

    widths = re.findall(r"([-+\d.]+)\s+w\b", text)  # w：线宽算符
    caps = re.findall(r"([-+\d]+)\s+J\b", text)  # J：线端（line cap）算符
    joins = re.findall(r"([-+\d]+)\s+j\b", text)  # j：连接（line join）算符
    dashes = re.findall(r"(\[[^\]]*\]\s*[-+\d.]*)\s+d\b", text)  # d：虚线数组算符
    return {
        "fill": last_color("rg"),  # 填充色（取最后一次设置）
        "stroke": last_color("RG"),  # 描边色（取最后一次设置）
        "width": float(widths[-1]) if widths else None,
        "line_cap": int(caps[-1]) if caps else None,
        "line_join": int(joins[-1]) if joins else None,
        "dashes": dashes[-1] if dashes else None,
    }


def _style_from_element(
    element: Mapping[str, Any],
    preferred_match: Mapping[str, Any] | None = None,
    *,
    transformed_stroke: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    # 综合三类来源为一个元素解析出规范化的绘制样式：
    #   1) preferred_match（运行时组件匹配到的 drawing）优先；
    #   2) 否则用抽取阶段记录的 pymupdf_match；
    #   3) 再退回原始内容流样式 _raw_paint_style；
    # 并根据 drawing_type（含 'f' 表示填充、含 's' 表示描边）决定填充/描边是否生效。
    matches = [
        instance.get("pymupdf_match") or {}
        for instance in element.get("instances", [])
        if (instance.get("pymupdf_match") or {}).get("matched")
    ]
    match = dict(preferred_match or (matches[0] if matches else {}))  # 选定样式匹配来源
    raw = _raw_paint_style(element)  # 原始内容流兜底样式
    mode = str(element.get("drawing_type", "s"))  # 绘制模式：f/s/fs
    # 仅当模式含 'f' 时才有填充色，含 's' 时才有描边色；match 优先于 raw
    fill = (_color(match.get("fill")) or raw["fill"]) if "f" in mode else None
    stroke = (_color(match.get("color")) or raw["stroke"]) if "s" in mode else None
    style = {
        "paint": mode,
        "fill": fill,
        "stroke": stroke,
        "fill_opacity": (  # 有填充则取匹配不透明度，缺省 1.0；无填充则 0.0
            float(match["fill_opacity"])
            if fill is not None and match.get("fill_opacity") is not None
            else 1.0
            if fill is not None
            else 0.0
        ),
        "stroke_opacity": (  # 有描边则取匹配不透明度，缺省 1.0；无描边则 0.0
            float(match["stroke_opacity"])
            if stroke is not None and match.get("stroke_opacity") is not None
            else 1.0
            if stroke is not None
            else 0.0
        ),
        "stroke_width": (  # 描边宽度：match -> raw -> 默认 0.5pt；无描边则 0.0
            float(match.get("width") or raw["width"] or 0.5)
            if stroke is not None
            else 0.0
        ),
        "line_cap": (  # 线端：优先 match，否则 raw
            match.get("lineCap")
            if match.get("lineCap") is not None
            else raw["line_cap"]
        ),
        "line_join": (  # 连接：优先 match，否则 raw
            match.get("lineJoin")
            if match.get("lineJoin") is not None
            else raw["line_join"]
        ),
        "dashes": match.get("dashes") or raw["dashes"] or "[] 0",  # 虚线数组，缺省实线
        "even_odd": bool(element.get("even_odd")),  # 填充规则：偶奇 or 非零
        # Closure is per subpath and already explicit in svg_path. A global
        # "any closed subpath" flag would incorrectly close the last OPEN one.
        "close_path": False,
        "layer": match.get("layer", ""),
        "style_source": (  # 记录样式来源以便溯源
            "pymupdf_component_match+raw_stream"
            if preferred_match
            else "pymupdf_match+raw_stream"
            if match
            else "raw_element_stream"
        ),
    }
    # 若提供了"经运行时仿射变换折算后的描边"，用它覆盖线宽/线端/连接/虚线
    if stroke is not None and transformed_stroke:
        if transformed_stroke.get("width_pt") is not None:
            style["stroke_width"] = float(transformed_stroke["width_pt"])
        if transformed_stroke.get("line_cap") is not None:
            style["line_cap"] = int(transformed_stroke["line_cap"])
        if transformed_stroke.get("line_join") is not None:
            style["line_join"] = int(transformed_stroke["line_join"])
        if transformed_stroke.get("dashes") is not None:
            style["dashes"] = str(transformed_stroke["dashes"])
        style["style_source"] += "+runtime_transformed_stroke"
    return style


def _weighted_median(values: Sequence[tuple[float, float]]) -> float:
    """Return a deterministic median weighted by positive page-space length.

    中文说明：返回按"页面空间长度"加权的确定性中位数。
    用于把一条路径在不同方向段上得到的多个线宽，折算为单一代表值：
    以各段的页面长度为权重排序累加，取累计权重首次达到总权重一半处的值。
    """

    ordered = sorted(  # 仅保留有限值且正权重项，按值升序排列
        (float(value), float(weight))
        for value, weight in values
        if math.isfinite(value) and math.isfinite(weight) and weight > 0.0
    )
    total = sum(weight for _, weight in ordered)  # 总权重
    if total <= 0.0:
        raise ValueError("weighted median requires a positive finite weight")
    threshold = total / 2.0  # 中位阈值：总权重的一半
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= threshold:  # 累计权重首次跨越一半，返回该值
            return value
    return ordered[-1][0]


def _cubic_point(
    start: tuple[float, float],
    control1: tuple[float, float],
    control2: tuple[float, float],
    end: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    # 计算三次贝塞尔曲线在参数 t（0..1）处的点坐标（标准 Bernstein 展开）
    inverse = 1.0 - t
    return (
        inverse**3 * start[0]
        + 3.0 * inverse**2 * t * control1[0]
        + 3.0 * inverse * t**2 * control2[0]
        + t**3 * end[0],
        inverse**3 * start[1]
        + 3.0 * inverse**2 * t * control1[1]
        + 3.0 * inverse * t**2 * control2[1]
        + t**3 * end[1],
    )


def _raw_path_segments(
    commands: Sequence[pdf_core.PathCommand], *, curve_steps: int = 16
) -> list[tuple[float, float]]:
    """Approximate raw-user-space path tangents without using frozen SVG data.

    中文说明：在"原始用户空间"（未变换）下近似计算路径各段的切向量（增量向量），
    不依赖已冻结的 SVG 数据。这些切向量用于估算描边被仿射变换后的方向相关线宽。
    曲线（c/v/y）按 curve_steps 步离散折线化；矩形 re 展开为四边；h 闭合回起点。
    返回：非退化段的 (dx, dy) 增量列表。
    """

    segments: list[tuple[float, float]] = []
    current: tuple[float, float] | None = None  # 当前点
    start: tuple[float, float] | None = None  # 当前子路径起点

    def add(first: tuple[float, float], second: tuple[float, float]) -> None:
        # 记录一段的方向增量，忽略长度近似为零的退化段
        delta = (second[0] - first[0], second[1] - first[1])
        if math.hypot(*delta) > 1e-12:
            segments.append(delta)

    def curve(
        control1: tuple[float, float],
        control2: tuple[float, float],
        end: tuple[float, float],
    ) -> None:
        # 将一段三次贝塞尔离散为 curve_steps 段折线并逐段累加
        nonlocal current
        if current is None:
            return
        origin = current
        previous = origin
        for index in range(1, curve_steps + 1):
            point = _cubic_point(
                origin, control1, control2, end, index / float(curve_steps)
            )
            add(previous, point)
            previous = point
        current = end

    for command in commands:
        operator = command.operator  # PDF 路径算符（原始命令）
        points = command.points
        if operator == "m" and points:  # moveto：更新当前点与子路径起点
            current = points[-1]
            start = current
        elif operator == "l" and points and current is not None:  # lineto：直线段
            add(current, points[-1])
            current = points[-1]
        elif operator == "c" and len(points) == 3:  # 三控制点三次贝塞尔
            curve(points[0], points[1], points[2])
        elif operator == "v" and len(points) == 2 and current is not None:
            # v：首控制点等于当前点的三次贝塞尔
            curve(current, points[0], points[1])
        elif operator == "y" and len(points) == 2 and current is not None:
            # y：末控制点等于终点的三次贝塞尔
            curve(points[0], points[1], points[1])
        elif operator == "re" and len(points) == 4:  # 矩形：展开为四条边
            for first, second in zip(points, [*points[1:], points[0]]):
                add(first, second)
            current = points[0]
            start = current
        elif operator == "h" and current is not None and start is not None:
            # h：闭合子路径，连回起点
            add(current, start)
            current = start
    return segments


def _linear_transform_metrics(matrix: pdf_core.Matrix) -> dict[str, float]:
    # 计算 2x2 仿射线性部分 [[a,b],[c,d]] 的度量：
    # 行列式、最大/最小奇异值、以及各向异性比（最大/最小奇异值之比）。
    # 奇异值通过 (A^T A) 特征值的解析闭式解求得，用于评估变换对线宽的方向性影响。
    determinant = matrix.a * matrix.d - matrix.b * matrix.c  # 行列式（面积缩放）
    squared_sum = (  # A^T A 的迹：各元素平方和
        matrix.a * matrix.a
        + matrix.b * matrix.b
        + matrix.c * matrix.c
        + matrix.d * matrix.d
    )
    # 判别式（钳制为非负以防浮点误差），用于求 A^T A 的两个特征值
    discriminant = max(0.0, squared_sum * squared_sum - 4.0 * determinant * determinant)
    largest_squared = max(0.0, (squared_sum + math.sqrt(discriminant)) / 2.0)  # 大特征值
    smallest_squared = max(0.0, (squared_sum - math.sqrt(discriminant)) / 2.0)  # 小特征值
    largest = math.sqrt(largest_squared)  # 最大奇异值
    smallest = math.sqrt(smallest_squared)  # 最小奇异值
    return {
        "determinant": determinant,
        "largest_singular_value": largest,
        "smallest_singular_value": smallest,
        # 各向异性比：接近 1 表示近似等比缩放；很大表示方向性拉伸明显
        "anisotropy_ratio": largest / smallest if smallest > 1e-12 else math.inf,
    }


def _pdf_number(value: float) -> str:
    # 将浮点数格式化为紧凑 PDF/数值字符串：保留 9 位小数后去除尾随 0 与小数点，
    # 空串回退为 "0"
    return f"{float(value):.9f}".rstrip("0").rstrip(".") or "0"


def _transformed_stroke_style(
    path: pdf_core.ParsedPath,
    outer: pdf_core.Matrix,
    *,
    pymupdf_width: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reduce a transformed PDF pen to one auditable PowerPoint width.

    For a raw unit tangent ``t`` and total affine linear part ``A``, the page
    width normal to that segment is ``w * |det(A)| / |A t|``.  PowerPoint has
    one scalar width per outline, so multi-direction paths use a page-length
    weighted median.  Missing or ambiguous source state never replaces the
    existing PyMuPDF/raw-stream fallback.

    中文说明：把"被仿射变换过的 PDF 画笔"折算为 PowerPoint 可表示的单一线宽。
    原理：对某段的原始单位切向量 t 与总仿射线性部分 A，垂直于该段的页面线宽为
    w * |det(A)| / |A t|。由于 PowerPoint 每条轮廓只有一个标量线宽，多方向路径
    采用"按页面长度加权的中位数"折算。若源状态缺失或有歧义，则返回空覆盖（{}），
    保留既有的 PyMuPDF/原始流兜底，不做替换。
    返回 (override, audit)：override 为要覆盖到样式的字段；audit 为可审计的诊断记录。
    """

    state = path.graphics_state  # 该路径的图形状态（线宽、CTM、虚线等）
    audit: dict[str, Any] = {  # 审计记录，默认状态为 fallback（未应用）
        "format": "pdf-transformed-stroke-v1",
        "path_id": path.path_id,
        "status": "fallback",
        "source": "runtime_collect_inventory",
        "raw_line_width": state.raw_line_width,
        "paint_ctm": state.ctm.values(),
        "outer_matrix": outer.values(),
        "path_ctm_consistent": path.path_ctm_consistent,
        "ext_gstate": state.ext_gstate,
        "warnings": [],
    }
    try:
        source_width = float(pymupdf_width)  # 记录 PyMuPDF 报告的线宽（若可用）以供审计
        if math.isfinite(source_width):
            audit["pymupdf_width_pt"] = source_width
    except (TypeError, ValueError):
        pass
    # 以下为一系列前置校验：任何不满足条件的情况都返回空覆盖并记录原因（reason）
    if state.raw_line_width is None:
        audit["reason"] = "missing_explicit_line_width"  # 缺少显式线宽
        return {}, audit
    raw_width = float(state.raw_line_width)
    if not math.isfinite(raw_width) or raw_width <= 0.0:
        audit["reason"] = "nonpositive_or_nonfinite_line_width"  # 线宽非正或非有限
        return {}, audit
    if not path.path_ctm_consistent:
        audit["reason"] = "path_uses_multiple_paint_transforms"  # 路径使用了多个绘制变换
        return {}, audit
    segments = _raw_path_segments(path.raw_commands)  # 原始空间下的路径切向量
    if not segments:
        audit["reason"] = "path_has_no_nondegenerate_tangent"  # 无非退化切向量
        return {}, audit

    total = pdf_core.compose(state.ctm, outer)  # 合成总变换 A = 绘制 CTM ∘ 外层矩阵
    metrics = _linear_transform_metrics(total)  # 计算行列式/奇异值/各向异性
    audit["total_matrix"] = total.values()
    audit.update(
        {
            key: round(value, 9) if math.isfinite(value) else "inf"
            for key, value in metrics.items()
        }
    )
    determinant = abs(metrics["determinant"])
    if determinant <= 1e-12 or metrics["smallest_singular_value"] <= 1e-12:
        audit["reason"] = "degenerate_stroke_transform"  # 退化变换（不可逆）
        return {}, audit

    widths: list[tuple[float, float]] = []  # (折算线宽, 页面长度权重) 列表
    for dx, dy in segments:
        raw_length = math.hypot(dx, dy)  # 原始段长
        page_dx = dx * total.a + dy * total.c  # 将切向量变换到页面空间
        page_dy = dx * total.b + dy * total.d
        page_length = math.hypot(page_dx, page_dy)  # 页面空间段长
        if raw_length <= 1e-12 or page_length <= 1e-12:
            continue
        # 垂直方向的线宽缩放因子 = |det(A)| * 原始长 / 页面长
        normal_scale = determinant * raw_length / page_length
        widths.append((raw_width * normal_scale, page_length))
    if not widths:
        audit["reason"] = "all_transformed_tangents_are_degenerate"
        return {}, audit

    width = _weighted_median(widths)  # 按页面长度加权取中位线宽
    override: dict[str, Any] = {
        "width_pt": width,
        "line_cap": state.line_cap,
        "line_join": state.line_join,
    }
    ratio = metrics["anisotropy_ratio"]
    if ratio > 1.01:  # 各向异性明显：单一线宽只能近似，记录警告
        audit["warnings"].append(
            {
                "code": "anisotropic_stroke_transform_approximated",
                "message": (
                    "PowerPoint supports one outline width; used a page-length "
                    "weighted median across transformed path tangents."
                ),
            }
        )

    # 虚线数组的变换处理：需要同时存在数组与相位
    if state.dash_array is not None and state.dash_phase is not None:
        if not state.dash_array:  # 空数组表示显式实线
            override["dashes"] = "[] 0"
            audit["dash_transform"] = "explicit_solid"
        elif ratio <= 1.0001:  # 近似等比缩放：按统一比例 sqrt(det) 缩放虚线段与相位
            uniform_scale = math.sqrt(determinant)
            dash_values = " ".join(
                _pdf_number(value * uniform_scale) for value in state.dash_array
            )
            override["dashes"] = (
                f"[{dash_values}] {_pdf_number(state.dash_phase * uniform_scale)}"
            )
            audit["dash_transform"] = "uniform_scale"
        else:  # 各向异性变换下方向相关的虚线无法用单一 DrawingML 虚线数组表示
            audit["dash_transform"] = "fallback_nonuniform"
            audit["warnings"].append(
                {
                    "code": "anisotropic_dash_transform_not_representable",
                    "message": (
                        "A direction-dependent PDF dash transform cannot be "
                        "encoded by one DrawingML custom dash array."
                    ),
                }
            )

    audit.update(  # 成功应用：记录有效线宽及各段线宽的统计信息
        {
            "status": "applied",
            "reason": None,
            "effective_width_pt": round(width, 9),
            "minimum_segment_width_pt": round(min(value for value, _ in widths), 9),
            "maximum_segment_width_pt": round(max(value for value, _ in widths), 9),
            "sample_count": len(widths),
            "sampled_page_length_pt": round(sum(weight for _, weight in widths), 9),
            "line_cap": state.line_cap,
            "line_join": state.line_join,
            "miter_limit": state.miter_limit,
        }
    )
    return override, audit


def _drawing_supports_raw_mode(raw_mode: str, drawing_mode: str) -> bool:
    # 判断某个 PyMuPDF drawing 的绘制模式能否作为原始模式的证据：
    # 原始填充 'f' 可匹配 drawing 的 'f' 或聚合的 'fs'；
    # 原始描边 's' 可匹配 's' 或 'fs'；其它情况要求完全相等
    if raw_mode == "f":
        return drawing_mode in {"f", "fs"}
    if raw_mode == "s":
        return drawing_mode in {"s", "fs"}
    return raw_mode == drawing_mode


def _drawing_geometry_bbox(drawing):
    """MuPDF rect can omit later moveto points of disconnected line paths."""
    items = drawing.get('items') or []
    if items and all(item[0] == 'l' for item in items):
        points = [point for item in items for point in item[1:]]
        return [min(p[0] for p in points), min(p[1] for p in points),
                max(p[0] for p in points), max(p[1] for p in points)]
    return drawing.get('rect') or drawing.get('scissor')


def _match_source_drawing(
    element: Mapping[str, Any],
    instance: Mapping[str, Any],
    drawings: Sequence[Mapping[str, Any]],
    claimed_seqnos: set[int] | None = None,
) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
    """Prefer verified contours, then bbox; raw f/s may match aggregated fs.

    Equal bounds do not establish identity (e.g. rectangle vs rounded box).
    Preserve an extraction occurrence when its contour is equally valid, so
    repeated geometry does not all inherit the first occurrence's color/order.
    """

    raw_mode = str(element.get("drawing_type", ""))
    bbox = [float(value) for value in instance.get("bbox", [])]
    prior = instance.get("pymupdf_match") or {}
    segments = command_segments(_svg_commands(str(instance.get("svg_path", ""))),
                                filled="f" in raw_mode)
    # 候选四元组：(bbox 距离, 模式是否完全一致的优先级, seqno, drawing)
    candidates: list[tuple[float, int, int, Mapping[str, Any]]] = []
    for drawing in drawings:
        drawing_mode = str(drawing.get("type", ""))
        if not _drawing_supports_raw_mode(raw_mode, drawing_mode):  # 模式不兼容则跳过
            continue
        rect = _drawing_geometry_bbox(drawing)
        if rect is None:
            continue
        candidates.append(
            (
                _bbox_distance(bbox, rect),
                0 if drawing_mode == raw_mode else 1,  # 精确同模式优先（0 优于 1）
                int(drawing.get("seqno") or 0),
                drawing,
            )
        )
    if not candidates:
        return None, {"status": "unmatched", "reason": "no_compatible_drawing"}
    width = max(0.0, bbox[2] - bbox[0]) if len(bbox) == 4 else 0.0
    height = max(0.0, bbox[3] - bbox[1]) if len(bbox) == 4 else 0.0
    # 容差：与尺寸成比例（2%），下限 0.12pt，避免大图形因浮点误差误判为未匹配
    tolerance = max(0.12, 0.02 * max(width, height, 1.0))
    contour_tolerance = 0.003  # pt; covers extraction rounding, not shape changes.
    exact_candidates = []
    for candidate in candidates:
        if candidate[0] > tolerance or not segments:
            continue
        candidate_drawing = candidate[3]
        evidence = contour_error(segments, drawing_segments(candidate_drawing))
        if evidence is not None and evidence <= contour_tolerance:
            exact_candidates.append((candidate, evidence))
    if exact_candidates:
        available = [
            pair for pair in exact_candidates
            if claimed_seqnos is None or pair[0][2] not in claimed_seqnos
        ]
        selection_pool = available or exact_candidates
        chosen, geometry_error = min(selection_pool, key=lambda pair: (
            0 if prior.get("matched") and pair[0][2] == prior.get("seqno") else 1,
            *pair[0][:3],
        ))
        error, _, _, drawing = chosen
    else:
        error, _, _, drawing = min(candidates, key=lambda item: item[:3])
        geometry_error = None
    audit: dict[str, Any] = {
        "status": "matched" if error <= tolerance else "unmatched",
        "raw_type": raw_mode,
        "drawing_type": str(drawing.get("type", "")),
        "bbox_error_pt": round(float(error), 6),
        "tolerance_pt": round(float(tolerance), 6),
        "seqno": drawing.get("seqno"),
        "contour_verified": bool(exact_candidates),
        "contour_error_pt": geometry_error,
        "contour_tolerance_pt": contour_tolerance,
        "upstream_contour_rejected": bool(
            exact_candidates and prior.get("matched")
            and not any(c[0][2] == prior.get("seqno") for c in exact_candidates)
        ),
        "group_opacity": deepcopy(drawing.get("group_opacity_evidence")),
        "bbox_source": "line_endpoints" if drawing.get('items') and all(
            item[0] == 'l' for item in drawing['items']) else "drawing_rect",
    }
    if error > tolerance:  # 误差超容差：判为未匹配
        audit["reason"] = "bbox_error_exceeds_tolerance"
        return None, audit
    # 记录本次运行时匹配是否替换了上游抽取阶段的匹配（seqno/type 不同）
    audit["replaced_upstream_match"] = bool(
        prior.get("matched")
        and (
            prior.get("seqno") != drawing.get("seqno")
            or prior.get("type") != drawing.get("type")
        )
    )
    if claimed_seqnos is not None and drawing.get("seqno") is not None:
        claimed_seqnos.add(int(drawing["seqno"]))
        audit["occurrence_consumed_match"] = True
    return drawing, audit


def _resolved_instance_z(
    element: Mapping[str, Any],
    instance: Mapping[str, Any],
    source_drawing: Mapping[str, Any] | None,
    style_match: Mapping[str, Any],
    instance_index: int,
) -> tuple[float, dict[str, Any]]:
    """Resolve paint order for one occurrence instead of for the whole element.

    Extraction performs a consuming, one-to-one PyMuPDF match. Preserve that
    match when its contour is not disproved: the recovery-time matcher is
    non-consuming and repeated, identical bboxes could otherwise all select the
    earliest drawing. For an unmatched raw ``f`` or ``s`` occurrence, recovery
    can still match the corresponding component of an aggregated PyMuPDF ``fs``
    drawing. Its seqno is the best available paint-order evidence.

    ``display_number`` remains a last-resort fallback. It is an inventory
    identifier, not a PDF paint-order value, so provenance makes this fallback
    visible instead of silently treating it as authoritative.

    中文说明：为"单个出现（occurrence/instance）"解析绘制顺序 z（而非整个元素）。
    优先级：
      1) 未被精确轮廓证据推翻的上游一对一匹配 seqno；
      2) 运行时组件匹配到的 drawing seqno（针对聚合 fs 的分量）；
      3) 兜底用 display_number（仅为清单标识，非真实绘制顺序，故显式标注来源）。
    另加一个基于实例序号的极小 tie_breaker，保证相同 z 的稳定排序。
    返回 (resolved_z, audit)。
    """

    upstream = instance.get("pymupdf_match") or {}
    if (upstream.get("matched") and upstream.get("seqno") is not None
            and not style_match.get("upstream_contour_rejected")):
        base_z = float(upstream["seqno"])  # 最优：上游一对一匹配的绘制序号
        source = "extraction_pymupdf_one_to_one"
    elif (
        style_match.get("status") == "matched"
        and source_drawing is not None
        and source_drawing.get("seqno") is not None
    ):
        base_z = float(source_drawing["seqno"])  # 次优：运行时组件匹配的绘制序号
        source = "runtime_component_match"
    else:
        base_z = float(element.get("display_number", 0))  # 兜底：清单显示号（非绘制序）
        source = "inventory_display_number_fallback"

    tie_breaker = instance_index / 10_000.0  # 同一元素多实例的稳定次序微扰
    resolved = base_z + tie_breaker
    return resolved, {
        "source": source,
        "base_z": base_z,
        "instance_tie_breaker": tie_breaker,
        "resolved_z": resolved,
        "raw_type": str(element.get("drawing_type", "")),
        "matched_drawing_type": (
            str(source_drawing.get("type", ""))
            if source_drawing is not None
            else None
        ),
    }


def _exact_path_commands(obj: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    commands = obj.get("geometry", {}).get("exact_path", {}).get("commands")
    if not isinstance(commands, list) or not commands:
        return None
    if not all(isinstance(command, Mapping) for command in commands):
        return None
    return commands


def _path_topology(commands: Sequence[Mapping[str, Any]]) -> tuple[Any, ...]:
    return tuple(
        (
            str(command.get("op", "")),
            tuple(
                len(command.get(key, []))
                if isinstance(command.get(key, []), (list, tuple))
                else -1
                for key in ("p", "c1", "c2")
            ),
        )
        for command in commands
    )


def _path_coordinate_values(
    commands: Sequence[Mapping[str, Any]],
) -> list[float] | None:
    values: list[float] = []
    for command in commands:
        for key in ("p", "c1", "c2"):
            raw = command.get(key)
            if raw is None:
                continue
            if not isinstance(raw, (list, tuple)):
                return None
            try:
                values.extend(float(value) for value in raw)
            except (TypeError, ValueError):
                return None
    return values


def _path_coordinate_error(
    first: Sequence[Mapping[str, Any]], second: Sequence[Mapping[str, Any]]
) -> float | None:
    if _path_topology(first) != _path_topology(second):
        return None
    first_values = _path_coordinate_values(first)
    second_values = _path_coordinate_values(second)
    if first_values is None or second_values is None or len(first_values) != len(second_values):
        return None
    return max(
        (abs(left - right) for left, right in zip(first_values, second_values)),
        default=0.0,
    )


def _closed_fill_commands(commands: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Effective fill contours, used ONLY for fill/stroke equality checks."""
    result: list[dict[str, Any]] = []
    active = False
    for command in commands:
        op = str(command.get("op", "")).upper()
        if op == "M" and active:
            result.append({"op": "Z"})
        result.append(deepcopy(command))
        active = op != "Z"
    if active:
        result.append({"op": "Z"})
    return result


def _dedupe_fill_stroke(
    scene: Mapping[str, Any],
    *,
    epsilon_pt: float = 1e-3,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # 合并"同一矢量几何的独立填充对象与独立描边对象"为单个既填充又描边的对象。
    # PDF 常把同一轮廓的填充与描边拆成两个绘制，这里按几何签名配对并合并样式，
    # 使 PPTX 中呈现为一个可编辑形状。返回 (合并后的场景, 合并记录)。
    output: list[dict[str, Any]] = []
    consumed: set[str] = set()  # 已被合并消耗的对象 id
    records: list[dict[str, Any]] = []
    indexed = [(index, dict(raw)) for index, raw in enumerate(scene.get("objects", []))]
    fills = [
        (index, item)
        for index, item in indexed
        if _exact_path_commands(item) is not None
        and (item.get("canonical_style", {}).get("fill", {}).get("type") != "none"
             or item.get("style", {}).get("gradient"))
        and item.get("canonical_style", {}).get("stroke", {}).get("type") == "none"
    ]
    strokes = [
        (index, item)
        for index, item in indexed
        if _exact_path_commands(item) is not None
        and item.get("canonical_style", {}).get("stroke", {}).get("type") != "none"
        and item.get("canonical_style", {}).get("fill", {}).get("type") == "none"
        and not item.get("style", {}).get("gradient")
    ]
    consumed_strokes: set[str] = set()
    for _, fill in fills:
        fill_commands = _exact_path_commands(fill)
        if fill_commands is None:
            continue
        candidates: list[tuple[float, int, dict[str, Any]]] = []
        for stroke_index, stroke in strokes:
            if str(stroke["id"]) in consumed_strokes:
                continue
            stroke_commands = _exact_path_commands(stroke)
            if stroke_commands is None:
                continue
            error = _path_coordinate_error(fill_commands, stroke_commands)
            if error is None:
                # Pure fills close implicitly, but the stroked contour must
                # actually contain that closure. Never close an open stroke.
                error = _path_coordinate_error(_closed_fill_commands(fill_commands), stroke_commands)
            if error is None or error > epsilon_pt:
                continue
            fill_z, stroke_z = float(fill.get("z", 0)), float(stroke.get("z", 0))
            if fill_z > stroke_z:
                continue  # cannot reorder a stroke below its own opaque fill
            box = fill.get("paint_bbox_page", fill.get("bbox", []))
            interleaved = False
            for _, other in indexed:
                if other["id"] in {fill["id"], stroke["id"]} or not fill_z < float(other.get("z", 0)) < stroke_z:
                    continue
                b = other.get("paint_bbox_page", other.get("bbox", []))
                if len(box) != 4 or len(b) != 4 or (box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3]):
                    interleaved = True
                    break
            if interleaved:
                continue
            if error is not None and error <= epsilon_pt:
                candidates.append((error, stroke_index, stroke))
        if not candidates:
            continue
        error, _, stroke = min(candidates, key=lambda item: (item[0], item[1]))
        consumed_strokes.add(str(stroke["id"]))
        # Keep the exact STROKED geometry (including the closing edge), and
        # transplant fill paint. Starting with the open fill lost this edge.
        merged = deepcopy(stroke)
        merged["id"] = f"PAIR_{fill['id']}_{stroke['id']}"  # 合并后的新 id
        merged["z"] = min(float(fill.get("z", 0)), float(stroke.get("z", 0)))  # 取较小 z
        merged["canonical_style"]["stroke"] = deepcopy(  # 并入描边规范样式
            stroke["canonical_style"]["stroke"]
        )
        for key in ("fill", "fill_rule", "gradient"):
            if key in fill["canonical_style"]:
                merged["canonical_style"][key] = deepcopy(fill["canonical_style"][key])
        for key in ("fill", "fill_alpha", "gradient"):
            if key in fill.get("style", {}):
                merged.setdefault("style", {})[key] = deepcopy(fill["style"][key])
        if "exact_path" in merged.get("geometry", {}):
            merged["geometry"]["exact_path"]["fill_rule"] = fill["canonical_style"].get("fill_rule", "nonzero")
        merged["source_atom_ids"] = sorted(set(fill.get("source_atom_ids", [fill["id"]])) |
                                           set(stroke.get("source_atom_ids", [stroke["id"]])))
        source_style = merged["canonical_style"].setdefault("source_style", {})
        source_style.update({k: deepcopy(v) for k, v in fill["canonical_style"].get("source_style", {}).items()
                             if k in {"fill", "fill_opacity", "even_odd", "gradient"}})
        source_style["paint"] = "fs"
        stroke_source = stroke["canonical_style"].get("source_style", {})
        for key in (  # 从描边对象拷贝描边相关的原始样式字段
            "stroke",
            "stroke_opacity",
            "stroke_width",
            "dashes",
            "line_cap",
            "line_join",
        ):
            if key in stroke_source:
                source_style[key] = deepcopy(stroke_source[key])
        merged.setdefault("style", {})["line"] = deepcopy(  # 并入描边的 line 样式
            stroke.get("style", {}).get("line", {})
        )
        merged.setdefault("provenance", {})["merged_fill_stroke_ids"] = [  # 记录来源 id
            fill["id"],
            stroke["id"],
        ]
        output.append(merged)
        consumed.update({str(fill["id"]), str(stroke["id"])})
        records.append(
            {
                "result": merged["id"],
                "members": [fill["id"], stroke["id"]],
                "max_coordinate_error_pt": error,
                "epsilon_pt": epsilon_pt,
            }
        )
    output.extend(  # 未被合并的对象原样保留
        deepcopy(item)
        for item in scene.get("objects", [])
        if str(item["id"]) not in consumed
    )
    result = deepcopy(scene)
    result["objects"] = sorted(  # 按 (z, id) 稳定排序，保证绘制顺序确定
        output, key=lambda item: (float(item.get("z", 0)), str(item["id"]))
    )
    return result, records


def _connector_arrow_label(node: Mapping[str, Any]) -> dict[str, Any] | None:
    """Recompute the high-confidence 4-vertex-shaft + triangle semantic.

    中文说明：对一个 Scene 节点重新识别"复合箭头"语义（4 顶点箭身 + 三角箭头）。
    先把节点几何归一化为标准子路径（line/cubic/close），复用 pdf_shape_harness 的
    子路径归一化与复合箭头分类器；仅当置信度 >= 0.95 时才返回一个原生箭头标签，
    供后续生成 PowerPoint 原生箭头形状。返回标签字典或 None（低置信度）。
    """

    normalized_geometry: list[dict[str, Any]] = []
    current: list[float] | None = None
    start: list[float] | None = None
    # 遍历节点几何，统一为带 from/to 的显式段表示（兼容 move/line/cubic/close 及缩写）
    for raw in node.get("geometry", []):
        op = str(raw.get("op", "")).lower()
        if op in {"move", "m"}:
            current = [float(value) for value in raw.get("point", raw.get("p", []))]
            start = list(current)
        elif op in {"line", "l"} and current is not None:
            end = [float(value) for value in raw.get("to", raw.get("p", []))]
            normalized_geometry.append({"op": "line", "from": current, "to": end})
            current = end
        elif op in {"cubic", "c"} and current is not None:
            end = [float(value) for value in raw.get("to", raw.get("p", []))]
            normalized_geometry.append(
                {
                    "op": "cubic",
                    "from": current,
                    "control1": deepcopy(raw.get("control1", raw.get("c1"))),
                    "control2": deepcopy(raw.get("control2", raw.get("c2"))),
                    "to": end,
                }
            )
            current = end
        elif op in {"close", "z"}:  # 闭合回到子路径起点
            normalized_geometry.append({"op": "close"})
            current = list(start) if start is not None else None
            start = None
        else:
            normalized_geometry.append(deepcopy(raw))

    # 复用形状工具：归一化子路径 -> 子路径摘要 -> 复合箭头分类
    summaries = [
        pdf_shape_harness._subpath_summary(item)
        for item in pdf_shape_harness._normalized_subpaths_from_graph_geometry(
            normalized_geometry
        )
    ]
    record = {"normalized_subpaths": summaries}
    recognition = pdf_shape_harness._classify_compound_arrow(record, node)
    if recognition is None or float(recognition.get("confidence", 0.0)) < 0.95:
        return None  # 置信度不足，不作为原生箭头
    return {
        "visual_id": str(node["id"]),
        "source_atom_ids": [str(node["id"])],
        "bbox": deepcopy(node.get("bbox", [])),
        "z": node.get("z", 0),
        "ppt_native_label": "connector_arrow",  # 原生标签：连接线箭头
        "confidence": recognition["confidence"],
        "export_policy": "review_native_arrow_policy",
        "review_status": recognition["review_status"],
        "exact_fallback": "native_freeform",  # 兜底导出为自由曲线
        "compound_recognition": recognition,
        "normalized_geometry": normalized_geometry,
    }


def _stable_shape_scene(
    extraction_dir: Path,
    source_graph: Mapping[str, Any],
    *,
    recovery_config: RecoveryConfig | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    # 从稳定矢量清单（elements.json + selection_state.json + input.pdf）重建"形状场景"。
    # 这是恢复管线的核心步骤：为每个选中元素的每个实例解析样式、渐变、变换后描边、
    # 绘制顺序 z，构造几何图节点，再经 pptx_scene_adapter 转为 Scene，并合并填充/描边对。
    # 返回 (scene 场景, report 报告, manifest 箭头清单)。
    recovery_config = recovery_config or load_recovery_config()
    state = _read_json(extraction_dir / "selection_state.json")  # 选择状态（含 shape_ids）
    payload = _read_json(extraction_dir / "elements.json")  # 元素清单
    elements = {str(item["element_id"]): item for item in payload["elements"]}  # 按 id 索引
    with fitz.open(extraction_dir / "input.pdf") as document:
        drawings, group_opacity_report = recover_group_opacity(
            document[0].get_drawings(extended=True)
        )
        runtime_inventory = pdf_core.collect_inventory(document)  # 运行时路径清单（含 CTM）
        gradients_by_path, gradient_records = extract_path_gradients(  # 恢复轴向渐变
            document, runtime_inventory
        )
        clipped_shadings = extract_clipped_shadings(document, runtime_inventory)
    nodes: list[dict[str, Any]] = []  # 重建后的几何图节点
    # A single PyMuPDF ``fs`` drawing can legitimately serve one raw fill and
    # one raw stroke inventory entry, but repeated occurrences of the same raw
    # mode must consume distinct display-list entries.  Keeping one claimed set
    # per raw mode restores occurrence-specific z-order without preventing the
    # later fill/stroke merge from sharing an ``fs`` occurrence.
    claimed_drawing_seqnos: dict[str, set[int]] = {}
    style_matches: list[dict[str, Any]] = []  # 样式匹配审计
    transformed_strokes: list[dict[str, Any]] = []  # 变换后描边审计
    missing_ids = [value for value in state.get("shape_ids", []) if value not in elements]
    if missing_ids:  # 选中元素必须都存在于 elements.json
        raise ValueError(f"selected elements missing from elements.json: {missing_ids[:5]}")
    for element_id in state.get("shape_ids", []):  # 遍历所有选中形状元素
        element = elements[element_id]
        runtime_record = runtime_inventory.records.get(str(element.get("path_id", "")))
        for instance_index, instance in enumerate(element.get("instances", []), start=1):
            # 每个元素可能有多个实例（重复放置），逐实例处理
            raw_mode = str(element.get("drawing_type", ""))
            source_drawing, audit = _match_source_drawing(  # 样式及 occurrence 顺序匹配
                element,
                instance,
                drawings,
                claimed_drawing_seqnos.setdefault(raw_mode, set()),
            )
            audit = {
                "element_id": element_id,
                "instance_id": instance.get("instance_id"),
                **audit,
            }
            style_matches.append(audit)
            transformed_style: dict[str, Any] = {}
            stroke_audit: dict[str, Any] | None = None
            if "s" in str(element.get("drawing_type", "")):  # 含描边才计算变换后线宽
                if runtime_record is None:  # 运行时清单缺该路径：记录兜底
                    stroke_audit = {
                        "format": "pdf-transformed-stroke-v1",
                        "path_id": element.get("path_id"),
                        "status": "fallback",
                        "reason": "runtime_path_id_not_found",
                        "warnings": [],
                    }
                else:
                    page = int(instance.get("page", 0))
                    candidates = [  # 取同一页的运行时实例
                        item
                        for item in runtime_record.instances
                        if int(item.page) == page
                    ]
                    if candidates:
                        runtime_instance = min(  # 取 bbox 最接近的运行时实例
                            candidates,
                            key=lambda item: _bbox_distance(
                                instance.get("bbox", []), item.bbox
                            ),
                        )
                        preferred_width = (  # 优先用匹配 drawing 的线宽，否则用上游匹配线宽
                            source_drawing.get("width")
                            if source_drawing is not None
                            else (instance.get("pymupdf_match") or {}).get("width")
                        )
                        transformed_style, stroke_audit = _transformed_stroke_style(  # 折算描边
                            runtime_record.path,
                            runtime_instance.matrix,
                            pymupdf_width=preferred_width,
                        )
                        stroke_audit["runtime_instance_bbox"] = [
                            round(float(value), 9) for value in runtime_instance.bbox
                        ]
                    else:  # 该页无匹配实例：兜底
                        stroke_audit = {
                            "format": "pdf-transformed-stroke-v1",
                            "path_id": element.get("path_id"),
                            "status": "fallback",
                            "reason": "runtime_page_instance_not_found",
                            "warnings": [],
                        }
                stroke_audit.update(
                    {
                        "element_id": element_id,
                        "instance_id": instance.get("instance_id"),
                    }
                )
                transformed_strokes.append(stroke_audit)
            style = _style_from_element(  # 综合解析该实例最终样式（含变换后描边覆盖）
                element,
                source_drawing,
                transformed_stroke=transformed_style,
            )
            gradient_candidates = [  # 取同页、已成功应用的渐变候选
                record
                for record in gradients_by_path.get(
                    str(element.get("path_id", "")), []
                )
                if record.get("status") == "applied"
                and int(record.get("page", 0)) == int(instance.get("page", 0))
            ]
            if gradient_candidates:
                gradient_match = min(  # 取 bbox 最接近的渐变并挂到样式上
                    gradient_candidates,
                    key=lambda record: _bbox_distance(
                        instance.get("bbox", []), record.get("bbox", [])
                    ),
                )
                style["gradient"] = deepcopy(gradient_match["gradient"])
            resolved_z, z_order_audit = _resolved_instance_z(  # 解析该实例的绘制顺序 z
                element,
                instance,
                source_drawing,
                audit,
                instance_index,
            )
            if gradient_candidates and gradient_match.get("paint_seqno") is not None:
                resolved_z = float(gradient_match["paint_seqno"]) + instance_index / 10_000
                z_order_audit = {
                    **z_order_audit,
                    "source": gradient_match["paint_order_source"],
                    "base_z": gradient_match["paint_seqno"],
                    "resolved_z": resolved_z,
                }
            audit["z_order"] = deepcopy(z_order_audit)
            nodes.append(  # 构造几何图节点：id/几何/样式/z/溯源
                {
                    "id": f"{element_id}_I{instance_index:03d}",
                    "kind": "path",
                    "bbox": [float(value) for value in instance["bbox"]],
                    "z": resolved_z,
                    "geometry": _svg_commands(str(instance["svg_path"])),  # 解析 SVG 路径命令
                    "style": style,
                    "provenance": {
                        "element_id": element_id,
                        "instance_id": instance.get("instance_id"),
                        "path_id": element.get("path_id"),
                        "style_match": deepcopy(audit),
                        "effective_geometry": instance.get("effective_geometry"),
                        "is_clip_color_supply": bool(element.get("is_clip_color_supply")),
                        "z_order": z_order_audit,
                        "transformed_stroke": deepcopy(stroke_audit),
                    },
                }
            )
    for record in clipped_shadings:
        if record['status'] != 'applied':
            continue
        nodes.append({
            'id': record['id'], 'kind': 'path', 'bbox': record['bbox'],
            'z': float(record['paint_seqno']) + 0.0001,
            'geometry': _svg_commands(record['svg_path']),
            'style': {'paint': 'f', 'fill': None, 'stroke': None,
                      'fill_opacity': 1.0, 'stroke_opacity': 0.0,
                      'gradient': deepcopy(record['gradient']),
                      'even_odd': record['even_odd'],
                      'style_source': 'explicit_shading_with_exact_clip'},
            'provenance': {'clipped_shading': deepcopy(record)},
        })
    graph = {  # 组装几何图（仅矢量路径节点，无边），页面几何取自 source_graph
        "schema_version": 1,
        "source_pdf": "input.pdf",
        "page_number": 1,
        "page": deepcopy(source_graph["page"]),
        "statistics": {"path_count": len(nodes)},
        "nodes": nodes,
        "edges": [],
    }
    scene, adapter_report = pptx_scene_adapter.geometry_graph_to_scene(graph)  # 几何图 -> Scene
    shading_by_id = {r['id']: r for r in clipped_shadings if r['status'] == 'applied'}
    for obj in scene.get('objects', []):
        if obj['id'] in shading_by_id:
            obj.setdefault('provenance', {})['clipped_shading'] = deepcopy(shading_by_id[obj['id']])
    pdf_shape_harness._prepare_render_scene(scene)  # 预处理 Scene 以便渲染
    for obj in scene.get("objects", []):
        # 把预设形状 TRIANGLE 规范为 ISOSCELES_TRIANGLE（等腰三角形，PPT 预设名）
        if obj.get("type") == "preset_shape" and obj.get("preset") == "TRIANGLE":
            obj["preset"] = "ISOSCELES_TRIANGLE"
    scene, merges = _dedupe_fill_stroke(
        scene, epsilon_pt=recovery_config.fill_stroke_match_epsilon_pt
    )  # 合并同几何的填充/描边对

    labels: list[dict[str, Any]] = []  # 原生箭头标签
    manifest_vectors: list[dict[str, Any]] = []  # 箭头对应的矢量清单
    node_by_id = {str(node["id"]): node for node in nodes}
    for obj in scene.get("objects", []):
        source_ids = [str(value) for value in obj.get("source_atom_ids", [])]
        # 仅处理"单一源原子"的对象，且该源原子存在于节点表中
        if len(source_ids) != 1 or source_ids[0] not in node_by_id:
            continue
        label = _connector_arrow_label(node_by_id[source_ids[0]])  # 尝试识别复合箭头
        if label is None:
            continue
        # Fill/stroke pair merging changes the render-object id but not the
        # stable source atom. Propagate the semantic under the actual id.
        # 填充/描边合并会改变渲染对象 id 但不改变源原子，这里把语义挂到实际 id 上
        label["visual_id"] = str(obj["id"])
        label["source_atom_ids"] = source_ids
        obj.setdefault("provenance", {})["connector_arrow"] = deepcopy(
            label["compound_recognition"]
        )
        # 标记该对象在 DrawingML 中用独立子路径（a:path）绘制，便于箭头分段
        obj.setdefault("geometry", {})["drawingml_path_mode"] = "separate_a_paths"
        labels.append(label)
        manifest_node = deepcopy(node_by_id[source_ids[0]])  # 清单节点用归一化几何
        manifest_node["id"] = str(obj["id"])
        manifest_node["geometry"] = deepcopy(label.pop("normalized_geometry"))
        manifest_vectors.append(manifest_node)

    report = {  # 汇总各子步骤的统计与审计记录
        "adapter": adapter_report,
        "fill_stroke_merges": merges,
        "fill_stroke_match_epsilon_pt": recovery_config.fill_stroke_match_epsilon_pt,
        "group_opacity": group_opacity_report,
        "style_matching": {
            "matched_count": sum(item["status"] == "matched" for item in style_matches),
            "unmatched_count": sum(item["status"] != "matched" for item in style_matches),
            "component_fs_count": sum(  # 原始 f/s 通过聚合 fs 分量匹配成功的计数
                item.get("raw_type") in {"f", "s"}
                and item.get("drawing_type") == "fs"
                and item["status"] == "matched"
                for item in style_matches
            ),
            "replaced_upstream_match_count": sum(
                bool(item.get("replaced_upstream_match")) for item in style_matches
            ),
            "records": style_matches,
        },
        "transformed_strokes": {  # 变换后描边报告：应用/兜底/各向异性/警告计数
            "format": "pdf-transformed-stroke-report-v1",
            "runtime_inventory_path_count": len(runtime_inventory.records),
            "applied_count": sum(
                item.get("status") == "applied" for item in transformed_strokes
            ),
            "fallback_count": sum(
                item.get("status") != "applied" for item in transformed_strokes
            ),
            "anisotropic_count": sum(
                any(
                    warning.get("code")
                    == "anisotropic_stroke_transform_approximated"
                    for warning in item.get("warnings", [])
                )
                for item in transformed_strokes
            ),
            "warning_count": sum(
                len(item.get("warnings", [])) for item in transformed_strokes
            ),
            "records": transformed_strokes,
        },
        "gradients": {  # 渐变恢复报告：应用/不支持计数
            "format": "pdf-axial-gradient-recovery-v1",
            "record_count": len(gradient_records),
            "applied_count": sum(
                item.get("status") == "applied" for item in gradient_records
            ),
            "unsupported_count": sum(
                item.get("status") != "applied" for item in gradient_records
            ),
            "records": gradient_records,
            "rendering_warning": (
                "Native PPTX retains all gradient stops. LibreOffice 7.3 may "
                "reduce multi-stop gradients to two colors; applied_count "
                "means source parsing succeeded, not render fidelity verified."
                if any(len(item.get("gradient", {}).get("stops", [])) > 2
                       for item in gradient_records) else None
            ),
        },
        'clipped_shadings': {
            'record_count': len(clipped_shadings),
            'applied_count': sum(r['status'] == 'applied' for r in clipped_shadings),
            'unsupported_count': sum(r['status'] != 'applied' for r in clipped_shadings),
            'records': clipped_shadings,
        },
        "connector_arrow_count": len(labels),  # 识别出的原生箭头数量
    }
    manifest = {"visual_vectors": manifest_vectors, "native_labels": labels}  # 箭头清单
    return scene, report, manifest


def _copy_image_assets(
    source_graph_dir: Path, work_dir: Path, scene: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    # 把 Scene 中所有图片对象引用的资源文件复制到 work_dir/assets，
    # 并把对象路径改写为运行目录相对路径（assets/xxx），同时记录 sha256 供去重与溯源。
    # 会递归展开嵌套 components 内的对象。返回 (改写后的场景, 报告)。
    result = deepcopy(scene)
    asset_dir = work_dir / "assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    objects = list(result.get("objects", []))
    pending = list(result.get("components", []))
    while pending:  # 广度优先展开所有嵌套组件中的对象
        component = pending.pop(0)
        objects.extend(component.get("objects", []))
        pending.extend(component.get("components", []))
    for obj in objects:
        if obj.get("type") != "image":  # 仅处理图片对象
            continue
        raw = Path(str(obj.get("path", "")))  # 对象中记录的原始资源相对路径
        source = source_graph_dir / raw
        if not source.is_file() and raw.parts and raw.parts[0] == "assets":
            source = source_graph_dir / raw
        if not source.is_file():  # 源文件缺失：记录 missing 并跳过
            records.append(
                {"object_id": obj.get("id"), "status": "missing", "path": raw.as_posix()}
            )
            continue
        destination = asset_dir / source.name
        if not destination.exists() or _sha256(destination) != _sha256(source):
            shutil.copy2(source, destination)  # 目标不存在或内容不同才复制（去重）
        obj["path"] = (Path("assets") / destination.name).as_posix()  # 改写为运行目录相对路径
        obj["asset_sha256"] = _sha256(destination)
        geometry_asset = obj.get("geometry", {}).get("asset")
        if isinstance(geometry_asset, dict):  # 同步更新几何中记录的资源摘要
            geometry_asset["sha256"] = obj["asset_sha256"]
            geometry_asset.pop("sha256_16", None)
        records.append(
            {
                "object_id": obj.get("id"),
                "status": "copied",
                "path": obj["path"],
                "sha256": obj["asset_sha256"],
            }
        )
    return result, {
        "image_count": sum(item.get("type") == "image" for item in objects),
        "records": records,
    }


def _duplicate_image_bbox_report(scene: Mapping[str, Any]) -> dict[str, Any]:
    # 检测"包围盒重复"的图片对象：多个图片落在同一 bbox（圆整到 3 位）上可能存在歧义，
    # 生成诊断报告（并不修改场景）。返回歧义计数与记录。
    by_bbox: dict[str, list[str]] = {}
    for obj in scene.get("objects", []):
        if obj.get("type") != "image":
            continue
        key = json.dumps(_round_floats(obj.get("bbox", []), 3), separators=(",", ":"))  # bbox 键
        by_bbox.setdefault(key, []).append(str(obj.get("id")))
    ambiguous = [  # 同一 bbox 出现多个图片即为歧义
        {"bbox": json.loads(key), "object_ids": ids}
        for key, ids in by_bbox.items()
        if len(ids) > 1
    ]
    return {"ambiguous_bbox_count": len(ambiguous), "records": ambiguous}


def _merge_passthrough(
    vector_scene: Mapping[str, Any], passthrough_scene: Mapping[str, Any]
) -> dict[str, Any]:
    # 把"直通对象"（文本 text 与图片 image）并入矢量场景：先剔除矢量场景里的文本/图片，
    # 再加入直通场景中的文本/图片，最后按 (z, id) 稳定排序。用于原生箭头候选生成后重新拼装。
    result = deepcopy(vector_scene)
    passthrough = [
        deepcopy(item)
        for item in passthrough_scene.get("objects", [])
        if item.get("type") in {"text", "image"}
    ]
    result["objects"] = sorted(
        [
            item
            for item in result.get("objects", [])
            if item.get("type") not in {"text", "image"}
        ]
        + passthrough,
        key=lambda item: (float(item.get("z", 0)), str(item["id"])),
    )
    return result


def _candidate(
    exact_ungrouped: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    mode: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # 基于未分组的精确场景与箭头清单，生成一个"原生箭头候选"场景。
    # mode == "right_arrow" 走 block（块箭头）模式，否则走 connector（连接线）模式。
    # 生成后把文本/图片直通对象重新并入，并写入候选溯源信息。返回 (场景, 报告)。
    scene, report = build_native_arrow_scene(
        exact_ungrouped,
        manifest,
        head_width="med",
        head_length="med",
        line_scale=1.0,
        arrow_mode="block" if mode == "right_arrow" else "connector",  # 选择箭头呈现模式
        block_head_adjustment="start_ratio",
        freeform_policy="preserve",
        omit_ids=set(),
        separate_arrow_policy="auto",
        separate_head_width="med",
        separate_head_length="med",
    )
    scene = _merge_passthrough(scene, exact_ungrouped)  # 并回文本/图片
    scene.setdefault("provenance", {})["candidate"] = {
        "mode": mode,
        "exact_fallback": "exact_grouped",  # 候选失败时回退到分组精确基线
    }
    return scene, report


def recover_scene(
    extraction_dir: Path,
    work_dir: Path,
    *,
    restore_image_crops: bool = True,
    group_exact_arrows: bool = True,
) -> dict[str, Any]:
    """Recover editable Scene candidates from a prepared all-vector case.

    The returned mapping always contains ``exact_scene``, ``candidates``,
    ``reports`` and ``recommended_candidate``. Candidate-specific failures are
    reported without invalidating the grouped exact baseline.

    中文说明：本函数是恢复管线的主入口，把一份"全矢量案例"重建为可编辑的 Scene 候选。
    编排顺序大致为：
      1) _validate_case            输入案例预检；
      2) geometry_graph            提取页面几何图（仅用于图片放置与页面尺寸）；
      3) _copy_image_assets        复制图片资源并改写路径；
      4) native_text_objects /     解析原生文本，并对不可靠文本 span 做栅格化兜底；
         rasterize_unreliable_text_spans
      5) restore_rectangular_image_clips  可选恢复图片矩形裁剪；
      6) _stable_shape_scene       从稳定清单重建矢量形状场景（核心）；
      7) repair_nonzero_compound_overlaps 修复复合填充自重叠；
      8) 组装 exact_ungrouped（未分组精确场景，含文本/图片/形状）；
      9) group_compound_arrows     分组复合箭头，得到 exact_scene（分组精确基线）；
     10) _candidate                另外生成 right_arrow / connector 两个原生箭头候选；
     11) 汇总 reports 并把结果写入 work_dir/reports/recovery.json。
    返回值始终包含 exact_scene / candidates / reports / recommended_candidate。
    候选级别的失败会被记录但不会破坏分组精确基线。
    参数 restore_image_crops：是否恢复图片矩形裁剪；
    参数 group_exact_arrows：是否对精确基线分组复合箭头。
    """

    extraction_dir = Path(extraction_dir).resolve()
    work_dir = Path(work_dir).resolve()
    state, validation, input_preflight = _validate_case(extraction_dir)  # 步骤1：输入预检
    work_dir.mkdir(parents=True, exist_ok=True)
    source_graph_dir = work_dir / "source_graph"
    source_graph = geometry_graph.extract_page_graph(  # 步骤2：提取页面几何图（第0页，预览放大3倍）
        extraction_dir / "input.pdf", source_graph_dir, page_number=0, preview_scale=3.0
    )
    with fitz.open(extraction_dir / "input.pdf") as document:
        pdf_shape_harness._assign_image_z_from_bboxlog(  # 依据 bboxlog 为图片赋绘制顺序 z
            source_graph, document[0].get_bboxlog(layers=True)
        )
    # The source graph is used only for image placement and page geometry.
    # Every vector contour, including formula contours, is reconstructed from
    # the stable inventory below so paths are neither duplicated nor rasterized.
    # 源几何图仅用于图片放置与页面几何。所有矢量轮廓（含公式轮廓）都从下方稳定
    # 清单重建，因此路径既不会被重复也不会被栅格化。
    passthrough_graph = deepcopy(source_graph)
    passthrough_graph["nodes"] = [  # 只保留图片节点作为"直通图"
        node for node in source_graph.get("nodes", []) if node.get("kind") == "image"
    ]
    passthrough_graph["edges"] = []
    source_scene, source_report = pptx_scene_adapter.geometry_graph_to_scene(  # 直通图 -> 场景
        passthrough_graph
    )
    pdf_shape_harness._prepare_render_scene(source_scene)
    source_scene, image_asset_report = _copy_image_assets(  # 步骤3：复制图片资源
        source_graph_dir, work_dir, source_scene
    )

    text_objects, text_report = native_text_objects(extraction_dir / "input.pdf")  # 步骤4：原生文本
    text_objects, text_fallback_objects, text_fallback_report = (
        rasterize_unreliable_text_spans(  # 对不可靠文本 span 栅格化兜底
            extraction_dir / "input.pdf",
            text_objects,
            text_report,
            work_dir / "assets" / "text_fallback",
            run_dir=work_dir,
        )
    )
    text_report["extracted_native_text_object_count"] = text_report["native_text_object_count"]
    text_report["native_text_object_count"] = len(text_objects)
    text_report["raster_fallback"] = text_fallback_report
    images = [  # 从源场景取出图片对象
        deepcopy(item) for item in source_scene.get("objects", []) if item.get("type") == "image"
    ]
    image_scene: dict[str, Any] = {"objects": images}
    if restore_image_crops:  # 步骤5：恢复图片矩形裁剪
        image_scene, image_clip_report = restore_rectangular_image_clips(
            extraction_dir / "input.pdf", image_scene
        )
        image_clip_report["source_pdf"] = "input.pdf"
    else:  # 未启用裁剪恢复：给出禁用状态的空报告
        image_clip_report = {
            "format": "pdf-image-transform-clip-restore-v2",
            "source_pdf": "input.pdf",
            "image_count": len(images),
            "transformed_image_count": 0,
            "cropped_image_count": 0,
            "records": [],
            "disabled": True,
        }

    raw_shape_scene, shape_report, arrow_manifest = _stable_shape_scene(  # 步骤6：重建矢量形状场景
        extraction_dir, source_graph
    )
    # Source paint must be reconciled BEFORE compound splitting/grouping. Mask
    # buffers and clip definitions are not independent PPT objects. Preserve
    # native vectors/text; rasterize only unsupported isolated source layers.
    raw_shape_scene, image_scene, source_paint_report = reconcile_source_paints(
        extraction_dir / "input.pdf", raw_shape_scene, image_scene, work_dir,
        image_clip_report,
    )
    shape_scene, compound_ungrouped_report = repair_nonzero_compound_overlaps(  # 步骤7：修复复合填充自重叠
        raw_shape_scene
    )
    passthrough_objects = [*image_scene.get("objects", [])]  # 图片直通对象
    top_z = max(  # 未能唯一匹配绘制顺序的文字才使用顶部兜底位置
        (
            float(item.get("z", 0))
            for item in [*shape_scene.get("objects", []), *passthrough_objects]
        ),
        default=0.0,
    ) + 1.0
    text_report["paint_order"] = _assign_text_layer_z(text_objects, text_fallback_objects, top_z)
    exact_ungrouped = deepcopy(shape_scene)  # 步骤8：组装未分组精确场景
    exact_ungrouped["format"] = "pdf2pptx-scene-v1"
    exact_ungrouped["objects"] = sorted(  # 合并形状/图片/文本/栅格文本并按 (z, id) 排序
        [
            *shape_scene.get("objects", []),
            *passthrough_objects,
            *text_objects,
            *text_fallback_objects,
        ],
        key=lambda item: (float(item.get("z", 0)), str(item["id"])),
    )
    exact_ungrouped["groups"] = []
    exact_ungrouped["relations"] = []
    exact_ungrouped.setdefault("provenance", {}).update(  # 写入未分组场景的溯源信息
        {
            "recovery": "pdf2pptx_harness.recovery.service",
            "vector_source": "extraction/elements.json",
            "text_source": "extraction/input.pdf:rawdict",
            "image_source": "extraction/input.pdf:image placements",
            "asset_base": ".",
        }
    )

    grouped_shape = deepcopy(raw_shape_scene)  # 步骤9：在原始形状场景上分组复合箭头
    if group_exact_arrows:
        grouped_shape, grouped_report = group_compound_arrows(grouped_shape)
    else:  # 未启用分组：给出禁用状态的空报告
        grouped_report = {
            "format": "grouped-compound-arrow-v1",
            "grouped_arrow_count": 0,
            "records": [],
            "disabled": True,
        }
    grouped_shape, compound_grouped_report = repair_nonzero_compound_overlaps(  # 分组后再修复自重叠
        grouped_shape
    )
    exact_scene = deepcopy(grouped_shape)  # 分组精确基线场景
    exact_scene["format"] = "pdf2pptx-scene-v1"
    exact_scene["objects"] = sorted(  # 合并形状/图片/文本/栅格文本并按 (z, id) 排序
        [
            *grouped_shape.get("objects", []),
            *passthrough_objects,
            *text_objects,
            *text_fallback_objects,
        ],
        key=lambda item: (float(item.get("z", 0)), str(item["id"])),
    )
    exact_scene.setdefault("provenance", {}).update(  # 复用未分组场景的溯源信息
        deepcopy(exact_ungrouped.get("provenance", {}))
    )
    exact_scene, cuboid_report = group_cuboids(exact_scene)
    candidates: dict[str, dict[str, Any]] = {"exact_grouped": exact_scene}  # 候选集合（含基线）
    candidate_reports: dict[str, dict[str, Any]] = {
        "exact_grouped": {"status": "ready", "strategy": "grouped_exact"}
    }
    candidate_failures: list[dict[str, Any]] = []
    # 步骤10：分别尝试生成 right_arrow / connector 两个原生箭头候选
    for name, mode in (("right_arrow", "right_arrow"), ("connector", "connector")):
        try:
            candidate_scene, report = _candidate(
                exact_ungrouped, arrow_manifest, mode=mode
            )
            arrow_count = int(report.get("native_arrow_count", 0))
            separate_count = sum(  # 统计各类独立箭头数量
                int(report.get(key, 0))
                for key in (
                    "native_separate_stealth_arrow_count",
                    "native_separate_open_arrow_count",
                    "native_separate_triangle_arrow_count",
                )
            )
            if arrow_count + separate_count:  # 有原生箭头才纳入候选
                candidates[name] = candidate_scene
                candidate_reports[name] = {"status": "ready", **report}
            else:  # 无高置信度箭头：跳过该候选
                candidate_reports[name] = {
                    "status": "skipped",
                    "reason": "no_high_confidence_arrow",
                    **report,
                }
        except Exception as error:  # candidate failures must not lose exact output
            # 候选失败不得影响精确基线输出：记录错误并继续
            record = {
                "candidate": name,
                "error_type": type(error).__name__,
                "message": str(error),
            }
            candidate_failures.append(record)
            candidate_reports[name] = {"status": "failed", **record}

    duplicate_image_report = _duplicate_image_bbox_report(exact_scene)  # 重复图片 bbox 诊断
    reports = {  # 步骤11：汇总各子步骤报告
        "input_preflight": input_preflight,
        "source_scene": source_report,
        "stable_shapes": shape_report,
        "compound_fill": {
            "ungrouped": compound_ungrouped_report,
            "grouped_exact": compound_grouped_report,
        },
        "grouped_arrows": grouped_report,
        "grouped_cuboids": cuboid_report,
        "native_text": text_report,
        "image_assets": image_asset_report,
        "image_clips": image_clip_report,
        "source_paint": source_paint_report,
        "duplicate_image_bboxes": duplicate_image_report,
        "candidate_builds": candidate_reports,
        "candidate_failures": candidate_failures,
    }
    result = {  # 组装最终返回结果
        "format": "pdf2pptx-recovery-result-v1",
        "exact_scene": exact_scene,
        "candidates": candidates,
        "reports": reports,
        # Reconstruction publishes this deterministic fidelity baseline. Native
        # alternatives remain diagnostic and are not selected by a pixel gate.
        # 重建发布这个确定性的保真基线；原生替代方案仅作诊断，不经像素闸门选择。
        "recommended_candidate": "exact_grouped",  # 推荐候选固定为分组精确基线
        "candidate_selection_gate": "disabled",  # 候选选择闸门关闭
        "source": {
            "path": "input.pdf",
            "sha256": _sha256(extraction_dir / "input.pdf"),
            "selection_revision": state.get("revision"),
            "validation_revision": validation.get("revision"),
        },
    }
    reports_dir = work_dir / "reports"
    # 写盘时用候选名称列表替换完整候选场景，避免报告文件过大
    _write_json(reports_dir / "recovery.json", {**result, "candidates": list(candidates)})
    return result


def render_recovery_candidate(
    scene: Mapping[str, Any],
    scene_path: Path,
    pptx_path: Path,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Render one candidate and inject exact PDF custom dash arrays.

    ``base_dir`` is the run directory against which run-relative asset paths
    such as ``assets/image.png`` are resolved. It defaults to the Scene file's
    directory for standalone use.

    中文说明：渲染管线的对外入口，负责把选定的某个候选场景渲染为 PPTX，
    并在渲染后注入精确的 PDF 自定义虚线数组（DrawingML 无法直接从场景表达）。
    流程：先写出场景 JSON -> render_scene_alpha.render 生成中间 raw pptx ->
    inject_custom_dashes 写入带精确虚线的最终 pptx -> 清理临时文件。
    参数 base_dir：解析运行目录相对资源路径（如 assets/image.png）的基准目录，
    独立使用时默认取场景文件所在目录。返回渲染结果与虚线注入统计。
    """

    scene_path = Path(scene_path).resolve()
    pptx_path = Path(pptx_path).resolve()
    asset_base = Path(base_dir).resolve() if base_dir is not None else scene_path.parent  # 资源基准
    _write_json(scene_path, scene)  # 写出场景 JSON
    raw_pptx = pptx_path.with_name(f".{pptx_path.name}.raw.pptx")  # 中间原始 pptx（未注入虚线）
    raw_manifest = raw_pptx.with_suffix(".manifest.json")
    try:
        manifest = render_scene_alpha.render(  # 渲染中间 pptx
            scene_path, raw_pptx, base_dir=asset_base
        )
        manifest["output"] = pptx_path.name
        dash_records = inject_custom_dashes(raw_pptx, pptx_path, scene)  # 注入精确自定义虚线
        _write_json(pptx_path.with_suffix(".manifest.json"), manifest)
    finally:
        raw_pptx.unlink(missing_ok=True)  # 清理临时文件
        raw_manifest.unlink(missing_ok=True)
    return {  # 返回渲染结果与虚线注入的告警/失败统计
        "format": "pdf2pptx-render-result-v1",
        "scene": scene_path.name,
        "pptx": pptx_path.name,
        "render_manifest": manifest,
        "dash_records": dash_records,
        "dash_warning_count": sum(bool(item.get("warnings")) for item in dash_records),
        "dash_failure_count": sum(item.get("status") != "written" for item in dash_records),
    }


# 模块公开接口：两个入口函数与三个供测试/复用的内部辅助函数
__all__ = [
    "recover_scene",
    "render_recovery_candidate",
    "_match_source_drawing",
    "_style_from_element",
    "_svg_commands",
]
