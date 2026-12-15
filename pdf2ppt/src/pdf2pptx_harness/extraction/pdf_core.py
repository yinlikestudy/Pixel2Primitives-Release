#!/usr/bin/env python3
"""Self-contained PDF path inventory and native-vector stream rewriter.

The harness always inventories and rewrites the untouched case input.  Stable
path addresses are ``stream xref + byte start/end``.  Page instances carry the
full Form/page transform, so the same underlying path may have several visible
bboxes without pretending they are independently editable.

中文模块概述
============
本文件是"基于图形学的 PDF -> PPTX 转换管线"中的底层提取核心，负责从 PDF 内容流
(content stream) 中解析出矢量路径、文本块、内联图像、着色(shading)等图元，并支持
对原始字节流做改写(例如把某条路径的绘制操作替换为"不绘制")。

关键设计要点：
- 本模块自带一个 PDF 内容流的词法分析器(tokenizer)，在运算符级别扫描字节流，
  仅借助 PyMuPDF(fitz) 取出原始流字节与对象字典。
- 路径的"稳定地址"由 ``流对象号(xref) + 字节起止位置(start/end)`` 组成，因此即使
  同一条底层路径在页面上被多次绘制(Form XObject 复用)，也能被唯一标识。
- 页面上每个可见实例(Instance)都携带完整的 Form/页面变换矩阵，因此同一条底层路径
  可能对应多个可见包围盒(bbox)，而不假装它们各自独立可编辑。

涉及的图形学概念：坐标系与变换矩阵(CTM)、路径与贝塞尔曲线、颜色空间、裁剪(clip)、
包围盒(bounding box)、图形状态栈(q/Q)等。
"""

from __future__ import annotations

import base64
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

import fitz


WHITESPACE = b"\x00\x09\x0a\x0c\x0d\x20"  # PDF 空白字符：NUL/TAB/LF/FF/CR/空格
DELIMITERS = b"()<>[]{}/%"  # PDF 分隔符，用于切分 token 边界
NUMBER = re.compile(rb"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")  # 匹配 PDF 数值(整数/小数/科学计数)
INDIRECT_ENTRY = re.compile(rb"/([^\s/<>{}\[\]()%]+)\s+(\d+)\s+0\s+R")  # 匹配资源字典中的 "/名字 号 0 R" 间接引用
INLINE_EI = re.compile(rb"(?:\r\n|[\x00\x09\x0a\x0c\x0d\x20])EI(?=[\x00\x09\x0a\x0c\x0d\x20<>{}\[\]()/%%]|$)")  # 匹配内联图像结束标记 EI
PATH_OPERATORS = {b"m", b"l", b"c", b"v", b"y", b"h", b"re"}  # 路径构造运算符：移动/直线/贝塞尔/闭合/矩形
PAINT_OPERATORS = {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"n"}  # 路径绘制运算符，n 为结束但不绘制
FILL_PAINTS = {"f", "F", "f*"}  # 填充类绘制
STROKE_PAINTS = {"S", "s"}  # 描边类绘制
FILL_STROKE_PAINTS = {"B", "B*", "b", "b*"}  # 同时填充加描边
VISIBLE_PAINTS = FILL_PAINTS | STROKE_PAINTS | FILL_STROKE_PAINTS  # 所有可见(会产生像素)的绘制运算符


class PDFSyntaxError(RuntimeError):
    """Raised when a content stream cannot be safely tokenized."""
    # 当内容流无法被安全地词法分析(tokenize)时抛出


@dataclass(frozen=True)
class Token:
    # 词法单元：记录在原始字节流中的起止偏移(start/end)、类别(kind)与字节值(value)
    start: int
    end: int
    kind: str
    value: bytes


@dataclass(frozen=True)
class Matrix:
    # 二维仿射变换矩阵，采用 PDF 行向量约定，参数顺序 [a b c d e f]，(e, f) 为平移分量
    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    e: float = 0.0
    f: float = 0.0

    def transform(self, x: float, y: float) -> tuple[float, float]:
        # 对点 (x, y) 施加仿射变换：x' = ax + cy + e, y' = bx + dy + f
        return (x * self.a + y * self.c + self.e, x * self.b + y * self.d + self.f)

    def values(self) -> list[float]:
        # 以列表形式返回六个矩阵分量
        return [self.a, self.b, self.c, self.d, self.e, self.f]


def compose(left: Matrix, right: Matrix) -> Matrix:
    """Return row-vector composition ``left * right``.

    按 PDF 行向量约定返回矩阵乘积 ``left * right``：等价于先施加 left 再施加 right 的
    复合变换。用于把局部坐标逐层累乘到页面坐标。
    """

    return Matrix(
        left.a * right.a + left.b * right.c,  # 新 a
        left.a * right.b + left.b * right.d,  # 新 b
        left.c * right.a + left.d * right.c,  # 新 c
        left.c * right.b + left.d * right.d,  # 新 d
        left.e * right.a + left.f * right.c + right.e,  # 新 e(平移 x，叠加 right 平移)
        left.e * right.b + left.f * right.d + right.f,  # 新 f(平移 y，叠加 right 平移)
    )


@dataclass
class PathCommand:
    # 单条路径命令：运算符名称(如 m/l/c)与其已变换的控制点列表
    operator: str
    points: list[tuple[float, float]]


@dataclass(frozen=True)
class GraphicsState:
    """Stroke-relevant graphics state visible at a paint operator.

    ``None`` means that the value was not established by an explicit operator
    in the current content stream (or that an unresolved ExtGState may have
    replaced it).  Recovery must treat such values as unknown instead of
    assuming the PDF defaults: Form XObjects inherit their caller's graphics
    state.

    绘制运算符处可见的、与描边/填充相关的图形状态快照。``None`` 表示该值未被当前内容
    流中的显式运算符设置过(或被一个未解析的 ExtGState 替换)；恢复时须把它当作"未知"，
    不能假设 PDF 默认值，因为 Form XObject 会继承其调用者的图形状态。
    """

    ctm: Matrix = Matrix()  # 当前变换矩阵(current transformation matrix)
    raw_line_width: float | None = None  # 原始线宽(未乘 CTM 缩放)
    line_cap: int | None = None  # 线端样式
    line_join: int | None = None  # 线连接样式
    miter_limit: float | None = None  # 斜接限制
    dash_array: tuple[float, ...] | None = None  # 虚线段模式数组
    dash_phase: float | None = None  # 虚线相位偏移
    ext_gstate: str | None = None  # 引用的扩展图形状态字典名
    fill_color_space: str | None = None  # 填充颜色空间(DeviceGray/RGB/CMYK 等)
    fill_pattern: str | None = None  # 填充图案(pattern)名
    clip_path_ids: tuple[str, ...] = ()


