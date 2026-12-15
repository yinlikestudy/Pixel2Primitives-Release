"""Hard structural gates for Scene JSON and generated PPTX packages.

中文模块概述：
本模块是“基于图形学的 PDF→PPTX 转换”管线的“结构硬门禁”层，负责生成审计产物
（audit）作为对比证据，判定 Scene JSON 与最终生成的 PPTX 包在结构上是否严格对应。
核心能力：
  1. 展平 Scene 的对象树（含物理分组/PowerPoint group）与 PPTX slide XML 的业务节点树；
  2. 建立两侧“对象对应关系”（object correspondence）：按稳定 ID 比对，检测重复/缺失/
     多余/类型不符/分组路径不符；
  3. 校验 Scene 自身完整性：ID 唯一非空、类型受支持、bbox（包围盒）为有限且未反向、
     画布尺寸合法；
  4. 直接解析 PPTX 的 zip 包与 slide XML/关系文件，检查页数、幻灯片尺寸、媒体嵌入、
     图片关系自包含性、分组 extent、自定义虚线、图片裁剪、文本框自动适配策略等；
  5. audit_candidate 汇总以上所有比对为一份候选审计报告（candidate-audit）。
单位约定：PPTX 内部使用 EMU（1 英寸 = 914400 EMU，1 英寸 = 72 点），本模块在尺寸
换算时用到 EMU->点 的转换。
"""

from __future__ import annotations

import math
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from lxml import etree
from pptx import Presentation

from ..utils import powerpoint_compatible_slide_size


# OOXML 命名空间前缀映射：a=DrawingML，p=PresentationML，r=officeDocument 关系
NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
# 包级关系（.rels 文件）所用的命名空间
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
# PPTX slide 中被视为“业务对象”的标签集合：形状、连接符、图片、组、图形框、内容部件
PPTX_BUSINESS_TAGS = {"sp", "cxnSp", "pic", "grpSp", "graphicFrame", "contentPart"}


