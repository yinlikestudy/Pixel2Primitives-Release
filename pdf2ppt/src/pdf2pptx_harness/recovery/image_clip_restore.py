"""Recover safe PDF image transforms and editable PowerPoint crops.

MuPDF's SVG export is used only as structural evidence connecting an image
placement to its active clip stack.  The image bytes still come from the
existing xref extraction pipeline. Orthogonal rotation, non-uniform scale, and
reflection are restored natively only when the Scene transform and SVG
placement agree corner-for-corner. Axis-aligned reflections also support
rectangular crops in source-image coordinates. Shear, ambiguous matches, and
rotated images with meaningful clips are left unchanged.

中文模块概述：
本模块负责从 PDF 中"安全地"恢复图片的原生变换（旋转/翻转/非均匀缩放）以及
可编辑的 PowerPoint 裁剪（crop）。

核心思路：
- 使用 MuPDF 导出的 SVG 仅作为"结构证据"，用于把某张图片的摆放位置（placement）
  与其生效的裁剪堆栈（clip stack）关联起来；真正的图片字节仍由已有的 xref 抽取
  管线提供。
- 只有当 Scene（场景）中记录的变换矩阵与 SVG 中的摆放"四角逐一吻合"
  （corner-for-corner）时，才原生恢复正交旋转、非均匀缩放与镜像翻转（reflection）。
- 对错切（shear）、歧义匹配（一张图对应多个 placement，或反之）、以及带有实质
  裁剪的已变换图片，一律保持不变（仅作诊断记录），以避免产生错误结果。

涉及的图形学概念：
- 仿射变换矩阵，使用 6 元组 (a, b, c, d, e, f) 表示，映射关系为
  x' = a*x + c*y + e，y' = b*x + d*y + f。
- 变换分解：把 (a,b,c,d) 线性部分分解为旋转角、翻转、缩放（宽/高），
  并通过正交性校验排除错切。
- 四角映射与匹配：把单位方框的四个角点经变换后比较误差。
- 裁剪矩形（clip rectangle）与裁剪分数（crop 的 left/top/right/bottom 比例）。
"""

from __future__ import annotations

from copy import deepcopy
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

import fitz
from lxml import etree


# 匹配一个浮点/整数（含科学计数法）的正则片段
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
# SVG path 的记号：命令字母（MLHVZ 及其小写）或一个数字
PATH_TOKEN = re.compile(rf"[MmLlHhVvZz]|{NUMBER}")
# 匹配 SVG transform 中的 matrix(a,b,c,d,e,f) 形式，捕获 6 个仿射系数
MATRIX = re.compile(
    rf"matrix\(\s*({NUMBER})[ ,]+({NUMBER})[ ,]+({NUMBER})[ ,]+"
    rf"({NUMBER})[ ,]+({NUMBER})[ ,]+({NUMBER})\s*\)"
)
# 匹配 clip-path="url(#id)" 中引用的 clipPath 元素 id
URL_ID = re.compile(r"url\(#([^\)]+)\)")
# 匹配 XML 数字字符引用 &#xHH; 或 &#DD;（用于清洗非法字符）
XML_CHAR_REF = re.compile(r"&#(?:x([0-9A-Fa-f]+)|([0-9]+));")
# 单位矩阵（恒等仿射变换）
IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _matrix(value: str | None) -> tuple[float, float, float, float, float, float] | None:
    """把 SVG transform 属性字符串解析为仿射 6 元组 (a,b,c,d,e,f)。

    空值视为单位矩阵；无法解析（非 matrix() 形式，如 rotate/translate）返回 None。
    """
    if not value:
        return IDENTITY  # 无 transform 属性 -> 恒等变换
    match = MATRIX.fullmatch(value.strip())
    return tuple(float(item) for item in match.groups()) if match else None


def _multiply(
    outer: Sequence[float], inner: Sequence[float]
) -> tuple[float, float, float, float, float, float]:
    """两个仿射矩阵相乘：返回 outer ∘ inner（先施加 inner，再施加 outer）。

    仿射 6 元组 (a,b,c,d,e,f) 对应 3x3 齐次矩阵
    [[a, c, e], [b, d, f], [0, 0, 1]]，本函数按该约定做矩阵乘法。
    """
    a, b, c, d, e, f = outer
    g, h, i, j, k, l = inner
    return (
        a * g + c * h,  # 结果的 a：线性部分左上
        b * g + d * h,  # 结果的 b：线性部分左下
        a * i + c * j,  # 结果的 c：线性部分右上
        b * i + d * j,  # 结果的 d：线性部分右下
        a * k + c * l + e,  # 结果的 e：平移分量 x
        b * k + d * l + f,  # 结果的 f：平移分量 y
    )


def _point(matrix: Sequence[float], point: Sequence[float]) -> tuple[float, float]:
    """用仿射矩阵变换单个点：x' = a*x + c*y + e，y' = b*x + d*y + f。"""
    a, b, c, d, e, f = matrix
    x, y = point
    return a * x + c * y + e, b * x + d * y + f


def _bbox(points: Iterable[Sequence[float]]) -> list[float]:
    """计算一组点的轴对齐包围盒（AABB），返回 [xmin, ymin, xmax, ymax]。"""
    values = list(points)
    return [
        min(point[0] for point in values),  # 最小 x
        min(point[1] for point in values),  # 最小 y
        max(point[0] for point in values),  # 最大 x
        max(point[1] for point in values),  # 最大 y
    ]