@dataclass
class ParsedPath:
    # 从内容流中解析出的一条完整路径(构造+绘制)，携带字节地址与几何/状态信息
    stream_xref: int  # 所属内容流的对象号
    start: int  # 路径在流字节中的起始偏移
    end: int  # 路径在流字节中的结束偏移
    paint: str  # 该路径的绘制运算符(f/S/B/n 等)
    topology: tuple[str, ...]  # 路径命令序列(拓扑)，如 (m, l, l, h)
    operations: int  # 路径构造命令总数
    lines: int  # 直线段数量(re 记 4，l 记 1)
    curves: int  # 曲线段数量(c/v/y)
    contours: int  # 轮廓/子路径数量(m/re 各起一个)
    points: list[tuple[float, float]]  # 已乘 CTM 的坐标点
    commands: list[PathCommand]  # 已变换的命令列表
    raw_content: bytes  # 该路径对应的原始字节片段
    raw_commands: list[PathCommand] = field(default_factory=list)  # 未变换(单位矩阵)的命令列表
    graphics_state: GraphicsState = field(default_factory=GraphicsState)  # 绘制时的图形状态
    path_ctm_consistent: bool = True  # 路径构造期间 CTM 是否始终一致
    clip_rule: str | None = None  # 裁剪规则(W 或 W*)，无则 None
    companion_ids: list[str] = field(default_factory=list)  # 关联路径(如裁剪+填充配对)的 id

    @property
    def path_id(self) -> str:
        # 由流对象号与字节起止位置拼成的稳定唯一路径标识
        return f"x{self.stream_xref}_s{self.start}_e{self.end}"

    @property
    def drawing_type(self) -> str:
        # 归纳绘制类型：f=填充 s=描边 fs=填充加描边 clip=纯裁剪 other=其它
        if self.paint in FILL_PAINTS:
            return "f"
        if self.paint in STROKE_PAINTS:
            return "s"
        if self.paint in FILL_STROKE_PAINTS:
            return "fs"
        if self.paint == "n" and self.clip_rule:
            return "clip"
        return "other"


@dataclass
class DoEvent:
    # 一次 Do 调用(绘制某个 XObject)：资源名、调用处 CTM、字节起止
    resource_name: str
    matrix: Matrix
    start: int
    end: int
    clip_path_ids: tuple[str, ...] = ()


@dataclass
class ShadingPaint:
    resource_name: str
    start: int
    end: int
    graphics_state: GraphicsState


@dataclass
class StreamParse:
    # 单个内容流的解析结果汇总
    paths: list[ParsedPath]  # 解析出的路径列表
    do_events: list[DoEvent]  # Do 调用事件列表
    inline_images: list[tuple[int, int]]  # 内联图像字节区间
    text_blocks: list[tuple[int, int]]  # 文本块(BT...ET)字节区间
    shadings: list[tuple[int, int]]  # 着色(sh)字节区间
    shading_paints: list[ShadingPaint] = field(default_factory=list)


@dataclass
class Instance:
    # 路径在某页上的一次可见实例：页号、变换后包围盒、所用外层矩阵
    page: int
    bbox: tuple[float, float, float, float]
    matrix: Matrix
    execution_order: int | None = None


@dataclass
class PathRecord:
    # 一条底层路径及其在文档各处出现的所有可见实例
    path: ParsedPath
    instances: list[Instance] = field(default_factory=list)


@dataclass
class Inventory:
    # 全文档清单
    records: dict[str, PathRecord]  # path_id -> 路径记录
    parses: dict[int, StreamParse]  # 流 xref -> 解析结果(缓存)
    resource_owners: dict[int, set[int]]  # 流 xref -> 引用它的资源持有者集合
    shading_events: list[tuple[int, str | None, int | None]] = field(default_factory=list)
    clipped_shadings: list[dict[str, Any]] = field(default_factory=list)


def decode_pdf_name(raw: bytes) -> str:
    # 解码 PDF 名称对象：去掉前导 '/'，把 #xx 转义还原为字节，再按 latin-1 解码
    raw = raw[1:] if raw.startswith(b"/") else raw
    raw = re.sub(rb"#([0-9a-fA-F]{2})", lambda match: bytes([int(match.group(1), 16)]), raw)  # 还原 #xx 十六进制转义
    return raw.decode("latin-1", errors="replace")


def skip_space(data: bytes, offset: int) -> int:
    # 跳过空白字符及以 '%' 开头直到行尾的注释，返回下一个有效字节偏移
    while offset < len(data):
        if data[offset] in WHITESPACE:
            offset += 1
        elif data[offset] == ord("%"):  # 注释：% 直到换行
            offset += 1
            while offset < len(data) and data[offset] not in b"\r\n":
                offset += 1
        else:
            break
    return offset


def scan_literal(data: bytes, offset: int) -> int:
    # 扫描字面字符串 "(...)"，处理嵌套括号与反斜杠转义，返回结束右括号之后的偏移
    depth, cursor = 1, offset + 1
    while cursor < len(data) and depth:
        byte = data[cursor]
        if byte == ord("\\"):  # 反斜杠转义：跳过下一个字节
            cursor += 2
            continue
        if byte == ord("("):  # 嵌套左括号，深度加一
            depth += 1
        elif byte == ord(")"):  # 右括号，深度减一
            depth -= 1
        cursor += 1
    if depth:
        raise PDFSyntaxError("unterminated literal string")
    return cursor