def _all_objects(scene: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    # 广度优先遍历 Scene 的全部叶子对象（objects），递归下钻到所有 components 组件。
    # 注意：只产出 objects（可渲染对象），组件本身不作为对象产出。
    yield from scene.get("objects", [])
    pending = list(scene.get("components", []))
    while pending:
        component = pending.pop(0)
        yield from component.get("objects", [])
        pending.extend(component.get("components", []))  # 组件的子组件继续入队


def _scene_business_objects(scene: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten renderable Scene objects and physical groups with their ancestry.

    中文说明：把 Scene 展平为“业务对象”记录列表，每条含 id、type、以及 group_path
    （其所在物理分组的祖先路径）。只有标记了 powerpoint_group=True 的组件才会作为一个
    type="group" 的业务对象出现，并把自身 id 追加进子对象的 group_path——这与 PPTX 里
    grpSp 物理分组一一对应，用于后续 group 归属比对。
    """

    records: list[dict[str, Any]] = []

    def add_object(item: Mapping[str, Any], group_path: tuple[str, ...]) -> None:
        # 记录一个叶子对象及其当前分组路径
        records.append(
            {
                "id": str(item.get("id", "")),
                "type": str(item.get("type", "")),
                "group_path": list(group_path),
            }
        )

    def add_component(
        component: Mapping[str, Any], group_path: tuple[str, ...]
    ) -> None:
        child_path = group_path
        # 仅当组件是 PowerPoint 物理分组时，它才产生一个 group 业务对象并加深路径
        if bool(component.get("powerpoint_group", False)):
            group_id = str(component.get("id", ""))
            records.append(
                {"id": group_id, "type": "group", "group_path": list(group_path)}
            )
            child_path = (*group_path, group_id)  # 子节点的祖先路径追加本组 id
        for item in component.get("objects", []):
            if isinstance(item, Mapping):
                add_object(item, child_path)
        for child in component.get("components", []):
            if isinstance(child, Mapping):
                add_component(child, child_path)  # 递归处理子组件

    # 顶层直接对象的分组路径为空元组（不在任何物理分组中）
    for item in scene.get("objects", []):
        if isinstance(item, Mapping):
            add_object(item, ())
    for component in scene.get("components", []):
        if isinstance(component, Mapping):
            add_component(component, ())
    return records


def _pptx_shape_type(element: etree._Element) -> str:
    # 根据 slide XML 节点判定其“对象类型”，以便与 Scene 的 type 对齐比对。
    local_name = etree.QName(element).localname  # 去命名空间后的标签名
    if local_name == "cxnSp":
        return "connector"  # 连接符
    if local_name == "pic":
        return "image"  # 图片
    if local_name == "grpSp":
        return "group"  # 物理分组
    if local_name != "sp":
        return f"unsupported:{local_name}"  # 其余非 sp 标签一律标为不支持
    # sp 需进一步细分：文本框 / 自由形状 / 预置形状
    text_box = element.xpath(
        "./p:nvSpPr/p:cNvSpPr[@txBox='1' or @txBox='true']", namespaces=NS
    )
    if text_box:
        return "text"  # txBox 属性为真 => 文本框
    if element.xpath("./p:spPr/a:custGeom", namespaces=NS):
        return "freeform"  # 自定义几何 => 自由形状
    if element.xpath("./p:spPr/a:prstGeom", namespaces=NS):
        return "preset_shape"  # 预置几何 => 预置形状
    return "unsupported:shape_geometry"  # sp 但无可识别几何


def _pptx_business_objects(
    root: etree._Element,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Recursively enumerate slide business nodes, excluding spTree scaffolding.

    中文说明：递归枚举 slide XML 中的“业务节点”，跳过 spTree 容器自身的脚手架
    （nvGrpSpPr/grpSpPr/extLst）。每个业务节点必须有且仅有一个直接 cNvPr（非可视属性），
    从中读取稳定 ID（name 属性，管线用作对象稳定标识）与数字 ID（id 属性）。
    返回 (records, errors)：records 为业务对象记录列表（含 id/type/group_path/xml_tag/
    cNvPr_id），errors 为发现的结构性问题（如 spTree 数量异常、cNvPr 数量异常、缺稳定名）。
    """

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    shape_trees = root.xpath("./p:cSld/p:spTree", namespaces=NS)
    if len(shape_trees) != 1:  # 一张 slide 必须恰好一个 spTree 根容器
        return records, [
            {
                "code": "invalid_slide_shape_tree",
                "message": f"expected one p:spTree, found {len(shape_trees)}",
            }
        ]

    def walk(container: etree._Element, group_path: tuple[str, ...]) -> None:
        for child_index, child in enumerate(container):
            local_name = etree.QName(child).localname
            # p:spTree and every p:grpSp contain their own non-visual group
            # properties.  Those cNvPr nodes describe container scaffolding,
            # not a Scene business object.
            # 中文：spTree 与每个 grpSp 都自带非可视分组属性节点，这些 cNvPr 描述的是
            # 容器脚手架而非业务对象，需跳过 nvGrpSpPr/grpSpPr/extLst。
            if local_name in {"nvGrpSpPr", "grpSpPr", "extLst"}:
                continue
            c_nv_pr = child.xpath("./*/p:cNvPr", namespaces=NS)  # 该节点的直接 cNvPr
            # 既不属于业务标签、又没有 cNvPr 的节点，视为无关内容跳过
            if local_name not in PPTX_BUSINESS_TAGS and not c_nv_pr:
                continue
            if len(c_nv_pr) != 1:  # 业务节点必须恰有一个 cNvPr，否则结构非法
                errors.append(
                    {
                        "code": "invalid_business_object_cnvpr",
                        "message": (
                            f"{local_name} at child {child_index} has "
                            f"{len(c_nv_pr)} direct cNvPr nodes"
                        ),
                    }
                )
                continue
            node = c_nv_pr[0]
            object_id = str(node.get("name", ""))  # name 作为稳定 ID
            numeric_id = str(node.get("id", ""))  # id 为 PPTX 内部数字 ID
            if not object_id:  # 缺稳定名无法与 Scene 对齐
                errors.append(
                    {
                        "code": "missing_business_object_stable_id",
                        "message": (
                            f"{local_name} cNvPr id={numeric_id or '?'} has no stable name"
                        ),
                    }
                )
            record = {
                "id": object_id,
                "type": _pptx_shape_type(child),
                "group_path": list(group_path),
                "xml_tag": local_name,
                "cNvPr_id": numeric_id,
            }
            records.append(record)
            if local_name == "grpSp":
                # 进入子分组：以稳定名（无名时用占位符）加深 group_path 后递归
                group_token = object_id or f"<unnamed-group:{numeric_id or child_index}>"
                walk(child, (*group_path, group_token))

    walk(shape_trees[0], ())  # 从 spTree 根开始，顶层路径为空
    return records, errors


def _object_correspondence(
    scene_records: Iterable[Mapping[str, Any]],
    pptx_records: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    # 建立 Scene 业务对象与 PPTX 业务对象之间的对应关系，逐项比对并汇总差异。
    # expected 来自 Scene，actual 来自 PPTX。
    expected = [dict(item) for item in scene_records]
    actual = [dict(item) for item in pptx_records]

    def grouped(records: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        # 按 id 分组，便于检测重复 ID（同一 id 出现多次）并按 id 取记录
        output: dict[str, list[dict[str, Any]]] = {}
        for item in records:
            output.setdefault(str(item.get("id", "")), []).append(dict(item))
        return output

    expected_by_id = grouped(expected)
    actual_by_id = grouped(actual)
    # 两侧各自的重复 ID（同一 id 对应多条记录，排除空 id）
    duplicate_scene_ids = sorted(
        object_id
        for object_id, records in expected_by_id.items()
        if object_id and len(records) > 1
    )
    duplicate_pptx_ids = sorted(
        object_id
        for object_id, records in actual_by_id.items()
        if object_id and len(records) > 1
    )
    expected_ids = {value for value in expected_by_id if value}
    actual_ids = {value for value in actual_by_id if value}
    missing_ids = sorted(expected_ids - actual_ids)  # Scene 有但 PPTX 缺
    extra_ids = sorted(actual_ids - expected_ids)    # PPTX 多出、Scene 没有
    type_mismatches: list[dict[str, Any]] = []
    group_mismatches: list[dict[str, Any]] = []
    # 仅对两侧都唯一存在的 id 做逐项类型/分组路径比对（重复的跳过，已单列为错误）
    for object_id in sorted(expected_ids & actual_ids):
        if len(expected_by_id[object_id]) != 1 or len(actual_by_id[object_id]) != 1:
            continue
        scene_item = expected_by_id[object_id][0]
        pptx_item = actual_by_id[object_id][0]
        if scene_item.get("type") != pptx_item.get("type"):  # 对象类型不一致
            type_mismatches.append(
                {
                    "id": object_id,
                    "scene_type": scene_item.get("type"),
                    "pptx_type": pptx_item.get("type"),
                }
            )
        # 物理分组归属路径不一致（同一对象在两侧的祖先分组不同）
        if list(scene_item.get("group_path", [])) != list(
            pptx_item.get("group_path", [])
        ):
            group_mismatches.append(
                {
                    "id": object_id,
                    "scene_group_path": list(scene_item.get("group_path", [])),
                    "pptx_group_path": list(pptx_item.get("group_path", [])),
                }
            )
    return {
        "format": "pdf2pptx-object-correspondence-v1",
        # 只要以上任一类差异非空，则对应关系判定为无效
        "valid": not any(
            (
                duplicate_scene_ids,
                duplicate_pptx_ids,
                missing_ids,
                extra_ids,
                type_mismatches,
                group_mismatches,
            )
        ),
        "scene_object_count": len(expected),
        "pptx_object_count": len(actual),
        "duplicate_scene_ids": duplicate_scene_ids,
        "duplicate_pptx_ids": duplicate_pptx_ids,
        "missing_ids": missing_ids,
        "extra_ids": extra_ids,
        "type_mismatches": type_mismatches,
        "group_membership_mismatches": group_mismatches,
        "scene_objects": expected,
        "pptx_objects": actual,
    }


def _expected_custom_dash_ids(scene: Mapping[str, Any]) -> list[str]:
    # 推导 Scene 中“预期应生成自定义虚线（custDash）OOXML”的对象 ID 列表。
    # 条件：源样式 dashes 能被解析为合法虚线数组，且线宽 > 0（宽度为 0 不描边则无虚线）。
    from ..recovery.dash_ooxml import parse_pdf_dash

    output: list[str] = []
    for item in _all_objects(scene):
        source_style = item.get("canonical_style", {}).get("source_style", {})
        parsed = parse_pdf_dash(source_style.get("dashes"))  # 解析 PDF 原始虚线定义
        if not parsed.get("ok") or not parsed.get("array"):
            continue  # 解析失败或虚线数组为空 => 不产生 custDash
        # connector 的线宽直接在 style 上；其他类型在 style.line 上
        line = item.get("style", {}) if item.get("type") == "connector" else item.get("style", {}).get("line", {})
        try:
            width = float(line.get("width_pt", 0.0) or 0.0)
        except (TypeError, ValueError):
            width = 0.0
        if width > 0:  # 仅当实际描边（宽度>0）才计入预期虚线
            output.append(str(item.get("id")))
    return output


def validate_scene(scene: Mapping[str, Any]) -> dict[str, Any]:
    # 校验 Scene JSON 自身的结构完整性（不涉及 PPTX）：
    #   ID 唯一且非空、业务对象类型受支持、每个对象的 bbox 合法、画布尺寸合法。
    # 返回带 valid/errors/warnings 及若干计数的审计字典。
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    objects = list(_all_objects(scene))  # 全部叶子可渲染对象
    business_objects = _scene_business_objects(scene)  # 展平后的业务对象（含 group）
    ids = [str(item.get("id", "")) for item in business_objects]
    # 重复 ID：同一非空 id 出现多于一次
    duplicates = sorted({value for value in ids if value and ids.count(value) > 1})
    if duplicates:
        errors.append({"code": "duplicate_object_ids", "message": f"duplicate Scene IDs: {duplicates}"})
    if any(not value for value in ids):  # 存在空 ID
        errors.append({"code": "missing_object_id", "message": "every Scene object needs a non-empty ID"})
    supported_types = {
        "preset_shape",
        "freeform",
        "connector",
        "text",
        "image",
        "group",
    }
    # 收集所有不在受支持集合内的业务对象类型
    invalid_types = sorted(
        {
            str(item.get("type", ""))
            for item in business_objects
            if str(item.get("type", "")) not in supported_types
        }
    )
    if invalid_types:
        errors.append(
            {
                "code": "unsupported_scene_object_type",
                "message": f"unsupported Scene business object types: {invalid_types}",
            }
        )
    # 逐个对象校验包围盒 bbox = [x0, y0, x1, y1]
    for item in objects:
        bbox = item.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:  # 必须是四元素列表
            errors.append({"code": "invalid_bbox", "message": f"{item.get('id')}: bbox must have four numbers"})
            continue
        try:
            values = [float(value) for value in bbox]
        except (TypeError, ValueError):  # 非数值
            errors.append({"code": "invalid_bbox", "message": f"{item.get('id')}: bbox is not numeric"})
            continue
        if not all(math.isfinite(value) for value in values):  # 含 inf/nan
            errors.append({"code": "invalid_bbox", "message": f"{item.get('id')}: bbox is non-finite"})
        if values[2] < values[0] or values[3] < values[1]:  # x1<x0 或 y1<y0 => 反向包围盒
            errors.append({"code": "invalid_bbox", "message": f"{item.get('id')}: bbox is reversed"})
    # 画布尺寸：slide_size_pt 必须是两个有限的正数（宽、高，单位点）
    canvas = scene.get("canvas", {})
    size = canvas.get("slide_size_pt")
    try:
        valid_canvas = (
            isinstance(size, list)
            and len(size) == 2
            and all(math.isfinite(float(value)) and float(value) > 0 for value in size)
        )
    except (TypeError, ValueError):
        valid_canvas = False
    if not valid_canvas:
        errors.append({"code": "invalid_canvas", "message": "canvas.slide_size_pt must be two positive numbers"})
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "object_count": len(objects),
        "component_count": len(scene.get("components", [])),
        "business_object_count": len(business_objects),
        # 物理分组（group 类型业务对象）数量
        "powerpoint_group_count": sum(
            item.get("type") == "group" for item in business_objects
        ),
    }


def inspect_pptx(pptx_path: Path, expected_size_pt: list[float] | None = None) -> dict[str, Any]:
    # 直接检查生成的 PPTX 包结构：
    #   1. 用 python-pptx 重开（验证包可被合法解析）并读出实际幻灯片尺寸/页数；
    #   2. 以 zipfile 打开做 CRC 校验、枚举媒体、解析 slide1.xml 业务对象与各类节点计数；
    #   3. 校验图片嵌入关系是否齐全、目标媒体是否存在、是否自包含（无外部引用）。
    # 参数 expected_size_pt：期望幻灯片尺寸（点），用于与实际尺寸比对（容差 0.02 点）。
    errors: list[dict[str, Any]] = []
    try:
        presentation = Presentation(pptx_path)
    except Exception as exc:  # python-pptx 无法重开 => 包严重损坏，直接返回失败
        return {
            "valid": False,
            "errors": [
                {
                    "code": "python_pptx_reopen_failed",
                    "message": f"python-pptx could not reopen the package: {type(exc).__name__}: {exc}",
                }
            ],
            "slide_size_pt": None,
            "slide_count": None,
            "media_count": 0,
            "media": [],
            "xml": {},
        }
    actual_size = [
        float(presentation.slide_width) / 914400.0 * 72.0,  # EMU / 914400(英寸) * 72(点/英寸)
        float(presentation.slide_height) / 914400.0 * 72.0,
    ]
    if len(presentation.slides) != 1:  # 必须恰好一页
        errors.append({"code": "slide_count", "message": f"expected one slide, got {len(presentation.slides)}"})
    # 尺寸比对：任一维度偏差超过 0.02 点即判为不匹配
    if expected_size_pt and any(abs(left - right) > 0.02 for left, right in zip(actual_size, expected_size_pt)):
        errors.append(
            {
                "code": "slide_size_mismatch",
                "message": f"PPTX size {actual_size} differs from Scene {expected_size_pt}",
            }
        )
    with zipfile.ZipFile(pptx_path) as archive:
        corrupt_member = archive.testzip()  # CRC 校验，返回首个损坏成员名
        if corrupt_member:
            errors.append(
                {
                    "code": "corrupt_pptx_member",
                    "message": f"CRC check failed for {corrupt_member}",
                }
            )
        names = set(archive.namelist())
        # 枚举内嵌媒体文件（ppt/media/ 下的非目录条目）
        media = sorted(name for name in names if name.startswith("ppt/media/") and not name.endswith("/"))
        slide_name = "ppt/slides/slide1.xml"
        if slide_name not in names:  # 缺少唯一幻灯片 XML
            errors.append({"code": "missing_slide_xml", "message": "ppt/slides/slide1.xml is missing"})
            xml_facts = {}
        else:
            root = etree.fromstring(archive.read(slide_name))
            # 枚举业务对象并合并其结构性错误
            business_objects, business_object_errors = _pptx_business_objects(root)
            errors.extend(business_object_errors)
            # 校验每个分组 grpSp 的 extent/chExt 尺寸：必须四个值齐全且均为正
            groups = root.xpath(".//p:grpSp", namespaces=NS)
            bad_groups = []
            for index, group in enumerate(groups):
                values = group.xpath(
                    "./p:grpSpPr/a:xfrm/a:ext/@cx | ./p:grpSpPr/a:xfrm/a:ext/@cy | "
                    "./p:grpSpPr/a:xfrm/a:chExt/@cx | ./p:grpSpPr/a:xfrm/a:chExt/@cy",
                    namespaces=NS,
                )
                if len(values) != 4 or any(int(value) <= 0 for value in values):
                    bad_groups.append(index)  # 尺寸缺失或非正 => 非法分组
            if bad_groups:
                errors.append({"code": "invalid_group_extent", "message": f"group extents are invalid: {bad_groups}"})
            # xml_facts：对 slide 中各类关键节点做计数，作为对比证据供上层核对
            xml_facts = {
                "shape_count": len(root.xpath(".//p:sp", namespaces=NS)),
                "connector_count": len(root.xpath(".//p:cxnSp", namespaces=NS)),
                "picture_count": len(root.xpath(".//p:pic", namespaces=NS)),
                "group_count": len(groups),
                "business_object_count": len(business_objects),
                "business_objects": business_objects,
                "custom_dash_count": len(root.xpath(".//a:custDash", namespaces=NS)),  # 自定义虚线节点数
                "src_rect_count": len(root.xpath(".//a:srcRect", namespaces=NS)),  # 图片裁剪节点数
                "right_arrow_count": len(root.xpath(".//a:prstGeom[@prst='rightArrow']", namespaces=NS)),
                "head_end_count": len(root.xpath(".//a:headEnd", namespaces=NS)),  # 箭头首端
                "tail_end_count": len(root.xpath(".//a:tailEnd", namespaces=NS)),  # 箭头尾端
                "text_box_count": len(  # 文本框总数（cNvSpPr 带 txBox='1'）
                    root.xpath(
                        ".//p:sp[p:nvSpPr/p:cNvSpPr[@txBox='1']]",
                        namespaces=NS,
                    )
                ),
                "text_box_no_autofit_count": len(  # 设置 noAutofit（禁用自动适配，保持几何）的文本框数
                    root.xpath(
                        ".//p:sp[p:nvSpPr/p:cNvSpPr[@txBox='1']]//a:noAutofit",
                        namespaces=NS,
                    )
                ),
                "text_box_sp_autofit_count": len(  # 设置 spAutoFit（会改变形状几何，策略上应为 0）的文本框数
                    root.xpath(
                        ".//p:sp[p:nvSpPr/p:cNvSpPr[@txBox='1']]//a:spAutoFit",
                        namespaces=NS,
                    )
                ),
            }
            # ---- 校验图片嵌入关系的完整性与自包含性 ----
            relationship_name = "ppt/slides/_rels/slide1.xml.rels"
            embedded_id_list = list(root.xpath(".//a:blip/@r:embed", namespaces=NS))  # 所有引用的关系 ID
            embedded_ids = set(embedded_id_list)
            missing_relationships: list[str] = []  # 引用了但关系文件里找不到的 ID
            missing_media_targets: list[str] = []  # 关系指向的媒体文件不在包内
            external_image_relationships: list[str] = []  # 外部引用（破坏自包含）
            if embedded_ids:
                if relationship_name not in names:  # 有引用却无关系文件
                    missing_relationships.extend(sorted(embedded_ids))
                else:
                    relationships = etree.fromstring(archive.read(relationship_name))
                    by_id = {
                        str(node.get("Id")): node
                        for node in relationships.findall(f"{{{PACKAGE_REL_NS}}}Relationship")
                    }
                    for relationship_id in sorted(embedded_ids):
                        relationship = by_id.get(relationship_id)
                        if relationship is None:  # 关系 ID 未定义
                            missing_relationships.append(relationship_id)
                            continue
                        if relationship.get("TargetMode") == "External":  # 外部目标
                            external_image_relationships.append(relationship_id)
                            continue
                        # 把相对于 ppt/slides 的 Target 归一化为包内绝对路径
                        target = str(relationship.get("Target", ""))
                        normalized = (Path("ppt/slides") / target).as_posix()
                        normalized = str(Path(normalized))
                        if normalized.startswith("ppt/slides/../"):  # 处理 ../ 上跳 => ppt/
                            normalized = "ppt/" + normalized.removeprefix("ppt/slides/../")
                        if normalized not in names:  # 目标媒体缺失
                            missing_media_targets.append(f"{relationship_id}:{target}")
            if missing_relationships:
                errors.append(
                    {
                        "code": "missing_image_relationship",
                        "message": f"embedded image relationships are missing: {missing_relationships}",
                    }
                )
            if missing_media_targets:
                errors.append(
                    {
                        "code": "missing_embedded_media",
                        "message": f"image relationship targets are missing: {missing_media_targets}",
                    }
                )
            if external_image_relationships:
                errors.append(
                    {
                        "code": "external_image_relationship",
                        "message": f"PPTX is not self-contained: {external_image_relationships}",
                    }
                )
            xml_facts.update(  # 补充图片关系相关计数
                {
                    "embedded_image_count": len(embedded_id_list),
                    "embedded_image_relationship_count": len(embedded_ids),
                    "missing_image_relationship_count": len(missing_relationships),
                    "missing_media_target_count": len(missing_media_targets),
                    "external_image_relationship_count": len(external_image_relationships),
                }
            )
    return {
        "valid": not errors,
        "errors": errors,
        "slide_size_pt": actual_size,
        "slide_count": len(presentation.slides),
        "media_count": len(media),
        "media": media,
        "xml": xml_facts,
    }


def audit_candidate(
    scene: Mapping[str, Any],
    pptx_path: Path,
    *,
    dash_records: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    # 顶层审计入口：汇总 Scene 自检、PPTX 结构检查、以及两者的对象对应与各类计数比对，
    # 产出候选审计报告（candidate-audit-v1），作为重建质量的硬门禁与对比证据。
    # 参数 dash_records：可选的虚线写入记录（每条含 id/status），用于核对自定义虚线是否真正写入。
    scene_audit = validate_scene(scene)  # Scene 自身结构校验
    expected_size = scene.get("canvas", {}).get("slide_size_pt")
    expected_pptx_size = expected_size
    slide_size_scale = 1.0
    # 将 Scene 画布尺寸换算为 PowerPoint 可兼容尺寸（可能触发等比缩放，返回缩放系数）
    if isinstance(expected_size, list) and len(expected_size) == 2:
        try:
            expected_pptx_size, slide_size_scale = powerpoint_compatible_slide_size(
                float(expected_size[0]), float(expected_size[1])
            )
        except (TypeError, ValueError):
            pass  # 换算失败则沿用原始尺寸、缩放系数保持 1.0
    pptx_audit = inspect_pptx(pptx_path, expected_size_pt=expected_pptx_size)  # PPTX 包结构检查
    pptx_audit["requested_slide_size_pt"] = expected_size  # 记录请求的原始尺寸
    pptx_audit["powerpoint_size_scale"] = slide_size_scale  # 记录兼容性缩放系数
    errors = [*scene_audit["errors"], *pptx_audit["errors"]]  # 合并两侧错误
    # 建立 Scene 业务对象 与 PPTX 业务对象 的对应关系，随后逐类差异转成硬错误
    object_correspondence = _object_correspondence(
        _scene_business_objects(scene),
        pptx_audit.get("xml", {}).get("business_objects", []),
    )
    if object_correspondence["duplicate_scene_ids"]:  # Scene 侧重复 ID
        errors.append(
            {
                "code": "duplicate_scene_business_object_ids",
                "message": (
                    "Scene contains duplicate business object IDs: "
                    f"{object_correspondence['duplicate_scene_ids']}"
                ),
            }
        )
    if object_correspondence["duplicate_pptx_ids"]:  # PPTX 侧重复 ID
        errors.append(
            {
                "code": "duplicate_pptx_object_ids",
                "message": (
                    "PPTX contains duplicate stable object IDs: "
                    f"{object_correspondence['duplicate_pptx_ids']}"
                ),
            }
        )
    if object_correspondence["missing_ids"]:  # Scene 有但 PPTX 缺失的对象
        errors.append(
            {
                "code": "missing_scene_objects_in_pptx",
                "message": (
                    "Scene business objects are absent from PPTX: "
                    f"{object_correspondence['missing_ids']}"
                ),
            }
        )
    if object_correspondence["extra_ids"]:  # PPTX 多出、Scene 没有的对象
        errors.append(
            {
                "code": "unexpected_pptx_objects",
                "message": (
                    "PPTX contains business objects absent from Scene: "
                    f"{object_correspondence['extra_ids']}"
                ),
            }
        )
    if object_correspondence["type_mismatches"]:  # 同 ID 对象类型不一致
        errors.append(
            {
                "code": "scene_pptx_object_type_mismatch",
                "message": (
                    "Scene/PPTX object types differ: "
                    f"{object_correspondence['type_mismatches']}"
                ),
            }
        )
    if object_correspondence["group_membership_mismatches"]:  # 物理分组归属路径不一致
        errors.append(
            {
                "code": "scene_pptx_group_membership_mismatch",
                "message": (
                    "Scene/PPTX physical group paths differ: "
                    f"{object_correspondence['group_membership_mismatches']}"
                ),
            }
        )
    # 图片裁剪一致性：Scene 中带 crop 的图片数量应等于 PPTX 中 a:srcRect 节点数量
    expected_crops = sum(bool(item.get("crop")) for item in _all_objects(scene) if item.get("type") == "image")
    actual_crops = pptx_audit.get("xml", {}).get("src_rect_count", 0)
    if actual_crops != expected_crops:
        errors.append(
            {
                "code": "image_crop_ooxml_mismatch",
                "message": f"Scene has {expected_crops} cropped images but PPTX has {actual_crops} a:srcRect nodes",
            }
        )
    # 自定义虚线一致性：预期虚线 ID 数、实际 custDash 节点数、写入记录三者需一致
    materialized_dash_records = list(dash_records or ())
    expected_dash_ids = _expected_custom_dash_ids(scene)  # 预期应写虚线的对象 ID
    expected_dashes = len(expected_dash_ids)
    if dash_records is not None:
        # 提供了写入记录时：收集所有状态非 "written"（写入失败）的记录
        failed_dashes = [
            dict(item) for item in materialized_dash_records if item.get("status") != "written"
        ]
    else:
        failed_dashes = []
    actual_dashes = int(pptx_audit.get("xml", {}).get("custom_dash_count", 0))  # PPTX 实际虚线节点数
    written_ids = {str(item.get("id")) for item in materialized_dash_records if item.get("status") == "written"}
    # 预期应写却没有成功写入记录的 ID（仅在提供了记录时计算）
    missing_record_ids = sorted(set(expected_dash_ids) - written_ids) if dash_records is not None else []
    if failed_dashes or missing_record_ids or actual_dashes != expected_dashes:
        errors.append(
            {
                "code": "custom_dash_ooxml_mismatch",
                "message": (
                    f"Scene expects {expected_dashes} custom dash nodes, found {actual_dashes}; "
                    f"missing records: {missing_record_ids}; failed records: {[item.get('id') for item in failed_dashes]}"
                ),
            }
        )
    # 嵌入图片数量一致性：Scene 图片对象数应等于 PPTX 嵌入图片引用数
    expected_images = sum(item.get("type") == "image" for item in _all_objects(scene))
    embedded_images = int(pptx_audit.get("xml", {}).get("embedded_image_count", 0))
    if expected_images != embedded_images:
        errors.append(
            {
                "code": "embedded_image_count_mismatch",
                "message": f"Scene has {expected_images} image objects but PPTX has {embedded_images} embedded image references",
            }
        )
    # 文本框几何策略一致性：文本框数需等于 Scene 文本对象数，且每个都必须为 noAutofit、
    # 不得出现 spAutoFit（后者会改变形状几何，违反“保持几何不变”的策略）。
    expected_text = sum(item.get("type") == "text" for item in _all_objects(scene))
    actual_text = int(pptx_audit.get("xml", {}).get("text_box_count", 0))
    no_autofit_text = int(
        pptx_audit.get("xml", {}).get("text_box_no_autofit_count", 0)
    )
    geometry_mutating_text = int(
        pptx_audit.get("xml", {}).get("text_box_sp_autofit_count", 0)
    )
    if (
        actual_text != expected_text
        or no_autofit_text != expected_text
        or geometry_mutating_text  # 只要出现任一 spAutoFit 即违规
    ):
        errors.append(
            {
                "code": "text_box_geometry_policy_mismatch",
                "message": (
                    f"Scene has {expected_text} native text objects; PPTX has {actual_text} "
                    f"textboxes, {no_autofit_text} with noAutofit, and "
                    f"{geometry_mutating_text} with spAutoFit"
                ),
            }
        )
    return {  # 汇总候选审计报告：valid 为真表示全部硬门禁通过
        "format": "pdf2pptx-candidate-audit-v1",
        "valid": not errors,
        "errors": errors,
        "scene": scene_audit,
        "pptx": pptx_audit,
        "object_correspondence": object_correspondence,
        "expected_crop_count": expected_crops,
        "expected_custom_dash_count": expected_dashes,
        "expected_custom_dash_ids": expected_dash_ids,
        "dash_records": materialized_dash_records,
        "expected_image_count": expected_images,
        "expected_text_count": expected_text,
    }