def _path_points(path_data: str) -> list[tuple[float, float]] | None:
    """Parse a single linear SVG subpath; curves deliberately fail closed.

    解析单条"仅由直线段构成"的 SVG 子路径，返回顶点列表。
    只支持 M/L/H/V/Z 命令（含相对坐标的小写形式）；一旦遇到曲线命令
    （C/Q/S/T/A）或存在多个 M（多子路径），刻意返回 None（fail closed，
    即宁可放弃也不误判），因为后续只处理矩形裁剪。
    要求路径闭合（有 Z）且至少 4 个顶点，否则返回 None。
    """

    tokens = PATH_TOKEN.findall(path_data or "")  # 按记号切分 path 的 d 属性
    points: list[tuple[float, float]] = []
    index = 0
    current = (0.0, 0.0)  # 当前画笔位置
    start: tuple[float, float] | None = None  # 子路径起点（只允许一个 M）
    command: str | None = None
    closed = False
    while index < len(tokens):
        if tokens[index].isalpha():
            command = tokens[index]  # 遇到字母则更新当前命令
            index += 1
        if command is None or command in "CcQqSsTtAa":
            return None  # 曲线命令不支持，直接放弃
        relative = command.islower()  # 小写命令使用相对坐标
        op = command.upper()
        if op in {"M", "L"}:
            if index + 1 >= len(tokens) or tokens[index].isalpha() or tokens[index + 1].isalpha():
                return None
            x, y = float(tokens[index]), float(tokens[index + 1])
            index += 2
            if relative:
                x, y = current[0] + x, current[1] + y  # 相对坐标累加到当前点
            current = (x, y)
            if op == "M":
                if start is not None:
                    return None  # 出现第二个 M（多子路径），放弃
                start = current
                command = "l" if relative else "L"  # M 之后的隐式命令视为 L
            points.append(current)
        elif op == "H":
            if index >= len(tokens) or tokens[index].isalpha():
                return None
            x = float(tokens[index])
            index += 1
            current = ((current[0] + x) if relative else x, current[1])  # 水平移动，y 不变
            points.append(current)
        elif op == "V":
            if index >= len(tokens) or tokens[index].isalpha():
                return None
            y = float(tokens[index])
            index += 1
            current = (current[0], (current[1] + y) if relative else y)  # 垂直移动，x 不变
            points.append(current)
        elif op == "Z":
            closed = True  # 标记路径闭合
            command = None
        else:
            return None
    # 仅当闭合且顶点数>=4（矩形的四条边）时才认为是有效矩形候选
    return points if closed and len(points) >= 4 else None


def _rectangle_bbox(
    path_data: str, matrix: Sequence[float], tolerance: float = 1e-4
) -> list[float] | None:
    """把一条 SVG 路径经 matrix 变换后，校验它是否为"轴对齐矩形"，是则返回其包围盒。

    步骤：
    1. 解析路径顶点并逐点施加仿射变换；
    2. 计算变换后的包围盒 box 及其四个理论角点 corners；
    3. 去重后要求恰好 4 个不同顶点，且每个顶点都落在某个包围盒角点上
       （容差 tolerance）。这保证矩形边平行于坐标轴（axis-aligned），
       否则（如旋转/错切矩形）返回 None，交由上层作诊断处理。
    """
    points = _path_points(path_data)
    if points is None:
        return None
    transformed = [_point(matrix, point) for point in points]  # 顶点施加变换
    box = _bbox(transformed)
    corners = (  # 包围盒的四个角点（左上、右上、右下、左下）
        (box[0], box[1]),
        (box[2], box[1]),
        (box[2], box[3]),
        (box[0], box[3]),
    )
    unique: list[tuple[float, float]] = []
    for point in transformed:  # 按容差去重，得到不同顶点
        if not any(math.dist(point, other) <= tolerance for other in unique):
            unique.append(point)
    if len(unique) != 4:
        return None  # 不是恰好 4 个顶点，非矩形
    # 每个顶点都必须与某个包围盒角点重合 -> 边与坐标轴对齐
    if not all(any(math.dist(point, corner) <= tolerance for corner in corners) for point in unique):
        return None
    return box


def _ancestor_chain(element: Any, parents: Mapping[Any, Any]) -> list[Any]:
    """返回从根节点到 element 的祖先链（含 element 自身），按根->叶顺序。

    parents 为"子节点 -> 父节点"的映射，用于自底向上回溯再反转。
    """
    chain: list[Any] = []
    current = element
    while current is not None:
        chain.append(current)
        current = parents.get(current)  # 逐级向上找父节点
    return list(reversed(chain))  # 反转为根->叶顺序


def _composed_transform(chain: Sequence[Any]) -> tuple[float, float, float, float, float, float] | None:
    """把祖先链上各元素的 transform 依次左乘，得到复合（累积）仿射变换。

    从根到叶顺序累乘：result = root_transform ∘ ... ∘ leaf_transform。
    链上任一 transform 无法解析（非 matrix 形式）则返回 None。
    """
    result = IDENTITY
    for element in chain:
        local = _matrix(element.get("transform"))
        if local is None:
            return None
        result = _multiply(result, local)  # 累积复合变换
    return result


def _clip_rectangle(clip: Any, parents: Mapping[Any, Any]) -> list[float] | None:
    """从一个 clipPath 元素解析出矩形裁剪框（页面坐标下的包围盒）。

    仅当 clip 内恰好包含一条 path 且该 path 在其自身到 clip 的变换下
    构成轴对齐矩形时才返回包围盒；否则返回 None（非矩形/无法解析）。
    """
    paths = [item for item in clip.iter() if etree.QName(item).localname == "path"]
    if len(paths) != 1:
        return None  # clipPath 内必须恰好一条 path
    path = paths[0]
    chain = _ancestor_chain(path, parents)
    clip_index = chain.index(clip)
    # 只取从 clip 到 path 这一段的复合变换（clip 之上的变换不计入裁剪坐标系）
    transform = _composed_transform(chain[clip_index:])
    if transform is None:
        return None
    return _rectangle_bbox(path.get("d", ""), transform)