def scan_one(data: bytes, offset: int) -> tuple[Token | None, int]:
    # 从 offset 处扫描出下一个 token，返回 (token, 新偏移)；到流尾则返回 (None, offset)
    offset = skip_space(data, offset)
    if offset >= len(data):
        return None, offset
    start, byte = offset, data[offset]
    if byte == ord("("):  # 字面字符串
        end = scan_literal(data, offset)
        return Token(start, end, "string", data[start:end]), end
    if byte == ord("/"):  # 名称对象 /Name
        offset += 1
        while offset < len(data) and data[offset] not in WHITESPACE and data[offset] not in DELIMITERS:
            offset += 1
        return Token(start, offset, "name", data[start:offset]), offset
    if byte == ord("<"):
        if offset + 1 < len(data) and data[offset + 1] == ord("<"):  # 字典起始 <<
            return Token(start, offset + 2, "delimiter", b"<<"), offset + 2
        offset += 1
        while offset < len(data) and data[offset] != ord(">"):  # 十六进制字符串 <...>
            offset += 1
        if offset >= len(data):
            raise PDFSyntaxError("unterminated hex string")
        offset += 1
        return Token(start, offset, "hex", data[start:offset]), offset
    if byte == ord(">") and offset + 1 < len(data) and data[offset + 1] == ord(">"):  # 字典结束 >>
        return Token(start, offset + 2, "delimiter", b">>"), offset + 2
    if byte in b"[]{}":  # 数组/函数分隔符
        return Token(start, offset + 1, "delimiter", data[start : offset + 1]), offset + 1
    offset += 1  # 其余情况：运算符或数值等"word"
    while offset < len(data) and data[offset] not in WHITESPACE and data[offset] not in DELIMITERS:
        offset += 1
    return Token(start, offset, "word", data[start:offset]), offset


def iter_tokens(data: bytes) -> Iterable[Token]:
    # 遍历内容流生成 token 流；把内联图像 BI...ID...EI 整体作为一个 inline_image token 产出
    cursor = 0
    while True:
        token, cursor = scan_one(data, cursor)
        if token is None:
            return
        if token.kind == "word" and token.value == b"BI":  # 内联图像起始
            probe = cursor
            while True:  # 先跳到图像数据起始标记 ID
                item, probe = scan_one(data, probe)
                if item is None:
                    raise PDFSyntaxError("inline image missing ID")
                if item.kind == "word" and item.value == b"ID":
                    break
            match = INLINE_EI.search(data, probe)  # 二进制像素数据不可 token 化，直接搜结束标记 EI
            if match is None:
                raise PDFSyntaxError("inline image missing EI")
            cursor = match.start() + 3  # 跳过分隔符与 "EI"
            yield Token(token.start, cursor, "inline_image", b"BI...EI")
        else:
            yield token


def _graphics_state_balance(streams: Iterable[tuple[int, bytes]]) -> dict[str, Any]:
    """Audit ordered content streams for token-aware ``q`` / ``Q`` balance.

    Page ``/Contents`` arrays are one logical content stream, so their members
    share a single running depth.  Form XObjects are audited separately by
    :func:`graphics_state_audit`.  Tokenization deliberately goes through
    :func:`iter_tokens`, which excludes strings, comments, names, hex strings,
    and inline-image payloads from the operator count.

    审计有序内容流中图形状态保存/恢复运算符 q/Q 的配平情况。
    页面 /Contents 数组视为同一逻辑内容流，共享一个运行深度计数；Form XObject 由
    graphics_state_audit 单独审计。词法分析刻意走 iter_tokens，从而把字符串、注释、
    名称、十六进制串和内联图像负载排除在运算符计数之外，避免误把这些内容中的 q/Q
    字节当作运算符。
    """

    depth = 0  # 当前 q/Q 嵌套深度
    minimum_depth = 0  # 过程中出现过的最小深度(用于检测下溢)
    save_count = 0  # q 出现次数
    restore_count = 0  # Q 出现次数
    underflows: list[dict[str, int]] = []  # 深度变负(Q 多于 q)的位置记录
    tokenization_errors: list[dict[str, Any]] = []  # 无法词法分析的流
    xrefs: list[int] = []
    for xref, data in streams:
        xrefs.append(int(xref))
        try:
            tokens = iter_tokens(data)
            for token in tokens:
                if token.kind != "word":
                    continue
                if token.value == b"q":  # 保存图形状态，深度加一
                    save_count += 1
                    depth += 1
                elif token.value == b"Q":  # 恢复图形状态，深度减一
                    restore_count += 1
                    depth -= 1
                    minimum_depth = min(minimum_depth, depth)
                    if depth < 0:  # 出现 Q 无对应 q 的下溢
                        underflows.append({"xref": int(xref), "offset": token.start})
        except PDFSyntaxError as exc:
            tokenization_errors.append({"xref": int(xref), "message": str(exc)})
    return {
        "content_xrefs": xrefs,
        "q_count": save_count,
        "Q_count": restore_count,
        "final_depth": depth,
        "minimum_depth": minimum_depth,
        "underflows": underflows,
        "tokenization_errors": tokenization_errors,
        # 配平判定：最终深度为 0、过程无下溢、且无词法错误
        "balanced": depth == 0 and minimum_depth >= 0 and not tokenization_errors,
    }


