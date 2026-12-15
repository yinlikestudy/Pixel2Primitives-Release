"""Recover native axial PDF shading patterns as editable Scene gradients.

中文模块概述：
本模块负责把 PDF 中的“轴向渐变着色”（axial shading，PDF ShadingType 2）
还原为可在场景（Scene）/PPT 中编辑的原生线性渐变。

图形学背景：
- PDF 的轴向渐变由一条“渐变轴”（Coords 给出的起点 (x0,y0) 与终点 (x1,y1)）
  以及一个“颜色函数”（Function）共同定义。颜色函数把轴上参数 t∈[0,1]
  映射为 DeviceGray / DeviceRGB / DeviceCMYK 颜色分量，再转换为 sRGB 色标。
- PPT 线性渐变用“角度 + 一组色标(stop)”表达，每个 stop 有位置(position∈[0,1])、
  颜色与透明度(alpha)。本模块的核心工作就是：把 PDF 的渐变轴投影到被填充图形的
  包围盒(bbox)上，采样颜色函数得到一系列 stop，并算出线性渐变角度。

主要流程：
1. 定位图形所用的 Pattern（PatternType 2 = 着色图案）及其 Shading 字典。
2. 解析颜色函数（FunctionType 0 采样 / Type 2 指数插值 / Type 3 拼接）。
3. 用图案矩阵和初始实例矩阵把渐变轴映射到页面坐标（不重复使用路径 CTM）。
4. 把图形包围盒的四角投影到渐变轴，得到覆盖区间 [low_t, high_t]。
5. 在该区间内采样得到 stop 列表，输出线性渐变记录。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from functools import lru_cache
import math
import re
from typing import Any, Mapping

import fitz

from ..extraction import pdf_core


# 匹配 PDF 中的数字字面量（整数/小数/科学计数法），用于解析 Coords、Domain 等数组。
NUMBER_TEXT = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
# 匹配 PDF 间接对象引用 "<num> <gen> R"，提取其中的对象号(xref)。
XREF_TEXT = re.compile(r"(\d+)\s+\d+\s+R")


def _numbers(value: str) -> list[float]:
    # 从字符串中抽取全部数字并转为 float 列表。
    return [float(item) for item in NUMBER_TEXT.findall(value)]


def _array(
    document: fitz.Document, xref: int, key: str, default: list[float]
) -> list[float]:
    # 读取指定对象(xref)下 key 对应的数组值；若不是数组则返回默认值的副本。
    kind, value = document.xref_get_key(xref, key)
    return _numbers(value) if kind == "array" else list(default)


def _number(document: fitz.Document, xref: int, key: str, default: float) -> float:
    # 读取一个数值型字典项（整数或实数）；类型不符时回退到默认值。
    kind, value = document.xref_get_key(xref, key)
    return float(value) if kind in {"int", "real"} else float(default)


def _xref(document: fitz.Document, xref: int, key: str) -> int | None:
    # 读取一个指向间接对象的引用，返回其目标对象号；非引用时返回 None。
    kind, value = document.xref_get_key(xref, key)
    return int(value.split()[0]) if kind == "xref" else None


def _function_spec(
    document: fitz.Document, xref: int, *, depth: int = 0
) -> dict[str, Any]:
    """递归解析 PDF 渐变颜色函数，返回可供 _evaluate 使用的规格字典。

    支持三类函数：
    - FunctionType 0：一维线性采样表，按 Encode/Decode/Range 恢复分量。
    - FunctionType 2（指数插值函数）：在 C0→C1 之间按 t**N 插值，保留全部颜色分量。
    - FunctionType 3（拼接/Stitching 函数）：由多个子函数按 Bounds 分段拼接，
      每段用 Encode 把该段内的输入重新映射到子函数定义域。

    depth 用于限制递归层数，防止恶意/异常 PDF 造成无限嵌套。
    """
    if depth > 8:
        raise ValueError("PDF gradient function nesting exceeds 8 levels")
    function_type = int(_number(document, xref, "FunctionType", -1))
    domain = _array(document, xref, "Domain", [0.0, 1.0])  # 函数定义域 [t_min, t_max]
    if len(domain) != 2 or domain[1] <= domain[0]:
        raise ValueError("PDF gradient function has an invalid domain")
    if function_type == 0:
        sizes = _array(document, xref, "Size", [])
        limits = _array(document, xref, "Range", [])
        bits = int(_number(document, xref, "BitsPerSample", 0))
        order = int(_number(document, xref, "Order", 1))
        if (len(sizes) != 1 or sizes[0] < 1 or int(sizes[0]) != sizes[0]
                or len(limits) not in {2, 6, 8} or order != 1
                or bits not in {1, 2, 4, 8, 12, 16, 24, 32}):
            raise ValueError("unsupported sampled gradient dimensions/order/precision")
        count, channels = int(sizes[0]), len(limits)//2
        if count * channels > 262144:
            raise ValueError("sampled gradient table exceeds safety limit")
        raw = document.xref_stream(xref)
        if raw is None or len(raw)*8 < count*channels*bits:
            raise ValueError("truncated sampled gradient table")
        # PDF samples are MSB-first, including non-byte-aligned 1/2/4/12-bit data.
        packed, total_bits = int.from_bytes(raw, "big"), len(raw)*8
        mask = (1 << bits)-1
        values = [(packed >> (total_bits-(i+1)*bits)) & mask for i in range(count*channels)]
        encode = _array(document, xref, "Encode", [0, count-1])
        decode = _array(document, xref, "Decode", limits)
        if len(encode) != 2 or len(decode) != len(limits):
            raise ValueError("sampled gradient Encode/Decode mismatch")
        return {"type": 0, "domain": domain, "encode": encode, "decode": decode,
                "range": limits, "size": count, "max_sample": mask,
                "samples": [values[i:i+channels] for i in range(0, len(values), channels)]}
    if function_type == 2:
        c0 = _array(document, xref, "C0", [0.0])  # t=domain 起点处的颜色
        c1 = _array(document, xref, "C1", [1.0])  # t=domain 终点处的颜色
        if len(c0) != len(c1) or len(c0) not in {1, 3, 4}:
            raise ValueError("PDF exponential gradient has invalid color components")
        return {
            "type": 2,
            "domain": domain[:2],
            "c0": c0,
            "c1": c1,
            "exponent": _number(document, xref, "N", 1.0),  # 插值指数 N，N=1 即线性插值
        }
    if function_type != 3:
        raise ValueError(f"unsupported PDF gradient FunctionType {function_type}")
    kind, raw_functions = document.xref_get_key(xref, "Functions")
    # 拼接函数的子函数列表，逐一提取其间接引用对象号。
    function_xrefs = (
        [int(item) for item in XREF_TEXT.findall(raw_functions)]
        if kind == "array"
        else []
    )
    bounds = _array(document, xref, "Bounds", [])  # 相邻子函数之间的分段边界
    encode = _array(document, xref, "Encode", [])  # 每个子函数的输入重映射区间（成对出现）
    # 一致性校验：n 个子函数需要 n-1 个边界、2n 个 Encode 值。
    if len(function_xrefs) != len(bounds) + 1:
        raise ValueError("PDF stitching gradient has inconsistent functions/bounds")
    if len(encode) != 2 * len(function_xrefs):
        raise ValueError("PDF stitching gradient has inconsistent Encode values")
    return {
        "type": 3,
        "domain": domain[:2],
        "bounds": bounds,
        "encode": encode,
        "functions": [
            _function_spec(document, child, depth=depth + 1)  # 递归解析每个子函数
            for child in function_xrefs
        ],
    }


def _evaluate(spec: Mapping[str, Any], value: float) -> list[float]:
    """Evaluate in the ORIGINAL color space, before any color conversion."""
    domain = [float(item) for item in spec["domain"]]
    value = max(domain[0], min(domain[1], float(value)))  # 将输入夹紧到定义域内
    if int(spec["type"]) == 0:
        low, high = spec["encode"]
        position = low + (value-domain[0])/(domain[1]-domain[0])*(high-low)
        position = max(0., min(spec["size"]-1., position))
        a, b = math.floor(position), min(math.floor(position)+1, spec["size"]-1)
        fraction = position-a
        result = []
        for i, (x, y) in enumerate(zip(spec["samples"][a], spec["samples"][b])):
            sample = (x*(1-fraction)+y*fraction)/spec["max_sample"]
            d0, d1 = spec["decode"][2*i:2*i+2]
            r0, r1 = spec["range"][2*i:2*i+2]
            result.append(max(r0, min(r1, d0+sample*(d1-d0))))
        return result
    if int(spec["type"]) == 2:
        # 指数插值：ratio = value**N，然后在 C0、C1 间线性混合。
        exponent = float(spec["exponent"])
        ratio = value**exponent
        return [
            float(start) + ratio * (float(end) - float(start))
            for start, end in zip(spec["c0"], spec["c1"])
        ]
    # 拼接函数：先确定 value 落在哪个分段 index。
    bounds = [domain[0], *[float(item) for item in spec["bounds"]], domain[1]]
    index = len(bounds) - 2
    for candidate in range(len(bounds) - 1):
        if value <= bounds[candidate + 1] or candidate == len(bounds) - 2:
            index = candidate
            break
    low, high = bounds[index], bounds[index + 1]
    # 计算 value 在本段内的相对位置比例。
    ratio = 0.0 if high <= low else (value - low) / (high - low)
    # 按 Encode 把段内比例映射到子函数的输入区间。
    encoded_low = float(spec["encode"][2 * index])
    encoded_high = float(spec["encode"][2 * index + 1])
    encoded = encoded_low + ratio * (encoded_high - encoded_low)
    return _evaluate(spec["functions"][index], encoded)  # 递归求值对应子函数


def _knots(spec: Mapping[str, Any]) -> list[float]:
    """返回需要在渐变轴上采样的“节点(knot)”参数列表（位于函数定义域内）。

    线性段（指数 N≈1）只需两端即可精确表示；非线性段则细分为多段
    以逼近曲线颜色变化，避免线性 stop 丢失渐变细节。
    """
    domain = [float(item) for item in spec["domain"]]
    if int(spec["type"]) == 0:
        low, high = spec["encode"]
        if high == low:
            return domain
        return sorted(set(domain + [domain[0]+(i-low)/(high-low)*(domain[1]-domain[0])
                                    for i in range(spec["size"])
                                    if 0 < (i-low)/(high-low) < 1]))
    if int(spec["type"]) == 2:
        if abs(float(spec["exponent"]) - 1.0) <= 1e-9:
            return domain  # 线性插值：仅两端点即可
        # 非线性指数：在定义域内均匀细分为 16 段（17 个采样点）。
        return [
            domain[0] + (domain[1] - domain[0]) * index / 16.0
            for index in range(17)
        ]
    # 拼接函数：先加入所有分段边界。
    bounds = [domain[0], *[float(item) for item in spec["bounds"]], domain[1]]
    values = list(bounds)
    for index, child in enumerate(spec["functions"]):
        low, high = bounds[index], bounds[index+1]
        e0, e1 = spec["encode"][2*index:2*index+2]
        if e0 != e1:
            values.extend(low + (high-low)*(k-e0)/(e1-e0) for k in _knots(child)
                          if 0 < (k-e0)/(e1-e0) < 1)
    return sorted(set(values))


def _pattern_key(
    document: fitz.Document, pattern_xref: int, key: str
) -> tuple[str, str]:
    """读取 Pattern 中 Shading 的某个键值。

    Shading 既可能内联在 Pattern 字典下（Shading/<key>），也可能是间接对象。
    先尝试内联路径，取不到时再顺着 Shading 引用去目标对象里取。
    """
    kind, value = document.xref_get_key(pattern_xref, f"Shading/{key}")
    if kind not in {"null", "none"}:
        return kind, value
    shading_xref = _xref(document, pattern_xref, "Shading")
    return (
        document.xref_get_key(shading_xref, key)
        if shading_xref is not None
        else ("null", "null")
    )


def _pattern_xref(
    document: fitz.Document,
    inventory: pdf_core.Inventory,
    path: pdf_core.ParsedPath,
) -> tuple[int | None, list[int]]:
    """定位某条路径填充所引用的 Pattern 对象号，并返回候选资源持有者列表。

    返回 (pattern_xref, owners)；若候选唯一则给出对象号，否则返回 None
    表示缺失或歧义。owners 供后续查 ExtGState 透明度等资源时复用。
    """
    candidates: set[int] = set()
    # A Form XObject can own the Pattern dictionary directly; page/resource
    # owners are only the fallback for inherited resources.
    # 说明：Form XObject 可能自带 Pattern 字典；页面/资源持有者仅作为
    # 继承资源时的回退来源。
    owners = sorted(
        {path.stream_xref, *inventory.resource_owners.get(path.stream_xref, set())}
    )
    for owner in owners:
        # 按图形状态里记录的填充图案名，去各持有者的 Pattern 资源表中查引用。
        value = pdf_core.resource_references(document, owner, "Pattern").get(
            str(path.graphics_state.fill_pattern)
        )
        if value is not None:
            candidates.add(int(value))
    return (next(iter(candidates)) if len(candidates) == 1 else None, owners)


def _fill_alpha(
    document: fitz.Document,
    owners: list[int],
    ext_gstate_name: str | None,
) -> float:
    """从 ExtGState 中读取填充透明度 ca（0~1）；缺失或歧义时返回 1.0（不透明）。"""
    if not ext_gstate_name:
        return 1.0
    values: set[float] = set()
    for owner in owners:
        xref = pdf_core.resource_references(document, owner, "ExtGState").get(
            ext_gstate_name
        )
        if xref is not None:
            # ca 为填充 alpha，夹紧到 [0,1]。
            values.add(max(0.0, min(1.0, _number(document, xref, "ca", 1.0))))
    return next(iter(values)) if len(values) == 1 else 1.0


def _rgb(value: list[float]) -> str:
    # 把 0~1 的 RGB 分量转成 "#RRGGBB" 十六进制颜色字符串（四舍五入并夹紧到 0~255）。
    return "#" + "".join(
        f"{max(0, min(255, round(float(component) * 255.0))):02X}"
        for component in value[:3]
    )


@lru_cache(maxsize=4096)
def _device_rgb(color_space: str, components: tuple[float, ...]) -> str:
    """Use MuPDF's DeviceCMYK conversion, not an ad-hoc CMYK formula.

    Interpolation happens before conversion. CMYK->sRGB is nonlinear; callers
    must also sample between the PDF function's knots. RGB values stay exact.
    """
    expected = {"/DeviceGray": 1, "/DeviceRGB": 3, "/DeviceCMYK": 4}[color_space]
    if len(components) != expected or not all(math.isfinite(x) for x in components):
        raise ValueError("gradient function/color-space component mismatch")
    values = [max(0.0, min(1.0, x)) for x in components]
    if color_space == "/DeviceRGB":
        return _rgb(values)
    if color_space == "/DeviceGray":
        return _rgb(values * 3)
    sample = bytes(round(x * 255) for x in values)
    cmyk = fitz.Pixmap(fitz.csCMYK, 1, 1, sample, False)
    rgb = fitz.Pixmap(fitz.csRGB, cmyk)
    return "#" + rgb.samples.hex().upper()


def _gradient_for_instance(
    document: fitz.Document,
    inventory: pdf_core.Inventory,
    path: pdf_core.ParsedPath,
    instance: pdf_core.Instance,
    *,
    shading_xref: int | None = None,
    shading_matrix: pdf_core.Matrix | None = None,
) -> dict[str, Any]:
    """把某个路径实例的 PDF 轴向渐变还原为线性渐变记录。

    支持 PatternType 2、ShadingType 2、DeviceGray/RGB/CMYK 色彩空间。
    返回包含角度 angle_deg、透明度 alpha、色标 stops、以及来源审计信息的字典。
    """
    pattern_xref, owners = _pattern_xref(document, inventory, path)
    if pattern_xref is None and shading_xref is None:
        raise ValueError("gradient Pattern resource is missing or ambiguous")
    if shading_xref is None:
        pattern_type = int(_number(document, pattern_xref, "PatternType", -1))
        if pattern_type != 2:
            raise ValueError(f"unsupported PDF PatternType {pattern_type}")

    def shading_key(key):
        return (document.xref_get_key(shading_xref, key) if shading_xref is not None
                else _pattern_key(document, pattern_xref, key))

    shading_kind, shading_type_value = shading_key("ShadingType")
    if shading_kind not in {"int", "real"} or int(float(shading_type_value)) != 2:
        raise ValueError("only axial PDF ShadingType 2 is supported")  # 仅轴向渐变
    color_kind, color_value = shading_key("ColorSpace")
    if color_kind != "name" or color_value not in {"/DeviceGray", "/DeviceRGB", "/DeviceCMYK"}:
        raise ValueError(f"unsupported PDF gradient color space {color_value}")
    coords_kind, coords_value = shading_key("Coords")
    coords = _numbers(coords_value) if coords_kind == "array" else []
    if len(coords) != 4:  # 轴向渐变需要 4 个坐标：起点(x0,y0) 与终点(x1,y1)
        raise ValueError("axial PDF gradient is missing four Coords values")
    function_kind, function_value = shading_key("Function")
    if function_kind != "xref":
        raise ValueError("PDF gradient Function must be an indirect object")
    function_xref = int(function_value.split()[0])
    function = _function_spec(document, function_xref)  # 解析颜色函数

    # 读取图案自身的变换矩阵 Matrix（图案空间 -> 页面/用户空间）。
    pattern_matrix_values = _array(
        document, pattern_xref, "Matrix", [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    ) if pattern_xref is not None and shading_xref is None else []
    pattern_matrix = (
        pdf_core.Matrix(*pattern_matrix_values[:6])
        if len(pattern_matrix_values) >= 6
        else pdf_core.Matrix()
    )
    # A Pattern matrix maps to default user space, not the current path's
    # translated/scaled CTM. The instance matrix already carries outer Forms.
    total = shading_matrix if shading_matrix is not None else pdf_core.compose(pattern_matrix, instance.matrix)
    start = total.transform(coords[0], coords[1])  # 渐变轴起点映射到页面坐标
    end = total.transform(coords[2], coords[3])    # 渐变轴终点映射到页面坐标
    dx, dy = coords[2] - coords[0], coords[3] - coords[1]
    length_squared = dx * dx + dy * dy
    determinant = total.a * total.d - total.b * total.c
    if length_squared <= 1e-12 or abs(determinant) <= 1e-12:
        raise ValueError("PDF gradient axis is degenerate after transformation")
    # Transform the gradient covector (inverse transpose). Transforming just
    # the axis direction gives incorrect colors under shear/nonuniform scale.
    gx = (total.d * dx - total.b * dy) / determinant / length_squared
    gy = (-total.c * dx + total.a * dy) / determinant / length_squared

    # 把被填充图形包围盒的四个角投影到渐变轴上，得到各角对应的参数 t。
    x0, y0, x1, y1 = [float(item) for item in instance.bbox]
    corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    projected = [
        # 点到起点的向量与轴方向做点积，再除以轴长平方 -> 该点在轴上的归一化参数 t。
        (x - start[0]) * gx + (y - start[1]) * gy
        for x, y in corners
    ]
    low_t, high_t = min(projected), max(projected)  # 图形覆盖的轴参数区间
    if high_t - low_t <= 1e-12:
        raise ValueError("PDF gradient has no extent over the painted path")
    # Extend 决定轴两端之外是否用端点颜色延展填充（[起点端, 终点端]）。
    extend_kind, extend_value = shading_key("Extend")
    extend = (
        [item == "true" for item in re.findall(r"true|false", extend_value)]
        if extend_kind == "array"
        else [False, False]
    )
    if len(extend) < 2:
        extend = [False, False]
    # 若某端未启用延展、而图形却越出了 [0,1] 轴范围，则无法忠实还原，报错。
    if (low_t < -1e-7 and not extend[0]) or (high_t > 1.0 + 1e-7 and not extend[1]):
        raise ValueError("non-extended PDF gradient does not cover the full path")

    domain = [float(item) for item in function["domain"]]
    # 用集合收集本地色标位置（相对于图形覆盖区间 [low_t, high_t] 的 0~1 局部坐标）。
    local_positions = {0.0, 1.0}
    for knot in _knots(function):
        # 把函数节点从其定义域归一化到全局 t，再换算到图形覆盖区间内的局部位置。
        global_t = (knot - domain[0]) / (domain[1] - domain[0])
        local = (global_t - low_t) / (high_t - low_t)
        if 0.0 < local < 1.0:  # 仅保留落在图形覆盖范围内部的节点
            local_positions.add(local)
    if color_value == "/DeviceCMYK":
        # Even a linear CMYK function is nonlinear in sRGB. Keep its knots,
        # sampling each local interval rather than only converting endpoints.
        positions = sorted(local_positions)
        for low, high in zip(positions, positions[1:]):
            divisions = max(1, math.ceil((high-low)*64))
            local_positions.update(low + (high-low)*i/divisions for i in range(1, divisions))
    alpha = _fill_alpha(document, owners, path.graphics_state.ext_gstate)
    stops: list[dict[str, Any]] = []
    for local in sorted(local_positions):
        # 局部位置 -> 全局 t -> 函数输入，再求值并转 RGB，生成一个色标 stop。
        global_t = low_t + local * (high_t - low_t)
        global_t = max(0.0, min(1.0, global_t))
        function_input = domain[0] + global_t * (domain[1] - domain[0])
        stops.append(
            {
                "position": round(local, 8),
                "color": _device_rgb(color_value, tuple(_evaluate(function, function_input))),
                "alpha": round(alpha, 8),
            }
        )
    return {
        "type": "linear_gradient",
        # 线性渐变角度：由轴方向向量 (dx,dy) 取反正切得到，规约到 [0,360)。
        "angle_deg": round(math.degrees(math.atan2(gy, gx)) % 360.0, 8),
        # Affine stop-position field in page coordinates. The renderer must
        # rebase this onto the actual shape frame, including preset rotation
        # and freeform control-point bounds, not rotate the PDF gradient twice.
        "position_plane_page": [
            gx / (high_t - low_t), gy / (high_t - low_t),
            (-start[0] * gx - start[1] * gy - low_t) / (high_t - low_t),
        ],
        "alpha": round(alpha, 8),
        "stops": stops,
        "start_page": [round(float(value), 8) for value in start],
        "end_page": [round(float(value), 8) for value in end],
        "source": {  # 审计信息：记录还原所依据的 PDF 原始对象与参数
            "pattern_name": path.graphics_state.fill_pattern,
            "pattern_xref": pattern_xref,
            "shading_xref": shading_xref,
            "function_xref": function_xref,
            "shading_type": 2,
            "color_space": color_value.lstrip("/"),
            "color_conversion": "MuPDF DeviceCMYK to sRGB" if color_value == "/DeviceCMYK" else "device to sRGB",
            "projected_t_range": [round(low_t, 8), round(high_t, 8)],
        },
    }


def extract_clipped_shadings(document, inventory):
    """Recover explicit sh paints without turning nonpainting clips into targets.

    Keep the innermost clip's exact compound geometry and winding. Additional
    clips must provably contain it; partial/curved intersections are reported,
    never approximated by a bounding box. Each paint occurrence has its own ID.
    """
    from shapely.geometry import Polygon, box as polygon_box

    records = []
    for index, item in enumerate(inventory.clipped_shadings):
        paint, page = item['paint'], int(item['page'])
        record = {
            'id': f"SH_x{item['stream_xref']}_s{paint.start}_I{index+1:03d}",
            'paint_operator': 'sh', 'stream_xref': item['stream_xref'],
            'stream_start': paint.start, 'stream_end': paint.end, 'page': page,
            'shading_name': paint.resource_name,
            'clip_path_ids': [p.path_id for p, _ in item['clips']],
        }
        try:
            if not item['clips']:
                raise ValueError('explicit shading has no recoverable path clip')
            path, clip_matrix = item['clips'][-1]
            bbox = pdf_core.bbox_from_points(path.points, clip_matrix)
            region = polygon_box(*bbox)
            if not polygon_box(*document[page].rect).buffer(1e-4).covers(region):
                raise ValueError('shading needs partial page clipping')
            for ancestor, matrix in item['clips'][:-1]:
                if ancestor.contours != 1 or ancestor.curves:
                    raise ValueError('shading needs compound/curved ancestor clip intersection')
                polygon = Polygon([matrix.transform(*p) for p in ancestor.points])
                if not polygon.is_valid or not polygon.buffer(1e-4).covers(region):
                    raise ValueError('shading needs partial ancestor clip intersection')
            for bounds, matrix in item['form_bounds']:
                x0, y0, x1, y1 = bounds
                polygon = Polygon([matrix.transform(x, y) for x, y in
                                   [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]])
                if not polygon.buffer(1e-4).covers(region):
                    raise ValueError('shading needs partial Form BBox clipping')
            # Resolve resources at the paint site, not where an inherited clip
            # was created. Ambiguous resource environments remain unsupported.
            candidates = {pdf_core.resource_references(document, owner, 'Shading').get(paint.resource_name)
                          for owner in {item['stream_xref'], item['owner_xref']}}
            candidates.discard(None)
            if len(candidates) != 1:
                raise ValueError('Shading resource is missing or ambiguous')
            shading_xref = next(iter(candidates))
            shading_matrix = pdf_core.compose(paint.graphics_state.ctm, item['outer'])
            shading_bounds = _array(document, shading_xref, 'BBox', [])
            if shading_bounds:
                if len(shading_bounds) != 4:
                    raise ValueError('invalid shading BBox')
                sx0, sy0, sx1, sy1 = shading_bounds
                polygon = Polygon([shading_matrix.transform(x, y) for x, y in
                                   [(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1)]])
                if not polygon.buffer(1e-4).covers(region):
                    raise ValueError('shading needs partial Shading BBox clipping')
            seqnos = [i for i, entry in enumerate(document[page].get_bboxlog()) if entry[0] == 'fill-shade']
            events = [e for e in inventory.shading_events if e[0] == page]
            if len(seqnos) != len(events):
                raise ValueError('shading execution order cannot be aligned to bboxlog')
            shading_path = replace(path, stream_xref=item['stream_xref'],
                                   graphics_state=paint.graphics_state)
            gradient = _gradient_for_instance(
                document, inventory, shading_path, pdf_core.Instance(page, bbox, clip_matrix),
                shading_xref=shading_xref, shading_matrix=shading_matrix,
            )
            record.update(status='applied', bbox=list(bbox), gradient=gradient,
                          svg_path=pdf_core.svg_path(path.commands, clip_matrix),
                          even_odd=path.clip_rule == 'W*',
                          paint_seqno=seqnos[item['shading_event_index']])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            record.update(status='unsupported', reason=str(error))
        records.append(record)
    return records


def extract_path_gradients(
    document: fitz.Document, inventory: pdf_core.Inventory
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Return gradient records keyed by stable path id plus a complete audit.

    遍历清单(inventory)中所有带填充图案的路径及其每个实例，尝试还原渐变。
    返回二元组：
    - by_path：以稳定的 path_id 为键、渐变记录列表为值的字典；
    - records：完整的扁平审计列表（含成功与不支持的条目）。
    每条记录的 status 为 "applied"（成功，含 gradient）或 "unsupported"
    （不支持，含 reason/error_type）。
    """

    by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    records: list[dict[str, Any]] = []
    # get_drawings omits pattern fills; bboxlog retains their fill-shade order,
    # often with infinite bboxes. Match execution order, not inventory IDs.
    # Count mismatch (clipping/tiling) disables mapping for the whole page.
    shading_seqnos = {}
    for page_index, page in enumerate(document):
        events = [event for event in inventory.shading_events if event[0] == page_index]
        seqnos = [i for i, entry in enumerate(page.get_bboxlog()) if entry[0] == "fill-shade"]
        if len(events) == len(seqnos):
            for (_, path_id, instance_index), seqno in zip(events, seqnos):
                if path_id is not None:
                    shading_seqnos[(path_id, instance_index)] = seqno
    for path_id, path_record in inventory.records.items():
        path = path_record.path
        if not path.graphics_state.fill_pattern or path.drawing_type not in {"f", "fs"}:
            # Inherited fill state does not paint a stroke-only/clip path.
            continue
        for instance_index, instance in enumerate(path_record.instances):
            base = {
                "path_id": path_id,
                "page": int(instance.page),
                "bbox": [round(float(value), 8) for value in instance.bbox],
                "pattern_name": path.graphics_state.fill_pattern,
                "paint_seqno": shading_seqnos.get((path_id, instance_index)),
                "paint_order_source": (
                    "execution_order_aligned_bboxlog_shading"
                    if (path_id, instance_index) in shading_seqnos else "unresolved_shading_count_mismatch"
                ),
            }
            try:
                gradient = _gradient_for_instance(document, inventory, path, instance)
                record = {**base, "status": "applied", "gradient": gradient}
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                # 捕获各类解析/几何异常，标记为不支持而非中断整体处理。
                record = {
                    **base,
                    "status": "unsupported",
                    "reason": str(error),
                    "error_type": type(error).__name__,
                }
            by_path[path_id].append(record)
            records.append(record)
    return dict(by_path), records