def _intersect(first: Sequence[float], second: Sequence[float]) -> list[float] | None:
    """求两个轴对齐包围盒的交集矩形；无重叠（退化）时返回 None。"""
    result = [
        max(float(first[0]), float(second[0])),  # 交集左边界取较大者
        max(float(first[1]), float(second[1])),  # 交集上边界取较大者
        min(float(first[2]), float(second[2])),  # 交集右边界取较小者
        min(float(first[3]), float(second[3])),  # 交集下边界取较小者
    ]
    # 宽高均需为正才是有效交集
    return result if result[2] > result[0] and result[3] > result[1] else None


def _bbox_error(first: Sequence[float], second: Sequence[float]) -> float:
    """两个包围盒的 L1 误差（四个坐标绝对差之和）；维度不符返回无穷大。"""
    if len(first) != 4 or len(second) != 4:
        return math.inf
    return sum(abs(float(a) - float(b)) for a, b in zip(first, second))


def _transform_corners(matrix: Sequence[float]) -> list[tuple[float, float]]:
    """把单位方框 [0,1]x[0,1] 的四个角经仿射矩阵变换，返回四个角点坐标。

    角点顺序：(0,0)、(1,0)、(1,1)、(0,1)。用于"四角映射"比较两个变换是否等价。
    """
    return [
        _point(matrix, point)
        for point in ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
    ]


def _transform_corner_error(
    first: Sequence[float], second: Sequence[float]
) -> float:
    """两个仿射变换的"四角最大距离"误差：对单位方框四角取变换后欧氏距离的最大值。

    该指标用于判断 Scene 的 source_transform 与 SVG 的 unit_transform 是否
    在几何上一致（corner-for-corner）。任一维度不符返回无穷大。
    """
    if len(first) != 6 or len(second) != 6:
        return math.inf
    try:
        first_corners = _transform_corners(first)
        second_corners = _transform_corners(second)
    except (TypeError, ValueError):
        return math.inf
    return max(  # 四个角点对应距离的最大值（最坏情形误差）
        math.dist(first_corner, second_corner)
        for first_corner, second_corner in zip(first_corners, second_corners)
    )


def _native_transform_corners(transform: Mapping[str, Any]) -> list[tuple[float, float]]:
    """由"原生 PPT 变换参数"（中心/宽高/旋转角/翻转）重建单位方框四角的页面坐标。

    用于把分解得到的原生参数再"正向投影"回四角，与源矩阵四角比较以验证分解无损。
    计算流程：先把单位方框角点平移到以中心为原点（[-w/2,w/2]x[-h/2,h/2]），
    施加翻转（flip），再施加旋转矩阵，最后平移到中心。
    """
    center_x, center_y = (float(value) for value in transform["center"])
    width = float(transform["width"])
    height = float(transform["height"])
    angle = math.radians(float(transform["rotation_deg"]))  # 角度转弧度
    cosine, sine = math.cos(angle), math.sin(angle)
    flip_horizontal = bool(transform.get("flip_horizontal", False))
    flip_vertical = bool(transform.get("flip_vertical", False))
    corners: list[tuple[float, float]] = []
    for u, v in ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)):
        x = (u - 0.5) * width  # 以中心为原点的局部 x
        y = (v - 0.5) * height  # 以中心为原点的局部 y
        if flip_horizontal:
            x = -x  # 水平翻转
        if flip_vertical:
            y = -y  # 垂直翻转
        corners.append(
            (
                center_x + cosine * x - sine * y,  # 旋转后再平移回中心（x'）
                center_y + sine * x + cosine * y,  # 旋转后再平移回中心（y'）
            )
        )
    return corners