def graphics_state_audit(document: fitz.Document) -> dict[str, Any]:
    """Audit graphics-state balance in all page-reachable content streams.

    Only page content and Form XObjects reached through a tokenized ``Do`` are
    in scope.  Unreferenced object streams cannot affect rendering and are not
    allowed to produce false failures.  A page ``/Contents`` array is checked
    in execution order, while each Form is checked as its own execution unit.

    审计所有"页面可达"内容流的图形状态配平。只有页面内容以及经由 Do 运算符引用到的
    Form XObject 才在审计范围内；未被引用的对象流不影响渲染，不允许造成误报。页面
    /Contents 数组按执行顺序检查，每个 Form 作为独立执行单元单独检查。
    """

    pages: list[dict[str, Any]] = []
    form_pages: dict[int, set[int]] = defaultdict(set)  # Form xref -> 引用到它的页号集合
    traversal_errors: list[dict[str, Any]] = []
    visited: set[tuple[int, int, int]] = set()  # 去重(流,归属者,页)三元组

    def has_own_resources(xref: int) -> bool:
        # 判断该 XObject 是否自带 /Resources 字典
        kind, _ = document.xref_get_key(xref, "Resources")
        return kind not in {"null", "none"}

    def walk(stream_xref: int, owner_xref: int, page_index: int, active: tuple[int, ...]) -> None:
        # 递归遍历内容流及其 Do 引用的 Form；active 为当前递归路径，用于防环与限深
        context = (stream_xref, owner_xref, page_index)
        if context in visited or stream_xref in active or len(active) > 24:  # 已访问/成环/超深则停
            return
        visited.add(context)
        try:
            parsed = parse_stream(document.xref_stream(stream_xref), stream_xref)
        except (PDFSyntaxError, RuntimeError, ValueError) as exc:
            traversal_errors.append(
                {
                    "page": page_index,
                    "xref": stream_xref,
                    "message": f"{type(exc).__name__}: {exc}",
                }
            )
            return
        xobjects = resource_references(document, owner_xref, "XObject")  # 解析可用 XObject 资源名->xref
        for event in parsed.do_events:
            child = xobjects.get(event.resource_name)
            if not child or subtype(document, child) != "/Form":  # 只递归 Form 子类型
                continue
            form_pages[child].add(page_index)
            child_owner = child if has_own_resources(child) else owner_xref  # 无自带资源则继承调用者资源
            walk(child, child_owner, page_index, active + (stream_xref,))

    for page_index, page in enumerate(document):
        content_xrefs = [int(xref) for xref in page.get_contents() if document.xref_is_stream(xref)]
        balance = _graphics_state_balance(  # 页面所有 /Contents 作为一个逻辑流一起配平
            (xref, document.xref_stream(xref)) for xref in content_xrefs
        )
        pages.append({"scope": "page_contents", "page": page_index, **balance})
        for xref in content_xrefs:
            walk(xref, page.xref, page_index, ())  # 从页面内容出发遍历 Form

    forms = []
    for xref, reached_pages in sorted(form_pages.items()):
        forms.append(
            {
                "scope": "form_xobject",
                "xref": xref,
                "pages": sorted(reached_pages),
                **_graphics_state_balance([(xref, document.xref_stream(xref))]),  # 每个 Form 单独配平
            }
        )
    invalid = [record for record in [*pages, *forms] if not record["balanced"]]  # 收集未配平的流
    return {
        "format": "pdf2pptx-graphics-state-audit-v1",
        "ok": not invalid and not traversal_errors,
        "pages": pages,
        "forms": forms,
        "invalid_streams": invalid,
        "traversal_errors": traversal_errors,
    }


def numbers(tokens: list[Token]) -> list[float]:
    # 从操作数 token 列表中筛出数值型 word 并转成 float
    return [float(token.value) for token in tokens if token.kind == "word" and NUMBER.match(token.value)]


def command_points(operator: bytes, values: list[float], matrix: Matrix) -> list[tuple[float, float]]:
    # 根据路径运算符与其操作数，取相关坐标并施加矩阵变换，返回该命令的控制点
    if operator in {b"m", b"l"} and len(values) >= 2:  # 移动/直线：取末尾一个坐标点
        return [matrix.transform(*values[-2:])]
    if operator == b"c" and len(values) >= 6:  # 三次贝塞尔：两个控制点+一个终点
        return [
            matrix.transform(values[-6], values[-5]),
            matrix.transform(values[-4], values[-3]),
            matrix.transform(values[-2], values[-1]),
        ]
    if operator in {b"v", b"y"} and len(values) >= 4:  # 简写贝塞尔：一个控制点+一个终点
        return [matrix.transform(values[-4], values[-3]), matrix.transform(values[-2], values[-1])]
    if operator == b"re" and len(values) >= 4:  # 矩形：由 (x, y, 宽, 高) 展开为四个角点
        x, y, width, height = values[-4:]
        return [
            matrix.transform(x, y),
            matrix.transform(x + width, y),
            matrix.transform(x + width, y + height),
            matrix.transform(x, y + height),
        ]
    return []


