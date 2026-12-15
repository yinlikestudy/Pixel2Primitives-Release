"""Experiment-local PDF dash-array to DrawingML ``a:custDash`` mapping.

中文模块概述：
本模块把 PDF 描边的“虚线数组”(dash array) 映射为 OOXML/DrawingML 的
自定义虚线元素 ``a:custDash``，从而在生成的 PPTX 里还原虚线节奏。

图形学/格式背景：
- PDF 虚线由一个数组 [d0 g0 d1 g1 ...] 加一个相位(phase/dash phase) 定义：
  数组元素交替表示“实线段长 dash”与“空白段长 gap”，单位是用户空间长度(pt)。
  若数组元素个数为奇数，按 PDF 规范需把数组复制一遍再配对成偶数(dash,gap)。
- DrawingML 的 ``a:custDash`` 由若干 ``a:ds`` 组成，每个 ds 有 d(实线)与 sp(空白)
  两个属性；它们以“相对线宽的百分比、单位为千分之一百分点”表达
  （取值 1..100000 对应 0.001%~100%），即长度需先除以线宽归一化再乘以 100000。
- DrawingML 不支持虚线相位，故非零 phase 会被丢弃并记录告警。
- 线帽(line cap)：PDF 用 0/1/2 表示 平头/圆头/方头，映射为 DrawingML 的
  flat/rnd/sq。

主要流程：解析 PDF dash -> 按线宽归一化并编码为 custDash 的 ds 列表 ->
直接改写 PPTX(zip) 内 slide XML 中对应形状的 ``a:ln`` 描边节点。
"""

from __future__ import annotations

import math
import re
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

from lxml import etree


# DrawingML 与 PresentationML 命名空间前缀，供 XPath 查询使用。
NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
}
SLIDE_XML = "ppt/slides/slide1.xml"  # 目标幻灯片 XML 在 PPTX(zip) 内的路径
NUMBER_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")  # 数字字面量
DASH_RE = re.compile(r"^\s*\[\s*(.*?)\s*\]\s*(.*?)\s*$")  # 匹配 "[数组] 相位" 形式
EPSILON = 1e-9


def parse_pdf_dash(value: Any) -> dict[str, Any]:
    """解析 PDF 虚线设置字符串（形如 "[3 2] 0"），返回结构化结果。

    返回字典中：
    - ok/error：是否解析成功及失败原因（syntax/phase/non_finite/invalid_array）。
    - array：原始 dash 数组（实线/空白交替，单位 pt）。
    - phase：虚线相位。
    - canonical_even_array：规范化后的偶数长度数组（奇数长度时复制一遍配对）。
    - odd_array_expanded：原数组是否为奇数长度（因而被复制）。
    """
    raw = str(value or "").strip()
    match = DASH_RE.match(raw)
    if not match:
        return {"raw": raw, "ok": False, "error": "syntax", "array": []}
    array_text, phase_text = match.groups()
    array = [float(token) for token in NUMBER_RE.findall(array_text)]
    phase_tokens = NUMBER_RE.findall(phase_text)
    if len(phase_tokens) != 1:  # 相位必须恰好一个数值
        return {"raw": raw, "ok": False, "error": "phase", "array": array}
    phase = float(phase_tokens[0])
    if not all(math.isfinite(number) for number in [*array, phase]):  # 排除 inf/nan
        return {"raw": raw, "ok": False, "error": "non_finite", "array": array}
    # 数组不得含负数，且至少有一个正长度（否则等价于无虚线）。
    if any(number < 0 for number in array) or (array and max(array) <= EPSILON):
        return {"raw": raw, "ok": False, "error": "invalid_array", "array": array}
    # 奇数长度数组复制一遍，凑成偶数以便成对拆成 (dash, gap)。
    canonical = array * 2 if len(array) % 2 else list(array)
    return {
        "raw": raw,
        "ok": True,
        "error": None,
        "array": array,
        "phase": phase,
        "canonical_even_array": canonical,
        "odd_array_expanded": bool(len(array) % 2),
    }


def _cap(value: Any) -> tuple[str, list[str]]:
    """把 PDF 线帽编号映射为 DrawingML 线帽名，返回 (cap, warnings)。

    PDF：0=平头(butt) 1=圆头(round) 2=方头(square)；
    DrawingML：flat / rnd / sq。若传入多个不同值，取众数并附带告警。
    """
    values = value if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else [value]
    parsed: list[int] = []
    for item in values:
        try:
            parsed.append(int(item))
        except (TypeError, ValueError):
            pass
    if not parsed:  # 缺失线帽信息，默认平头
        return "flat", ["missing_line_cap_defaulted_to_flat"]
    # 多个不同线帽时无法精确表达，退化为众数并告警。
    warnings = ["mixed_pdf_line_caps_reduced_to_mode"] if len(set(parsed)) > 1 else []
    return {0: "flat", 1: "rnd", 2: "sq"}.get(Counter(parsed).most_common(1)[0][0], "flat"), warnings