def _decompose_image_transform(
    matrix: Sequence[float] | None,
    *,
    orthogonality_epsilon: float = 1e-5,
    snap_epsilon_deg: float = 1e-4,
    reprojection_epsilon_pt: float = 1e-6,
) -> dict[str, Any]:
    """Decompose a unit-image affine transform into native PPT operations.

    把"单位图片"的仿射变换矩阵分解为 PPT 可原生表达的操作
    （中心、宽高、旋转角、水平/垂直翻转）。

    分解逻辑（矩阵为 (a,b,c,d,e,f)，线性部分为 [[a,c],[b,d]]）：
    - width = |第一列 (a,b)|，height = |第二列 (c,d)|，即两个基向量的长度（缩放）；
    - 正交性校验：归一化点积 |a*c+b*d|/(w*h) 应约等于 0，否则说明存在错切
      （shear），标记为 unsupported；
    - 行列式 determinant = a*d - b*c，其符号为负表示含镜像翻转（reflection），
      这里归为垂直翻转 flip_vertical；|det| 过小视为退化变换；
    - 旋转角 rotation_deg = atan2(b, a)，并对 0/90/180/270/360 度做吸附（snap）；
    - 中心点由四角平均推出：center = (e,f) + (第一列+第二列)/2；
    - 最后用分解参数重建四角并与源矩阵四角比较（重投影误差），超阈值则判定分解失败。

    参数：
      orthogonality_epsilon: 正交性/退化判定阈值；
      snap_epsilon_deg: 旋转角吸附到正交方位的角度容差；
      reprojection_epsilon_pt: 四角重投影误差容差（单位：点 pt）。
    返回：包含 status（supported/unsupported）及各分解字段的字典。
    """

    if matrix is None or len(matrix) != 6:
        return {"status": "unsupported", "reason": "invalid_or_missing_source_transform"}
    try:
        a, b, c, d, e, f = (float(value) for value in matrix)
    except (TypeError, ValueError):
        return {"status": "unsupported", "reason": "invalid_or_missing_source_transform"}
    if not all(math.isfinite(value) for value in (a, b, c, d, e, f)):
        return {"status": "unsupported", "reason": "invalid_or_missing_source_transform"}

    width = math.hypot(a, b)  # 第一列基向量长度 -> 宽度缩放
    height = math.hypot(c, d)  # 第二列基向量长度 -> 高度缩放
    if width <= orthogonality_epsilon or height <= orthogonality_epsilon:
        return {"status": "unsupported", "reason": "degenerate_image_transform"}
    normalized_dot = abs(a * c + b * d) / (width * height)  # 两基向量归一化点积->正交性
    determinant = a * d - b * c  # 行列式：符号表示是否含翻转，绝对值为面积缩放
    normalized_determinant = abs(determinant) / (width * height)
    if normalized_dot > orthogonality_epsilon:
        return {  # 点积非零 -> 两轴不垂直 -> 错切，无法原生表达
            "status": "unsupported",
            "reason": "sheared_image",
            "orthogonality_error": normalized_dot,
        }
    if normalized_determinant <= orthogonality_epsilon:
        return {"status": "unsupported", "reason": "degenerate_image_transform"}

    rotation_deg = math.degrees(math.atan2(b, a)) % 360.0  # 由第一列方向求旋转角
    for cardinal in (0.0, 90.0, 180.0, 270.0, 360.0):
        if abs(rotation_deg - cardinal) <= snap_epsilon_deg:
            rotation_deg = cardinal % 360.0  # 吸附到正交方位，消除数值噪声
            break
    center_x = e + (a + c) / 2.0  # 单位方框中心经变换后的 x
    center_y = f + (b + d) / 2.0  # 单位方框中心经变换后的 y
    result: dict[str, Any] = {
        "status": "supported",
        "rotation_deg": rotation_deg,
        "width": width,
        "height": height,
        "center": [center_x, center_y],
        "unrotated_bbox": [  # 未旋转状态下、以中心为准的轴对齐包围盒
            center_x - width / 2.0,
            center_y - height / 2.0,
            center_x + width / 2.0,
            center_y + height / 2.0,
        ],
        "flip_horizontal": False,  # 约定翻转归到垂直方向表达
        "flip_vertical": determinant < 0,  # 行列式为负 -> 含镜像翻转
        "determinant": determinant,
        "orthogonality_error": normalized_dot,
    }
    source_corners = _transform_corners((a, b, c, d, e, f))  # 源矩阵映射的四角
    native_corners = _native_transform_corners(result)  # 分解参数重建的四角
    reprojection_error = max(  # 四角重投影最大误差，衡量分解是否无损
        math.dist(source_corner, native_corner)
        for source_corner, native_corner in zip(source_corners, native_corners)
    )
    if reprojection_error > reprojection_epsilon_pt:
        return {  # 重建四角偏差过大 -> 分解不可靠，放弃原生恢复
            "status": "unsupported",
            "reason": "native_transform_reprojection_failed",
            "corner_reprojection_error_pt": reprojection_error,
        }
    result["corner_reprojection_error_pt"] = reprojection_error
    return result


def _unit_image_transform(
    matrix: Sequence[float],
    *,
    x: float,
    y: float,
    width: float,
    height: float,
) -> list[float]:
    """Convert an SVG image rectangle transform to a unit-image transform.

    把"SVG 图片矩形（位于 x,y，宽 width，高 height）+ 其 matrix 变换"
    折算为作用在单位方框 [0,1]x[0,1] 上的等价仿射变换。

    即：先用 (width,height) 缩放并平移 (x,y) 把单位方框映射到图片矩形，
    再左乘 matrix。这样得到的 6 元组可直接与 Scene 的 source_transform 做四角比较。
    """

    a, b, c, d, e, f = (float(value) for value in matrix)
    return [
        a * width,   # 单位方框 u 方向基向量经缩放与 matrix 后的 x 分量
        b * width,   # 同上的 y 分量
        c * height,  # 单位方框 v 方向基向量经缩放与 matrix 后的 x 分量
        d * height,  # 同上的 y 分量
        a * x + c * y + e,  # 图片原点 (x,y) 经 matrix 后的平移 x
        b * x + d * y + f,  # 图片原点 (x,y) 经 matrix 后的平移 y
    ]


def _slide_bounds_already_clip(
    full_bbox: Sequence[float],
    visible_bbox: Sequence[float],
    page_bbox: Sequence[float],
    tolerance: float = 0.01,
) -> bool:
    """判断"可见区域"是否只是由页面边界裁出的（而非真实内容裁剪）。

    若图片完整包围盒与页面框的交集恰好等于可见包围盒（容差内），
    说明该"裁剪"仅源于超出页面被切掉，不构成有意义的内容裁剪。
    """
    page_intersection = _intersect(full_bbox, page_bbox)  # 完整框与页面框求交
    return page_intersection is not None and _bbox_error(page_intersection, visible_bbox) <= tolerance


def _valid_xml_codepoint(value: int) -> bool:
    """判断码位是否为 XML 1.0 允许的合法字符（用于清洗非法字符）。"""
    return (
        value in {0x9, 0xA, 0xD}  # Tab、换行、回车
        or 0x20 <= value <= 0xD7FF  # 常规可打印区间（不含代理区）
        or 0xE000 <= value <= 0xFFFD  # 私用/其余合法 BMP 区间
        or 0x10000 <= value <= 0x10FFFF  # 补充平面
    )