def parse_stream(data: bytes, stream_xref: int, *, ext_gstates=None) -> StreamParse:
    # 内容流的核心解释器：逐 token 维护图形状态与路径构造，产出路径/Do/文本/图像/着色
    paths: list[ParsedPath] = []
    do_events: list[DoEvent] = []
    inline_images: list[tuple[int, int]] = []
    text_blocks: list[tuple[int, int]] = []
    shadings: list[tuple[int, int]] = []
    shading_paints: list[ShadingPaint] = []
    operands: list[Token] = []  # 尚未消费的操作数(等待下一个运算符)
    depth = 0  # 数组/字典嵌套深度，避免把其内部 word 当运算符
    graphics_state = GraphicsState()  # 当前图形状态
    stack: list[GraphicsState] = []  # q/Q 图形状态栈
    path_start: int | None = None  # 当前路径起始字节偏移
    topology: list[str] = []  # 当前路径命令序列
    path_points: list[tuple[float, float]] = []  # 当前路径的变换后点集
    commands: list[PathCommand] = []  # 当前路径的变换后命令
    raw_commands: list[PathCommand] = []  # 当前路径的未变换命令
    path_ctm: Matrix | None = None  # 路径开始时的 CTM(用于一致性检查)
    path_ctm_consistent = True  # 路径构造期间 CTM 是否一致
    clip_rule: str | None = None  # 待生效的裁剪规则(W/W*)
    text_start: int | None = None  # 当前文本块起始偏移

    for token in iter_tokens(data):
        if token.kind == "inline_image":  # 内联图像整体记录并清空操作数
            inline_images.append((token.start, token.end))
            operands.clear()
            continue
        if token.kind == "delimiter":  # 维护数组/字典嵌套深度
            depth += 1 if token.value in {b"[", b"<<"} else -1 if token.value in {b"]", b">>"} else 0
            depth = max(0, depth)
            operands.append(token)
            continue
        # 数值/布尔/null、处于嵌套中、或非 word，都当作操作数暂存等待运算符
        is_number = token.kind == "word" and (NUMBER.match(token.value) or token.value in {b"true", b"false", b"null"})
        if token.kind != "word" or depth or is_number:
            operands.append(token)
            continue

        operator = token.value  # 到这里 token 是一个运算符
        operation_start = operands[0].start if operands else token.start  # 该操作起始偏移(含其操作数)
        values = numbers(operands)  # 提取数值操作数
        if operator == b"q":  # 保存图形状态入栈
            stack.append(graphics_state)
        elif operator == b"Q":  # 弹栈恢复图形状态
            if stack:
                graphics_state = stack.pop()
        elif operator == b"cm" and len(values) >= 6:  # 修改 CTM：新 CTM = 局部矩阵 * 旧 CTM
            graphics_state = replace(
                graphics_state,
                ctm=compose(Matrix(*values[-6:]), graphics_state.ctm),
            )
        elif operator == b"w" and values:  # 设置线宽
            graphics_state = replace(graphics_state, raw_line_width=values[-1])
        elif operator == b"J" and values:  # 设置线端样式
            graphics_state = replace(graphics_state, line_cap=int(values[-1]))
        elif operator == b"j" and values:  # 设置线连接样式
            graphics_state = replace(graphics_state, line_join=int(values[-1]))
        elif operator == b"M" and values:  # 设置斜接限制
            graphics_state = replace(graphics_state, miter_limit=values[-1])
        elif operator == b"d" and values:  # 设置虚线：数组为除末位外的操作数，末位为相位
            graphics_state = replace(
                graphics_state,
                dash_array=tuple(values[:-1]),
                dash_phase=values[-1],
            )
        elif operator == b"gs":
            names = [item for item in operands if item.kind == "name"]
            name = decode_pdf_name(names[-1].value) if names else None
            if ext_gstates is not None and name in ext_gstates:
                # A resolved dictionary updates only explicitly present keys.
                # In particular, /ca and /CA do not reset the current pen.
                graphics_state = replace(graphics_state, ext_gstate=name,
                                         **ext_gstates[name])
                operands.clear()
                continue
            # ExtGState dictionaries may replace any stroke parameter.  The
            # parser intentionally does not guess which keys are present
            # because resource resolution belongs to document traversal.  A
            # later explicit operator makes that individual value known again.
            # ExtGState 字典可能替换任意描边参数。解析器故意不猜测其中含哪些键(资源解析
            # 属于文档遍历职责)，于是把描边参数重置为未知(None)，仅保留 CTM 与填充颜色状态；
            # 之后若有显式运算符会重新确定对应值。
            graphics_state = GraphicsState(
                ctm=graphics_state.ctm,
                ext_gstate=decode_pdf_name(names[-1].value) if names else None,
                fill_color_space=graphics_state.fill_color_space,
                fill_pattern=graphics_state.fill_pattern,
                clip_path_ids=graphics_state.clip_path_ids,
            )
        elif operator == b"cs":  # 设置填充颜色空间(命名)并清空图案
            names = [item for item in operands if item.kind == "name"]
            graphics_state = replace(
                graphics_state,
                fill_color_space=decode_pdf_name(names[-1].value) if names else None,
                fill_pattern=None,
            )
        elif operator == b"scn":  # 设置填充颜色(可能是图案名)
            names = [item for item in operands if item.kind == "name"]
            graphics_state = replace(
                graphics_state,
                fill_pattern=decode_pdf_name(names[-1].value) if names else None,
            )
        elif operator in {b"g", b"rg", b"k"}:  # 直接设置填充颜色空间：灰度/RGB/CMYK
            graphics_state = replace(
                graphics_state,
                fill_color_space={
                    b"g": "DeviceGray",
                    b"rg": "DeviceRGB",
                    b"k": "DeviceCMYK",
                }[operator],
                fill_pattern=None,
            )
        elif operator == b"BT":  # 文本块开始
            text_start = operation_start
        elif operator == b"ET" and text_start is not None:  # 文本块结束，记录区间
            text_blocks.append((text_start, token.end))
            text_start = None
        elif operator in PATH_OPERATORS:  # 路径构造运算符
            path_start = operation_start if path_start is None else path_start  # 记录路径起点
            if path_ctm is None:
                path_ctm = graphics_state.ctm  # 首个路径命令时锁定 CTM
            elif graphics_state.ctm != path_ctm:
                path_ctm_consistent = False  # 构造期间 CTM 变化则标记不一致
            op = operator.decode("ascii")
            topology.append(op)
            pts = command_points(operator, values, graphics_state.ctm)  # 变换到当前坐标的点
            raw_pts = command_points(operator, values, Matrix())  # 原始(未变换)点
            path_points.extend(pts)
            commands.append(PathCommand(op, pts))
            raw_commands.append(PathCommand(op, raw_pts))
        elif operator in {b"W", b"W*"}:  # 裁剪运算符，暂存裁剪规则待下个绘制生效
            clip_rule = operator.decode("ascii")
        elif operator in PAINT_OPERATORS:  # 绘制运算符：结算当前路径
            if path_start is not None and path_points:
                if path_ctm is not None and graphics_state.ctm != path_ctm:
                    path_ctm_consistent = False
                # s/b/b* close the CURRENT subpath before painting. Preserve
                # original topology/byte addresses, but normalize this implicit
                # operation into the geometry consumed by SVG and DrawingML.
                # f/F/f* implicitly close fills only; S/B/B* must not acquire
                # an extra stroked edge. A trailing moveto closes only itself.
                if operator in {b"s", b"b", b"b*"} and commands[-1].operator not in {"h", "re"}:
                    commands.append(PathCommand("h", []))
                    raw_commands.append(PathCommand("h", []))
                paths.append(
                    ParsedPath(
                        stream_xref=stream_xref,
                        start=path_start,
                        end=token.end,
                        paint=operator.decode("ascii"),
                        topology=tuple(topology),
                        operations=len(topology),
                        lines=sum(4 if op == "re" else 1 if op == "l" else 0 for op in topology),  # 直线段计数
                        curves=sum(op in {"c", "v", "y"} for op in topology),  # 曲线段计数
                        contours=sum(op in {"m", "re"} for op in topology),  # 子路径计数
                        points=path_points.copy(),
                        commands=list(commands),
                        raw_content=data[path_start : token.end],  # 保存原始字节片段
                        raw_commands=list(raw_commands),
                        graphics_state=graphics_state,
                        path_ctm_consistent=path_ctm_consistent,
                        clip_rule=clip_rule,
                    )
                )
                if clip_rule:
                    graphics_state = replace(
                        graphics_state,
                        clip_path_ids=(*graphics_state.clip_path_ids, paths[-1].path_id),
                    )
            # 绘制后重置所有路径状态，为下一条路径做准备
            path_start, topology, path_points, commands = None, [], [], []
            raw_commands, path_ctm, path_ctm_consistent, clip_rule = [], None, True, None
        elif operator == b"Do":  # 绘制外部对象(XObject)，记录资源名与当前 CTM
            names = [item for item in operands if item.kind == "name"]
            if names:
                do_events.append(
                    DoEvent(
                        decode_pdf_name(names[-1].value),
                        graphics_state.ctm,
                        operation_start,
                        token.end,
                        graphics_state.clip_path_ids,
                    )
                )
        elif operator == b"sh":  # 着色(shading)填充，记录区间
            shadings.append((operation_start, token.end))
            names = [item for item in operands if item.kind == "name"]
            shading_paints.append(ShadingPaint(
                decode_pdf_name(names[-1].value) if names else "",
                operation_start, token.end, graphics_state,
            ))
        operands.clear()  # 消费完运算符后清空操作数

    # A common outlined-glyph encoding is a complex W/W* n clip immediately
    # followed by a simple covering fill.  Record the relationship only; never
    # classify it automatically.
    # 一种常见的字形轮廓编码：先用复杂的 W/W* n 裁剪，紧跟一个简单的覆盖填充。这里只
    # 记录二者的配对关系(companion)，绝不自动做语义分类。
    for index, path in enumerate(paths[:-1]):
        supply = paths[index + 1]  # 紧随其后的路径
        if path.paint != "n" or not path.clip_rule:  # 前者须是纯裁剪(n + W/W*)
            continue
        # Adjacency in the path list is not graphics-state adjacency. A Q or
        # another clip may occur between the two paints. Only an ACTIVE clip
        # can supply the effective geometry of the following fill.
        if path.path_id not in supply.graphics_state.clip_path_ids:
            continue
        # 后者须是简单单轮廓填充：填充/填充加描边、无曲线、恰一个轮廓、命令数很少
        if supply.drawing_type not in {"f", "fs"} or supply.curves or supply.contours != 1 or supply.operations > 5:
            continue
        if contained(local_bbox(path.points), local_bbox(supply.points), 0.05):  # 裁剪框被填充框包含
            path.companion_ids.append(supply.path_id)

    return StreamParse(paths, do_events, inline_images, text_blocks, shadings, shading_paints)