def _dash_spec(obj: Mapping[str, Any]) -> dict[str, Any] | None:
    """从场景对象构造 custDash 规格；无有效虚线时返回 None。

    关键换算：DrawingML 的 ds 长度以相对线宽的比例表示，故先用
    dash 数组各元素除以线宽 width 归一化，再乘以 100000 编码为整数。
    """
    canonical = obj.get("canonical_style", {})
    source = canonical.get("source_style", {})
    parsed = parse_pdf_dash(source.get("dashes"))
    if not parsed.get("ok") or not parsed.get("array"):
        return None
    style = obj.get("style", {})
    # 连接线(connector)的线宽在顶层，其它对象在 line 子字典里。
    width = (
        float(style.get("width_pt", 0.0) or 0.0)
        if obj.get("type") == "connector"
        else float(style.get("line", {}).get("width_pt", 0.0) or 0.0)
    )
    if width <= EPSILON:  # 线宽为零无法归一化
        return None
    ratios = [float(value) / width for value in parsed["canonical_even_array"]]  # 归一化为相对线宽比例
    encoded = [max(1, int(round(value * 100_000))) for value in ratios]  # 编码为千分之一百分点(至少 1)
    cap, warnings = _cap(
        canonical.get("stroke", {}).get("line_cap", source.get("line_cap"))
    )
    if abs(float(parsed["phase"])) > EPSILON:  # DrawingML 不支持相位
        warnings.append("phase_dropped_by_drawingml")
    if parsed.get("odd_array_expanded"):
        warnings.append("odd_pdf_array_duplicated_before_pairing")
    return {
        "width_pt": width,
        "cap": cap,
        # 把编码后的数组成对拆成 (d=实线, sp=空白) 的 ds 列表。
        "stops": [
            {"d": str(encoded[index]), "sp": str(encoded[index + 1])}
            for index in range(0, len(encoded), 2)
        ],
        "warnings": warnings,
        "source": parsed,
    }


def _shape_map(root: etree._Element) -> dict[str, etree._Element]:
    """建立 形状名(name) -> 形状元素 的映射，覆盖普通形状与连接线。"""
    result: dict[str, etree._Element] = {}
    # p:sp 为普通形状，p:cxnSp 为连接线形状。
    for shape in root.xpath(".//p:sp | .//p:cxnSp", namespaces=NS):
        nodes = shape.xpath("./p:nvSpPr/p:cNvPr | ./p:nvCxnSpPr/p:cNvPr", namespaces=NS)
        if nodes:
            result[str(nodes[0].get("name", ""))] = shape  # 以非可视属性中的 name 作键
    return result


def _scene_objects(scene: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return every renderable object, including PowerPoint group children.

    Grouped exact arrows place the shaft in ``components[].objects``.  Dash
    injection happens after rendering, so limiting the lookup to top-level
    objects silently lost the shaft's PDF dash pattern.

    中文说明：返回场景中所有可渲染对象，包括 PowerPoint 分组的子对象。
    分组箭头会把箭杆放在 ``components[].objects`` 里；虚线注入发生在渲染之后，
    若只看顶层对象就会漏掉箭杆的虚线。这里用广度优先展开所有嵌套 components。
    """

    objects: list[Mapping[str, Any]] = list(scene.get("objects", []))
    pending = list(scene.get("components", []))
    while pending:  # BFS 逐层展开分组，收集其中的 objects
        component = pending.pop(0)
        objects.extend(component.get("objects", []))
        pending.extend(component.get("components", []))
    return objects


def inject_custom_dashes(
    source_pptx: Path, output_pptx: Path, scene: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """把场景中各对象的虚线规格写入 PPTX 的 slide XML，输出新 PPTX。

    做法：以对象 id 为键收集 custDash 规格，逐个复制 zip 条目；
    仅对 slide1.xml 做 XML 改写——按形状名定位 ``a:ln``，清除已有虚线节点，
    设置线帽并插入新的 ``a:custDash``。返回每个对象的处理记录（含状态）。
    """
    # 收集所有有有效虚线规格的对象，键为其 id。
    specs = {
        str(obj["id"]): spec
        for obj in _scene_objects(scene)
        if (spec := _dash_spec(obj)) is not None
    }
    records: list[dict[str, Any]] = []
    with zipfile.ZipFile(source_pptx) as source, zipfile.ZipFile(output_pptx, "w") as output:
        for info in source.infolist():  # 逐条复制 zip 内文件
            data = source.read(info.filename)
            if info.filename == SLIDE_XML and specs:  # 仅改写目标幻灯片 XML
                root = etree.fromstring(data, etree.XMLParser(remove_blank_text=False))
                shapes = _shape_map(root)
                for object_id, spec in specs.items():
                    shape = shapes.get(object_id)
                    if shape is None:  # 找不到对应形状
                        records.append({"id": object_id, "status": "missing_shape"})
                        continue
                    lines = shape.xpath("./p:spPr/a:ln", namespaces=NS)
                    if len(lines) != 1:  # 描边节点必须唯一
                        records.append({"id": object_id, "status": "outline_count", "count": len(lines)})
                        continue
                    line = lines[0]
                    # 移除已有的预设/自定义虚线节点，避免冲突。
                    for node in line.xpath("./a:prstDash | ./a:custDash", namespaces=NS):
                        line.remove(node)
                    line.set("cap", spec["cap"])  # 设置线帽
                    custom = etree.Element(f"{{{NS['a']}}}custDash")
                    for stop in spec["stops"]:  # 逐段追加 a:ds(d=实线, sp=空白)
                        node = etree.SubElement(custom, f"{{{NS['a']}}}ds")
                        node.set("d", stop["d"])
                        node.set("sp", stop["sp"])
                    # 依据 OOXML 元素顺序，custDash 必须排在填充类节点之后。
                    insert_at = 0
                    for index, node in enumerate(list(line)):
                        if etree.QName(node).localname in {"noFill", "solidFill", "gradFill", "pattFill"}:
                            insert_at = index + 1
                    line.insert(insert_at, custom)
                    records.append({"id": object_id, "status": "written", **spec})
                # 序列化改写后的 XML（保留 XML 声明、独立文档标记）。
                data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            output.writestr(info, data)
    return records