def _sanitize_svg_xml(svg: str) -> tuple[str, int]:
    """Remove only characters that XML 1.0 cannot represent.

    MuPDF can emit numeric references for isolated PDF text surrogates.  Text
    is irrelevant to image placement/clip analysis, but an invalid reference
    otherwise prevents the complete SVG document from being parsed.

    仅移除 XML 1.0 无法表示的字符：MuPDF 可能为孤立的 PDF 文本代理项输出
    非法数字字符引用。文本本身与图片摆放/裁剪分析无关，但一个非法引用会
    导致整份 SVG 无法被解析，故在此清洗。返回 (清洗后字符串, 移除数量)。
    """
    removed = 0

    def replace_reference(match: re.Match[str]) -> str:
        # 处理数字字符引用：合法则原样保留，非法则删除并计数
        nonlocal removed
        value = int(match.group(1), 16) if match.group(1) else int(match.group(2))  # 十六进制或十进制
        if _valid_xml_codepoint(value):
            return match.group(0)
        removed += 1
        return ""

    svg = XML_CHAR_REF.sub(replace_reference, svg)  # 先清洗数字字符引用
    valid_characters: list[str] = []
    for character in svg:  # 再逐字符过滤直接嵌入的非法字符
        if _valid_xml_codepoint(ord(character)):
            valid_characters.append(character)
        else:
            removed += 1
    return "".join(valid_characters), removed