def local_bbox(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    # 计算点集在当前坐标下的轴对齐包围盒 (minx, miny, maxx, maxy)
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    return (min(xs), min(ys), max(xs), max(ys))


def contained(box: Iterable[float], region: Iterable[float], tolerance: float = 0.0) -> bool:
    # 判断包围盒 box 是否(在容差内)被 region 完全包含
    bb, rr = tuple(box), tuple(region)
    return bb[0] >= rr[0] - tolerance and bb[1] >= rr[1] - tolerance and bb[2] <= rr[2] + tolerance and bb[3] <= rr[3] + tolerance


def intersects(left: Iterable[float], right: Iterable[float]) -> bool:
    # 判断两个轴对齐包围盒是否相交(重叠)
    aa, bb = tuple(left), tuple(right)
    return aa[0] < bb[2] and bb[0] < aa[2] and aa[1] < bb[3] and bb[1] < aa[3]


def resource_references(document: fitz.Document, owner_xref: int, category: str) -> dict[str, int]:
    # 读取某对象 Resources/<category>(如 XObject) 字典，返回 资源名 -> 对象号 的映射
    kind, value = document.xref_get_key(owner_xref, f"Resources/{category}")
    if kind == "xref":  # 若资源字典是间接引用，取回其对象源文本
        value = document.xref_object(int(value.split()[0]), compressed=True)
        kind = "dict"
    if kind != "dict":
        return {}
    encoded = value.encode("latin-1", errors="replace")
    # 用正则从字典文本中提取所有 "/名字 号 0 R" 间接引用
    return {decode_pdf_name(b"/" + match.group(1)): int(match.group(2)) for match in INDIRECT_ENTRY.finditer(encoded)}


def stroke_resources(document: fitz.Document, owner_xref: int) -> dict[str, dict]:
    """Resolve direct/indirect ExtGStates without discarding inherited pen fields."""
    kind, value = document.xref_get_key(owner_xref, 'Resources/ExtGState')
    if kind == 'xref':
        value = document.xref_object(int(value.split()[0]), compressed=True)
    elif kind != 'dict':
        return {}
    result = {}
    fields = {'LW': 'raw_line_width', 'LC': 'line_cap',
              'LJ': 'line_join', 'ML': 'miter_limit'}
    for raw_name in re.findall(rb'/([^\s/<>\[\]()]+)', value.encode('latin-1')):
        name = decode_pdf_name(b'/' + raw_name)
        prefix = 'Resources/ExtGState/' + name
        state_kind, state_value = document.xref_get_key(owner_xref, prefix)
        if state_kind not in ('dict', 'xref'):
            continue
        target = int(state_value.split()[0]) if state_kind == 'xref' else owner_xref
        field_prefix = '' if state_kind == 'xref' else prefix + '/'
        updates = {}
        for key, field_name in fields.items():
            field_kind, field_value = document.xref_get_key(target, field_prefix + key)
            if field_kind == 'null':
                continue
            updates[field_name] = (float(field_value) if field_kind in ('int', 'float') else None)
        dash_kind, dash_value = document.xref_get_key(target, field_prefix + 'D')
        if dash_kind != 'null':
            match = re.fullmatch(r'\[\s*\[([^\]]*)\]\s*([^\]]+)\]', dash_value)
            try:
                if not match:
                    raise ValueError('Malformed dash array')
                updates['dash_array'] = tuple(float(v) for v in match[1].split())
                updates['dash_phase'] = float(match[2])
            except ValueError:
                updates.update(dash_array=None, dash_phase=None)
        result[name] = updates
    return result


def form_matrix(document: fitz.Document, xref: int) -> Matrix:
    # 读取 Form XObject 的 /Matrix(局部到调用者的变换)，缺失或非法时返回单位矩阵
    kind, value = document.xref_get_key(xref, "Matrix")
    if kind != "array":
        return Matrix()
    values = [float(item) for item in re.findall(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?", value)]  # 解析六个数值
    return Matrix(*values[:6]) if len(values) >= 6 else Matrix()


def subtype(document: fitz.Document, xref: int) -> str:
    # 读取对象的 /Subtype(如 /Form、/Image)，非名称类型返回空串
    kind, value = document.xref_get_key(xref, "Subtype")
    return value if kind == "name" else ""


def page_matrix(page: fitz.Page) -> Matrix:
    # 取页面变换矩阵(PDF 用户空间 -> 页面坐标，含旋转/翻转)并转换为本模块 Matrix
    matrix = page.transformation_matrix
    return Matrix(matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f)


def bbox_from_points(points: list[tuple[float, float]], outer: Matrix) -> tuple[float, float, float, float]:
    # 把点集再乘以外层矩阵 outer(累积到页面坐标)，返回其轴对齐包围盒
    transformed = [outer.transform(x, y) for x, y in points]
    xs, ys = [point[0] for point in transformed], [point[1] for point in transformed]
    return (min(xs), min(ys), max(xs), max(ys))


def collect_inventory(document: fitz.Document) -> Inventory:
    # 遍历全文档，收集所有路径记录及其在各页的可见实例，构建清单(Inventory)
    records: dict[str, PathRecord] = {}
    parses: dict[int, StreamParse] = {}
    resource_owners: dict[int, set[int]] = defaultdict(set)
    shading_events: list[tuple[int, str | None, int | None]] = []
    clipped_shadings: list[dict[str, Any]] = []
    execution_order = 0

    def parsed(xref: int, owner: int) -> StreamParse:
        # 带缓存地解析某个内容流
        if xref not in parses:
            parses[xref] = parse_stream(document.xref_stream(xref), xref,
                                        ext_gstates=stroke_resources(document, owner))
        return parses[xref]

    def walk(stream_xref: int, owner_xref: int, outer: Matrix, page_index: int,
             active: tuple[int, ...], inherited_clips=(), form_bounds=()) -> None:
        nonlocal execution_order
        # 递归遍历内容流；outer 是累积到当前流的外层变换矩阵；active 防环与限深
        if stream_xref in active or len(active) > 24:
            return
        resource_owners[stream_xref].add(owner_xref)
        result = parsed(stream_xref, owner_xref)
        xobjects = resource_references(document, owner_xref, "XObject")
        events = ([(path.start, "path", path) for path in result.paths]
                  + [(event.start, "do", event) for event in result.do_events]
                  + [(event.start, "sh", event) for event in result.shading_paints])
        paths = {path.path_id: path for path in result.paths}
        for _, kind, event in sorted(events, key=lambda item: item[0]):
            execution_order += 1
            if kind == "path":
                path = event
                record = records.setdefault(path.path_id, PathRecord(path))
                record.instances.append(Instance(page_index, bbox_from_points(path.points, outer),
                                                 outer, execution_order))
                if path.graphics_state.fill_pattern and path.drawing_type in {"f", "fs"}:
                    shading_events.append((page_index, path.path_id, len(record.instances)-1))
                continue
            if kind == "sh":
                clipped_shadings.append({
                    "stream_xref": stream_xref, "owner_xref": owner_xref,
                    "paint": event, "outer": outer, "page": page_index,
                    "shading_event_index": sum(e[0] == page_index for e in shading_events),
                    "clips": (*inherited_clips, *((paths[key], outer)
                               for key in event.graphics_state.clip_path_ids)),
                    "form_bounds": form_bounds,
                })
                shading_events.append((page_index, None, None))
                continue
            child = xobjects.get(event.resource_name)
            if not child or subtype(document, child) != "/Form":  # 只递归 Form 子对象
                continue
            # A Form may own fonts/ExtGStates but no nested XObjects.
            child_owner = child if document.xref_get_key(child, 'Resources')[0] in ('dict', 'xref') else owner_xref
            # 子流的外层矩阵 = Form 自身 Matrix * (Do 调用处 CTM * 当前外层矩阵)
            child_outer = compose(form_matrix(document, child), compose(event.matrix, outer))
            bbox_kind, bbox_value = document.xref_get_key(child, "BBox")
            bounds = tuple(float(v) for v in re.findall(rb"[-+]?(?:\d*\.\d+|\d+)", bbox_value.encode())) if bbox_kind == "array" else ()
            walk(child, child_owner, child_outer, page_index, active + (stream_xref,),
                 (*inherited_clips, *((paths[key], outer) for key in event.clip_path_ids)),
                 (*form_bounds, (bounds, child_outer)) if len(bounds) == 4 else form_bounds)

    for page_index, page in enumerate(document):
        outer = page_matrix(page)  # 每页从页面变换矩阵起步
        for xref in page.get_contents():
            if document.xref_is_stream(xref):
                walk(xref, page.xref, outer, page_index, ())
    return Inventory(records, parses, dict(resource_owners), shading_events, clipped_shadings)


def collect_records(document: fitz.Document) -> dict[str, PathRecord]:
    # 便捷入口：只返回清单中的路径记录字典
    return collect_inventory(document).records


def svg_path(commands: list[PathCommand], outer: Matrix) -> str:
    """Convert parsed PDF path commands to page-coordinate SVG geometry.

    把解析出的 PDF 路径命令转换为页面坐标下的 SVG 路径几何字符串(d 属性)。
    注意 v/y 是三次贝塞尔的简写形式，这里统一展开为标准的 C(三点)命令。
    """

    parts: list[str] = []
    current: tuple[float, float] | None = None  # 当前点(用于展开 v 简写)
    subpath_start: tuple[float, float] | None = None

    def point(value: tuple[float, float]) -> tuple[float, float]:
        # 将命令点再乘外层矩阵，变换到页面坐标
        return outer.transform(*value)

    def fmt(value: float) -> str:
        # 数值格式化：保留至多 5 位小数并去除多余的 0 与小数点
        return f"{value:.5f}".rstrip("0").rstrip(".") or "0"

    for command in commands:
        op, values = command.operator, [point(item) for item in command.points]
        if op == "m" and values:  # moveto -> M
            current = values[-1]
            subpath_start = current
            parts.append(f"M {fmt(current[0])} {fmt(current[1])}")
        elif op == "l" and values:  # lineto -> L
            current = values[-1]
            parts.append(f"L {fmt(current[0])} {fmt(current[1])}")
        elif op == "c" and len(values) == 3:  # 三次贝塞尔(两控制点+终点) -> C
            parts.append("C " + " ".join(fmt(number) for item in values for number in item))
            current = values[-1]
        elif op == "v" and len(values) == 2 and current is not None:  # v 简写：首控制点取当前点
            values = [current, values[0], values[1]]
            parts.append("C " + " ".join(fmt(number) for item in values for number in item))
            current = values[-1]
        elif op == "y" and len(values) == 2:  # y 简写：末控制点与终点重合
            values = [values[0], values[1], values[1]]
            parts.append("C " + " ".join(fmt(number) for item in values for number in item))
            current = values[-1]
        elif op == "re" and len(values) == 4:  # 矩形 -> M + 三条 L + Z 闭合
            parts.append(f"M {fmt(values[0][0])} {fmt(values[0][1])}")
            parts.extend(f"L {fmt(item[0])} {fmt(item[1])}" for item in values[1:])
            parts.append("Z")
            current = values[0]
            subpath_start = current
        elif op == "h":  # closepath -> Z
            parts.append("Z")
            current = subpath_start
    return " ".join(parts)


def _merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    # 合并重叠/相邻的 [start, end) 字节区间(先排序去重再线性归并)
    merged: list[list[int]] = []
    for start, end in sorted(set(intervals)):
        if not merged or start > merged[-1][1]:  # 与上一个不重叠，新开一段
            merged.append([start, end])
        else:  # 与上一个重叠，扩展其右端
            merged[-1][1] = max(merged[-1][1], end)
    return [(start, end) for start, end in merged]


def _neutralize_path_paint(stream: bytearray, path: ParsedPath) -> None:
    """Replace only the final paint operator with an equal-length ``n``.

    A stable path interval may also contain graphics-state/style operators,
    including a ``q`` whose matching ``Q`` follows the paint operator. Removing
    the full interval would corrupt all later drawings. ``n`` ends the current
    path without painting; padding preserves every recorded byte offset.

    仅把路径末尾的绘制运算符替换为等长的 "n"(结束路径但不绘制)，并用空格补齐长度。
    因为路径区间内可能夹杂图形状态/样式运算符(甚至一个 q，其配对的 Q 在绘制运算符之后)，
    整段删除会破坏后续所有绘制；而等长替换能保持所有已记录的字节偏移不变。
    """

    segment = bytes(stream[path.start : path.end])
    operators = [  # 在该路径区间内找出所有绘制运算符 token
        token
        for token in iter_tokens(segment)
        if token.kind == "word" and token.value in PAINT_OPERATORS
    ]
    if not operators:
        raise PDFSyntaxError(f"path {path.path_id} has no paint operator")
    paint = operators[-1]  # 取最后一个绘制运算符
    if paint.value.decode("ascii") != path.paint:  # 校验与解析时记录的绘制运算符一致
        raise PDFSyntaxError(
            f"path {path.path_id} paint changed from {path.paint!r} to {paint.value!r}"
        )
    start = path.start + paint.start  # 换算回整流中的绝对偏移
    end = path.start + paint.end
    stream[start:end] = b"n" + b" " * (end - start - 1)  # 用 "n" + 空格填充，等长替换


def _image_do_ranges(document: fitz.Document, inventory: Inventory, stream_xref: int) -> list[tuple[int, int]]:
    # 找出某流中所有"绘制位图图像"的 Do 调用字节区间(用于 strip 时删除图像)
    result: list[tuple[int, int]] = []
    parse = inventory.parses[stream_xref]
    owners = inventory.resource_owners.get(stream_xref, set())
    for event in parse.do_events:
        resolved = {  # 在各归属者的资源里解析该资源名对应的对象号
            resource_references(document, owner, "XObject").get(event.resource_name)
            for owner in owners
        }
        resolved.discard(None)
        if resolved and all(subtype(document, int(xref)) == "/Image" for xref in resolved):  # 全部解析为图像
            result.append((event.start, event.end))
    return result


def remove_paths(document: fitz.Document, path_ids: set[str], strip_non_paths: bool = False) -> list[dict[str, Any]]:
    # 从文档中"移除"指定路径(把其绘制中性化)，可选连同文本/图像/着色等非路径内容一并剥离
    inventory = collect_inventory(document)
    by_stream: dict[int, list[ParsedPath]] = defaultdict(list)  # 按内容流分组待移除路径
    removed: list[dict[str, Any]] = []
    for path_id in path_ids:
        record = inventory.records.get(path_id)
        if record:
            by_stream[record.path.stream_xref].append(record.path)

    stream_ids = set(by_stream)
    if strip_non_paths:  # 剥离模式下需处理所有已解析的流
        stream_ids.update(inventory.parses)

    for xref in stream_ids:
        paths = by_stream.get(xref, [])
        intervals: list[tuple[int, int]] = []
        if strip_non_paths:  # 收集要整段删除的非路径区间
            parsed = inventory.parses[xref]
            intervals.extend(parsed.inline_images)
            intervals.extend(parsed.text_blocks)
            intervals.extend(parsed.shadings)
            intervals.extend(_image_do_ranges(document, inventory, xref))
        original = document.xref_stream(xref)
        neutralized = bytearray(original)
        for path in paths:
            _neutralize_path_paint(neutralized, path)  # 逐条把路径绘制中性化为 n
        pieces: list[bytes] = []
        cursor = 0
        for start, end in _merge_intervals(intervals):  # 按合并后的区间切掉非路径内容
            pieces.extend((bytes(neutralized[cursor:start]), b"\n"))
            cursor = end
        pieces.append(bytes(neutralized[cursor:]))
        document.update_stream(xref, b"".join(pieces), compress=True)  # 写回改写后的流
        for path in paths:
            removed.append(  # 记录被移除路径的元信息与原始内容(base64)
                {
                    "path_id": path.path_id,
                    "stream_xref": xref,
                    "start": path.start,
                    "end": path.end,
                    "paint": path.paint,
                    "drawing_type": path.drawing_type,
                    "raw_content_base64": base64.b64encode(path.raw_content).decode("ascii"),
                }
            )
    return removed


def _drop_page_extras(document: fitz.Document) -> None:
    # 删除每页的注释(annotation)、链接(link)与表单控件(widget)
    for page in document:
        annot = page.first_annot
        while annot is not None:  # 遍历删除注释链表
            next_annot = annot.next
            page.delete_annot(annot)
            annot = next_annot
        for link in list(page.get_links()):
            try:
                page.delete_link(link)
            except Exception:
                pass
        for widget in list(page.widgets() or []):
            try:
                page.delete_widget(widget)
            except Exception:
                pass


def save_rewritten(
    source: Path,
    output: Path,
    remove_path_ids: set[str],
    *,
    strip_non_paths: bool = False,
) -> list[dict[str, Any]]:
    # 顶层入口：打开源 PDF，移除指定路径(可选剥离非路径内容)，另存为输出 PDF，返回移除记录
    document = fitz.open(source)
    try:
        removed = remove_paths(document, remove_path_ids, strip_non_paths=strip_non_paths)
        if strip_non_paths:
            _drop_page_extras(document)  # 剥离模式还清除注释/链接/控件
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            output.unlink()
        document.save(output, garbage=4, deflate=True)  # garbage=4 做最强垃圾回收，deflate 压缩
        return removed
    finally:
        document.close()