def _svg_placements(pdf_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """从 PDF 首页的 MuPDF SVG 中抽取所有可见图片摆放（placement）及其裁剪信息。

    对每个 <image>/<use> 元素：
    - 计算祖先链上的复合变换 transform；
    - 由图片矩形四角推出页面坐标下的完整包围盒 full_bbox；
    - 折算出作用于单位方框的 unit_transform（供与 Scene 变换四角比较）；
    - 沿祖先链收集 clip-path 引用，解析出矩形裁剪框（无法解析的记为 unsupported）。
    跳过位于 <defs>/<mask> 内的元素（非实际渲染）。返回 (placements, warnings)。
    """
    with fitz.open(pdf_path) as document:
        svg = document[0].get_svg_image(text_as_path=False)  # 导出首页 SVG（文本不转路径）
    svg, removed_invalid_xml_characters = _sanitize_svg_xml(svg)  # 清洗非法 XML 字符
    root = etree.fromstring(svg.encode("utf-8"))
    parents = {child: parent for parent in root.iter() for child in parent}  # 子->父映射
    by_id = {item.get("id"): item for item in root.iter() if item.get("id")}  # id->元素索引
    placements: list[dict[str, Any]] = []
    warnings: list[str] = []
    if removed_invalid_xml_characters:
        warnings.append(
            f"removed {removed_invalid_xml_characters} invalid XML text character reference(s)"
        )
    for element in root.iter():
        tag = etree.QName(element).localname
        if tag not in {"image", "use"}:
            continue  # 只关心图片及其引用
        chain = _ancestor_chain(element, parents)
        ancestor_tags = {etree.QName(item).localname for item in chain[:-1]}
        if "defs" in ancestor_tags or "mask" in ancestor_tags:
            continue  # defs/mask 内的不是实际可见渲染
        reference = None
        if tag == "use":
            # <use> 通过 xlink:href 引用真实 <image>，取其宽高
            href = element.get("{http://www.w3.org/1999/xlink}href", "")
            reference = by_id.get(href.removeprefix("#"))
        width = float(element.get("width") or (reference.get("width") if reference is not None else 0) or 0)
        height = float(element.get("height") or (reference.get("height") if reference is not None else 0) or 0)
        x, y = float(element.get("x", 0)), float(element.get("y", 0))
        transform = _composed_transform(chain)  # 祖先链复合变换
        if transform is None or width <= 0 or height <= 0:
            warnings.append("unusable visible SVG image placement")
            continue
        full_bbox = _bbox(  # 图片矩形四角经变换后的页面包围盒
            _point(transform, point)
            for point in ((x, y), (x + width, y), (x + width, y + height), (x, y + height))
        )
        clip_ids: list[str] = []
        for ancestor in chain:  # 沿祖先链收集所有 clip-path 引用 id
            match = URL_ID.fullmatch(ancestor.get("clip-path", ""))
            if match:
                clip_ids.append(match.group(1))
        clip_rectangles: list[list[float]] = []
        unsupported_clip_ids: list[str] = []
        for clip_id in clip_ids:
            clip = by_id.get(clip_id)
            rectangle = _clip_rectangle(clip, parents) if clip is not None else None
            if rectangle is None:
                unsupported_clip_ids.append(clip_id)  # 非矩形/无法解析的裁剪
            else:
                clip_rectangles.append(rectangle)  # 可用的矩形裁剪框
        placements.append(
            {
                "full_bbox": full_bbox,
                "transform": list(transform),
                "unit_transform": _unit_image_transform(
                    transform,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                ),
                "clip_ids": clip_ids,
                "clip_rectangles": clip_rectangles,
                "unsupported_clip_ids": unsupported_clip_ids,
            }
        )
    return placements, warnings


def restore_rectangular_image_clips(
    pdf_path: Path,
    scene: Mapping[str, Any],
    *,
    match_tolerance_pt: float = 0.08,
    crop_epsilon: float = 1e-5,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a copied scene with safe native transforms and crops.

    主入口：返回一份场景副本，其中安全可恢复的图片被赋予原生变换（旋转/翻转/缩放）
    或可编辑裁剪（crop），并附带一份诊断报告。

    总体流程：
    1. 从场景中筛出所有 image 对象，并从 PDF 抽取 SVG placement 列表；
    2. 候选匹配：用包围盒 L1 误差把 image 与 placement 配对；若 image 带有
       source_transform，再用"四角误差"进一步校验；
    3. 唯一性筛选：仅保留 image 与 placement 一一对应（互相唯一）的匹配，
       歧义匹配不处理；
    4. 对每个唯一匹配，依次判定裁剪矩形交集、是否仅为页面边界裁剪、变换是否可
       原生表达（分解），据此得出 transformed / cropped / unchanged 三类结果。

    参数：
      match_tolerance_pt: 包围盒与四角匹配的容差（单位：点 pt）；
      crop_epsilon: 判定裁剪是否有效/变换是否可忽略的极小阈值。
    返回：(修改后的场景副本, 诊断报告字典)。
    """

    result = deepcopy(scene)  # 深拷贝，避免修改调用方原始场景
    images = [item for item in result.get("objects", []) if item.get("type") == "image"]
    placements, warnings = _svg_placements(pdf_path)
    with fitz.open(pdf_path) as document:
        page_rect = document[0].rect  # 页面矩形（用于识别页面边界裁剪）
        page_bbox = [page_rect.x0, page_rect.y0, page_rect.x1, page_rect.y1]

    # proposals：候选匹配 (bbox误差, 四角误差, image下标, placement下标)
    proposals: list[tuple[float, float | None, int, int]] = []
    bbox_candidate_counts = [0 for _ in images]  # 每张图 bbox 命中的候选数
    transform_mismatch_counts = [0 for _ in images]  # 每张图因四角不符被否的数
    for image_index, image in enumerate(images):
        for placement_index, placement in enumerate(placements):
            error = _bbox_error(image.get("bbox", []), placement["full_bbox"])  # 包围盒 L1 误差
            if error > match_tolerance_pt:
                continue  # 包围盒差异过大，不是候选
            bbox_candidate_counts[image_index] += 1
            source_transform = image.get("geometry", {}).get("source_transform")
            corner_error: float | None = None
            if isinstance(source_transform, Sequence) and not isinstance(
                source_transform, (str, bytes)
            ):
                # 若图片带原始变换，用四角误差进一步校验几何一致性
                corner_error = _transform_corner_error(
                    source_transform, placement["unit_transform"]
                )
                if corner_error > match_tolerance_pt:
                    transform_mismatch_counts[image_index] += 1
                    continue  # 四角不吻合，剔除该候选
            proposals.append((error, corner_error, image_index, placement_index))

    # 按 image / placement 分别归集候选，用于唯一性判定
    candidates_by_image: dict[int, list[tuple[int, float, float | None]]] = {}
    candidates_by_placement: dict[int, list[int]] = {}
    for error, corner_error, image_index, placement_index in proposals:
        candidates_by_image.setdefault(image_index, []).append(
            (placement_index, error, corner_error)
        )
        candidates_by_placement.setdefault(placement_index, []).append(image_index)
    matches: dict[int, tuple[int, float, float | None]] = {}
    equivalent_ambiguous_matches: set[int] = set()
    for image_index, candidates in candidates_by_image.items():
        if len(candidates) == 1:
            placement_index, error, corner_error = candidates[0]
            if len(candidates_by_placement.get(placement_index, [])) == 1:
                matches[image_index] = (placement_index, error, corner_error)  # 双向唯一匹配
                continue

        # Repeated references to one image resource can produce several Scene
        # objects and several indistinguishable SVG placements.  Requiring a
        # globally unique occurrence then discards a crop/flip which is in fact
        # unambiguous.  Reuse an arbitrary occurrence only when every compatible
        # candidate has the same full rectangle, unit transform and effective
        # rectangular clip.  This proves that occurrence identity cannot change
        # the native result; any unsupported or divergent clip remains ambiguous.
        if not candidates:
            continue
        equivalent: list[tuple[int, float, float | None, list[float]]] = []
        for placement_index, error, corner_error in candidates:
            placement = placements[placement_index]
            if placement["unsupported_clip_ids"]:
                equivalent = []
                break
            visible = list(placement["full_bbox"])
            for rectangle in placement["clip_rectangles"]:
                intersection = _intersect(visible, rectangle)
                if intersection is None:
                    visible = []
                    break
                visible = intersection
            if not visible:
                equivalent = []
                break
            equivalent.append((placement_index, error, corner_error, visible))
        if len(equivalent) != len(candidates):
            continue
        first = placements[equivalent[0][0]]
        first_visible = equivalent[0][3]
        if any(
            _bbox_error(first["full_bbox"], placements[item[0]]["full_bbox"]) > 0.01
            or _transform_corner_error(first["unit_transform"], placements[item[0]]["unit_transform"]) > 0.01
            or _bbox_error(first_visible, item[3]) > 0.01
            for item in equivalent[1:]
        ):
            continue
        placement_index, error, corner_error, _ = min(
            equivalent, key=lambda item: (item[1], item[0])
        )
        matches[image_index] = (placement_index, error, corner_error)
        equivalent_ambiguous_matches.add(image_index)

    records: list[dict[str, Any]] = []  # 每张图的处理结果诊断记录
    for image_index, image in enumerate(images):
        base = {"object_id": image.get("id"), "source_bbox": image.get("bbox")}
        if image_index not in matches:
            # 未获得唯一匹配：区分具体原因（歧义 / 变换不符 / 无唯一匹配）
            candidates = candidates_by_image.get(image_index, [])
            if len(candidates) > 1 or any(
                len(candidates_by_placement.get(candidate[0], [])) > 1
                for candidate in candidates
            ):
                reason = "ambiguous_svg_placement_match"  # 歧义匹配
            elif (
                bbox_candidate_counts[image_index] > 0
                and transform_mismatch_counts[image_index]
                == bbox_candidate_counts[image_index]
            ):
                reason = "source_svg_transform_mismatch"  # 所有候选四角都不符
            else:
                reason = "no_unique_svg_placement_match"  # 无可用匹配
            records.append(
                {
                    **base,
                    "status": "unchanged",
                    "reason": reason,
                    "bbox_candidate_count": bbox_candidate_counts[image_index],
                    "compatible_candidate_count": len(candidates),
                }
            )
            continue
        placement_index, error, svg_corner_error = matches[image_index]
        placement = placements[placement_index]
        ambiguity_resolution = (
            "equivalent_ambiguous_svg_placement_match"
            if image_index in equivalent_ambiguous_matches
            else None
        )
        if placement["unsupported_clip_ids"]:
            # 存在非矩形/无法解析的裁剪，无法安全恢复，保持不变
            records.append(
                {
                    **base,
                    "status": "unchanged",
                    "reason": "non_rectangular_or_unparsed_clip",
                    "clip_ids": placement["unsupported_clip_ids"],
                    "match_error_pt": error,
                }
            )
            continue
        visible = list(placement["full_bbox"])  # 从完整框出发
        for rectangle in placement["clip_rectangles"]:
            intersection = _intersect(visible, rectangle)  # 依次与各矩形裁剪求交
            if intersection is None:
                visible = []  # 交集为空 -> 完全被裁掉
                break
            visible = intersection
        if not visible:
            records.append({**base, "status": "unchanged", "reason": "empty_clip_intersection", "match_error_pt": error})
            continue
        full = placement["full_bbox"]  # 图片完整（未裁剪）包围盒
        slide_bounds_clip = _slide_bounds_already_clip(full, visible, page_bbox)  # 裁剪是否仅来自页面边界
        clip_reduction_pt = max(  # 完整框到可见框的最大边界收缩量（衡量裁剪强度）
            abs(float(first) - float(second))
            for first, second in zip(full, visible)
        )
        transform_info = _decompose_image_transform(  # 分解图片原始变换
            image.get("geometry", {}).get("source_transform")
        )
        unit_transform = placement["unit_transform"]
        # SVG 侧是否隐含非平凡变换：存在旋转分量(b/c)或负缩放(a/d)
        svg_needs_transform = (
            abs(float(unit_transform[1])) > crop_epsilon
            or abs(float(unit_transform[2])) > crop_epsilon
            or float(unit_transform[0]) < 0
            or float(unit_transform[3]) < 0
        )
        if transform_info.get("status") != "supported":
            # 变换无法原生表达（错切/退化/重投影失败等）
            if svg_needs_transform:
                # 且 SVG 也确实需要变换 -> 无法安全恢复，保持不变
                records.append(
                    {
                        **base,
                        "status": "unchanged",
                        "reason": transform_info.get(
                            "reason", "unsupported_image_transform"
                        ),
                        "match_error_pt": error,
                        "svg_corner_error_pt": svg_corner_error,
                        "orthogonality_error": transform_info.get(
                            "orthogonality_error"
                        ),
                        "corner_reprojection_error_pt": transform_info.get(
                            "corner_reprojection_error_pt"
                        ),
                    }
                )
                continue
        else:
            rotation = float(transform_info["rotation_deg"])
            # 是否需要原生变换：存在非零旋转（离 0/360 度足够远）或任一方向翻转
            needs_native_transform = (
                min(rotation, 360.0 - rotation) > 1e-4
                or bool(
                    transform_info["flip_horizontal"]
                    or transform_info["flip_vertical"]
                )
            )
            if needs_native_transform:
                # 轴对齐镜像可精确组合裁剪；任意旋转叠加裁剪仍保留诊断。
                meaningful_clip = (
                    not slide_bounds_clip
                    and clip_reduction_pt > match_tolerance_pt
                )
                if meaningful_clip:
                    source_matrix = image.get("geometry", {}).get("source_transform", [])
                    # Axis-aligned reflection and rectangular crop compose
                    # exactly. Crop fractions are in source-image coordinates,
                    # so swap the corresponding sides before applying flips.
                    if (len(source_matrix) == 6
                            and abs(float(source_matrix[1])) < 1e-7
                            and abs(float(source_matrix[2])) < 1e-7):
                        width, height = full[2] - full[0], full[3] - full[1]
                        crop = {
                            "left": max(0.0, (visible[0] - full[0]) / width),
                            "right": max(0.0, (full[2] - visible[2]) / width),
                            "top": max(0.0, (visible[1] - full[1]) / height),
                            "bottom": max(0.0, (full[3] - visible[3]) / height),
                        }
                        flip_h = float(source_matrix[0]) < 0
                        flip_v = float(source_matrix[3]) < 0
                        if flip_h:
                            crop['left'], crop['right'] = crop['right'], crop['left']
                        if flip_v:
                            crop['top'], crop['bottom'] = crop['bottom'], crop['top']
                        image.update(bbox=list(visible), full_bbox=list(full), crop=crop,
                                     rotation=0.0, flip_horizontal=flip_h, flip_vertical=flip_v)
                        image.setdefault('geometry', {})['image_transform_restore'] = {
                            'strategy': 'native_axis_aligned_flip_and_crop',
                            'source_transform': list(source_matrix),
                            'visible_bbox_page': list(visible), 'crop': crop,
                        }
                        records.append({**base, 'status': 'transformed',
                                        'strategy': 'native_axis_aligned_flip_and_crop',
                                        'match_resolution': ambiguity_resolution,
                                        'visible_bbox': list(visible), 'crop': crop,
                                        'flip_horizontal': flip_h, 'flip_vertical': flip_v,
                                        'match_error_pt': error})
                        continue
                    records.append(
                        {
                            **base,
                            "status": "unchanged",
                            "reason": "transformed_image_with_nontrivial_clip",
                            "visible_bbox": [float(value) for value in visible],
                            "match_error_pt": error,
                            "svg_corner_error_pt": svg_corner_error,
                        }
                    )
                    continue
                # 原生恢复：用未旋转包围盒替换 bbox，并记录旋转/翻转参数
                original_bbox = [float(value) for value in image["bbox"]]
                image["bbox"] = [
                    float(value) for value in transform_info["unrotated_bbox"]
                ]
                image["rotation"] = rotation
                image["flip_horizontal"] = bool(
                    transform_info["flip_horizontal"]
                )
                image["flip_vertical"] = bool(transform_info["flip_vertical"])
                image.setdefault("geometry", {})["image_transform_restore"] = {
                    "strategy": "native_rotation_scale_flip",
                    "source_transform": list(
                        image.get("geometry", {}).get("source_transform", [])
                    ),
                    "source_visible_bbox_page": original_bbox,
                    "unrotated_bbox_page": image["bbox"],
                    "rotation_deg": rotation,
                    "flip_horizontal": image["flip_horizontal"],
                    "flip_vertical": image["flip_vertical"],
                    "svg_corner_error_pt": svg_corner_error,
                    "native_corner_reprojection_error_pt": transform_info.get(
                        "corner_reprojection_error_pt"
                    ),
                }
                records.append(
                    {
                        **base,
                        "status": "transformed",  # 结果：原生变换已恢复
                        "strategy": "native_rotation_scale_flip",
                        "match_resolution": ambiguity_resolution,
                        "unrotated_bbox": image["bbox"],
                        "rotation_deg": rotation,
                        "flip_horizontal": image["flip_horizontal"],
                        "flip_vertical": image["flip_vertical"],
                        "clip_ids": placement["clip_ids"],
                        "match_error_pt": error,
                        "svg_corner_error_pt": svg_corner_error,
                        "native_corner_reprojection_error_pt": transform_info.get(
                            "corner_reprojection_error_pt"
                        ),
                    }
                )
                continue
        if slide_bounds_clip:
            # 仅被页面边界裁剪，非内容裁剪，保持不变
            records.append(
                {
                    **base,
                    "status": "unchanged",
                    "reason": "slide_bounds_already_clip",
                    "visible_bbox": [float(value) for value in visible],
                    "clip_ids": placement["clip_ids"],
                    "match_error_pt": error,
                }
            )
            continue
        width, height = full[2] - full[0], full[3] - full[1]  # 完整框宽高
        # 计算四个方向的裁剪比例（相对完整框宽/高，钳制到 [0,1]）
        crop = {
            "left": max(0.0, min(1.0, (visible[0] - full[0]) / width)),    # 左裁剪比例
            "top": max(0.0, min(1.0, (visible[1] - full[1]) / height)),    # 上裁剪比例
            "right": max(0.0, min(1.0, (full[2] - visible[2]) / width)),   # 右裁剪比例
            "bottom": max(0.0, min(1.0, (full[3] - visible[3]) / height)), # 下裁剪比例
        }
        if max(crop.values()) <= crop_epsilon:
            # 裁剪量可忽略，等于没裁 -> 保持不变
            records.append({**base, "status": "unchanged", "reason": "clip_does_not_reduce_image", "match_error_pt": error})
            continue
        if crop["left"] + crop["right"] >= 1.0 or crop["top"] + crop["bottom"] >= 1.0:
            # 左右或上下裁剪比例之和>=1，退化为无剩余可见区域 -> 无效裁剪
            records.append({**base, "status": "unchanged", "reason": "invalid_crop_fraction", "match_error_pt": error})
            continue
        image["full_bbox"] = [float(value) for value in image["bbox"]]  # 保存裁剪前的完整框
        image["bbox"] = [float(value) for value in visible]  # bbox 更新为可见区域
        image["crop"] = crop  # 写入可编辑裁剪比例
        image.setdefault("geometry", {})["image_clip_restore"] = {
            "strategy": "native_src_rect",
            "clip_ids": placement["clip_ids"],
            "full_bbox_page": image["full_bbox"],
            "visible_bbox_page": image["bbox"],
        }
        records.append(
                {
                    **base,
                    "status": "cropped",  # 结果：可编辑裁剪已恢复
                    "strategy": "native_src_rect",
                    "match_resolution": ambiguity_resolution,
                "visible_bbox": image["bbox"],
                "crop": crop,
                "clip_ids": placement["clip_ids"],
                "match_error_pt": error,
            }
        )
    # 返回修改后的场景副本，以及汇总各类计数与逐图记录的诊断报告
    return result, {
        "format": "pdf-image-transform-clip-restore-v2",
        "source_pdf": Path(pdf_path).name,
        "image_count": len(images),
        "svg_placement_count": len(placements),
        "matched_image_count": len(matches),
        "transformed_image_count": sum(record["status"] == "transformed" for record in records),
        "cropped_image_count": sum(record["status"] == "cropped" for record in records),
        "unchanged_image_count": sum(record["status"] == "unchanged" for record in records),
        "warnings": warnings,
        "records": records,
    }
