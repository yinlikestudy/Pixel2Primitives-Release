"""Read-only validation for completed extraction cases.

This module deliberately does not call extraction ``validate_case`` because
that operation rebuilds derived PDFs. It can therefore inspect ignored test
corpora without changing them.

中文模块概述：
本模块是“基于图形学的 PDF→PPTX 转换”管线在“重建前”的只读预检层（preflight）。
它接收一个已经完成抽取（extraction）的 case 目录，核对以下几类不变性契约：
  1. 不可变输入文件是否齐全、其 SHA256 摘要是否与各清单绑定一致（防止抽取产物被篡改）；
  2. 选区状态（selection_state）是否已完成、是否把 target 矢量元素正确划分为
     shape（形状）与 formula（公式）两个不相交且互补的集合；
  3. build_manifest / validation 等派生清单的 revision、划分、计数是否与选区一致；
  4. 输入及派生 PDF（input/shape_only/formula_only）的页数、加密、页面几何、
     图形状态（q/Q 栈平衡）等底层健康度。
关键设计：它“只读”——刻意不调用会重建派生 PDF 的 extraction.validate_case，
因此即使面对被 .gitignore 忽略的测试语料，也不会改动任何文件。
产出统一为带 ok/errors/warnings/facts 字段的字典，供上层重建流程做硬门禁判断。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import fitz

from ..contracts import LEGACY_PARTITION_CASE_FILES, RULE_CASE_FILES
from ..extraction.pdf_core import graphics_state_audit
from ..utils import read_json, sha256_file


# “软”校验错误前缀白名单：validation.json 里以这些字符串开头的错误被视为
# 可容忍的诊断（降级为 warning 而非硬错误），例如内容流实例计数、稳定元素
# 一对一映射、shape_only 未保留原生文本字符/可见位图块等历史遗留告警。
SOFT_VALIDATION_PREFIXES = (
    "content-stream target instance count ",
    "stable stream elements do not map one-to-one",
    "shape_only did not preserve source native_text_chars",
    "shape_only did not preserve source visible_image_blocks",
)


def _issue(code: str, message: str, **extra: Any) -> dict[str, Any]:
    # 构造统一的问题记录：code 为机器可读的错误码，message 为人类可读描述，
    # extra 为该问题附带的上下文字段（如缺失文件列表、期望/实际值等）。
    return {"code": code, "message": message, **extra}


def _rect(path: Path) -> tuple[int, list[float], bool, bool]:
    # 打开 PDF 并返回底层几何/健康度四元组：
    #   (页数, 第一页矩形 [x0,y0,x1,y1], 是否需要密码/加密, 是否为 PDF)。
    with fitz.open(path) as document:
        return (
            document.page_count,
            [float(value) for value in document[0].rect],  # 首页页面矩形（点为单位）
            bool(document.needs_pass),  # needs_pass 为真表示文档被加密
            bool(document.is_pdf),
        )


def _graphics_state(path: Path) -> dict[str, Any]:
    # 对 PDF 做图形状态审计（主要检查内容流中 q/Q 图形状态栈是否平衡、
    # tokenization 是否成功），返回审计结果字典。
    with fitz.open(path) as document:
        return graphics_state_audit(document)


def _element_index(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # 把 elements.json 的 elements 列表建成以 element_id 为键的索引字典，
    # 便于按 ID 快速查元素属性；跳过非字典或缺 element_id 的条目。
    return {
        str(item["element_id"]): item
        for item in payload.get("elements", [])
        if isinstance(item, dict) and item.get("element_id")
    }


def required_case_files(case_dir: Path) -> tuple[str, ...]:
    """Return the active immutable-input contract for a prepared case.

    中文说明：返回该 case 当前生效的“不可变输入文件契约”（必须存在的文件名元组）。
    通过读取 selection_state.json 的 mode 字段区分两种流程：
      - 若 mode == "all_vector_rule_reconstruction"（全矢量规则重建），返回 RULE_CASE_FILES；
      - 否则（传统 shape/formula 划分流程）返回 LEGACY_PARTITION_CASE_FILES。
    读取失败（文件缺失/JSON 损坏）时安全回退到 legacy 契约。
    """

    state_path = case_dir / "selection_state.json"
    if state_path.is_file():
        try:
            # 依据选区模式决定采用哪套输入契约
            if read_json(state_path).get("mode") == "all_vector_rule_reconstruction":
                return RULE_CASE_FILES
        except (OSError, ValueError):
            pass  # 无法读取/解析时静默回退到 legacy 契约
    return LEGACY_PARTITION_CASE_FILES


def case_file_hashes(case_dir: Path) -> dict[str, str]:
    """Return a complete digest map for the immutable extraction contract.

    中文说明：为当前契约要求的每个不可变文件计算 SHA256，返回 {文件名: 摘要} 映射。
    若有任一必需文件缺失则抛出 ValueError（无法给出完整摘要）。
    """

    required = required_case_files(case_dir)
    missing = [name for name in required if not (case_dir / name).is_file()]
    if missing:
        raise ValueError(f"missing required extraction files: {missing}")
    return {name: sha256_file(case_dir / name) for name in required}


def verify_case_file_hashes(
    case_dir: Path, expected: Any
) -> dict[str, Any]:
    """Verify every file in the active case contract.

    中文说明：校验 case 目录中每个契约文件的实际 SHA256 是否与传入的期望清单 expected 一致。
    参数：
      - case_dir：case 目录路径；
      - expected：期望的 {文件名: sha256} 映射（非字典时视为空）。
    检查三类问题并汇总到 errors：
      1. 期望清单的锚点集合与当前契约不一致（缺锚点/多锚点）；
      2. 契约要求的文件在磁盘上缺失；
      3. 同时存在于期望与实际的文件其摘要不匹配（说明抽取产物完成后被改动）。
    返回：包含 ok、errors、required_files、expected_sha256、actual_sha256 的字典。
    """

    expected_map = expected if isinstance(expected, dict) else {}
    required_names = required_case_files(case_dir)
    required = set(required_names)
    # 期望清单里缺少的契约锚点（应有而未在 expected 中列出）
    missing_anchors = sorted(required - set(map(str, expected_map)))
    # 期望清单里多出的锚点（expected 列了但不属于当前契约）
    extra_anchors = sorted(set(map(str, expected_map)) - required)
    # 契约要求但磁盘上确实缺失的文件
    missing_files = sorted(
        name for name in required_names if not (case_dir / name).is_file()
    )
    # 实际计算得到的摘要（仅对磁盘上真实存在的文件计算）
    actual = {
        name: sha256_file(case_dir / name)
        for name in required_names
        if (case_dir / name).is_file()
    }
    # 期望与实际都在、但摘要不一致的文件（内容被改动）
    mismatched = sorted(
        name
        for name in required_names
        if name in expected_map
        and name in actual
        and str(expected_map[name]) != actual[name]
    )
    errors: list[dict[str, Any]] = []
    if missing_anchors or extra_anchors:
        errors.append(
            _issue(
                "extraction_hash_manifest_incomplete",
                "input hash manifest does not match the active case contract",
                missing=missing_anchors,
                extra=extra_anchors,
            )
        )
    if missing_files:
        errors.append(
            _issue(
                "missing_case_files",
                f"missing required files: {missing_files}",
                files=missing_files,
            )
        )
    if mismatched:
        errors.append(
            _issue(
                "extraction_file_hash_mismatch",
                f"core extraction files changed after partition completion: {mismatched}",
                files=mismatched,
                expected={name: expected_map[name] for name in mismatched},
                actual={name: actual[name] for name in mismatched},
            )
        )
    return {
        "ok": not errors,  # 无任何错误才算通过
        "errors": errors,
        "required_files": list(required_names),
        "expected_sha256": {
            name: str(expected_map[name])
            for name in required_names
            if name in expected_map
        },
        "actual_sha256": actual,
    }


def _preflight_rule_case(
    case_dir: Path,
    *,
    document: dict[str, Any],
    elements_payload: dict[str, Any],
    state: dict[str, Any],
    build: dict[str, Any],
    validation: dict[str, Any],
) -> dict[str, Any]:
    """Validate automatic all-vector preparation without a semantic gate.

    中文说明：校验“全矢量规则重建”（all_vector_rule_reconstruction）模式下的自动准备结果。
    该模式不做 shape/formula 语义划分——所有 target 矢量路径都必须被选中，公式集合必须为空。
    参数（均为已解析好的 JSON 字典）：
      - case_dir：case 目录；document/elements_payload/state/build/validation：五份核心清单。
    逐项核对：元素 ID 无重复、选区覆盖全部 target、公式关闭、准备完成、
    源 PDF 摘要跨清单一致、revision 一致、build 矢量清单完整、validation 有效及计数匹配，
    并对 input.pdf 做几何/加密/图形状态审计。返回 preflight-v2 结果字典。
    """

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    elements_list = elements_payload.get("elements", [])
    elements = _element_index(elements_payload)
    # 从 elements 列表中收集所有合法的 element_id（用于重复检测）
    listed = [
        str(item.get("element_id"))
        for item in elements_list
        if isinstance(item, dict) and item.get("element_id")
    ]
    if len(listed) != len(set(listed)):  # 列表长度与去重后不等 => 存在重复 ID
        errors.append(_issue("duplicate_element_ids", "elements.json contains duplicate element IDs"))

    # target：所有被标记为 target=True 的元素 ID 集合（应重建的矢量路径全集）
    target = {key for key, item in elements.items() if item.get("target")}
    selected_values = list(map(str, state.get("shape_ids", [])))
    selected = set(selected_values)
    if len(selected_values) != len(selected):  # 选区内部有重复
        errors.append(_issue("duplicate_vector_ids", "selection_state.shape_ids contains duplicates"))
    if selected != target:  # 全矢量模式要求：选区必须恰好等于 target 全集
        errors.append(
            _issue(
                "incomplete_vector_inventory",
                "all target vector paths must be selected for rule reconstruction",
                missing=sorted(target - selected),  # 应选却漏选
                extra=sorted(selected - target),    # 多选了非 target
            )
        )
    if state.get("formula_confirmed_ids"):  # 全矢量模式下公式集合必须为空
        errors.append(_issue("formula_partition_enabled", "formula IDs must remain empty in all-vector mode"))
    if state.get("unreviewed_ids") or state.get("unresolved"):  # 仍有未审阅/未解决项 => 准备未完成
        errors.append(_issue("rule_preparation_incomplete", "automatic vector preparation is incomplete"))
    if state.get("status") != "complete":
        errors.append(_issue("rule_preparation_status", "selection_state.status must be complete"))

    # 源 PDF 摘要一致性：三份清单里绑定的 source_sha256 必须都等于 input.pdf 实际摘要
    source_hash = sha256_file(case_dir / "input.pdf")
    for owner, expected in (
        ("document.json", document.get("source_sha256")),
        ("selection_state.json", state.get("source_sha256")),
        ("build_manifest.json", build.get("source_sha256")),
    ):
        if expected != source_hash:
            errors.append(_issue("source_hash_mismatch", f"input.pdf SHA256 differs from {owner}"))

    # revision 一致性：build 与 validation 记录的 revision 必须与选区 revision 相同（防陈旧产物）
    revision = state.get("revision")
    if build.get("state_revision") != revision or validation.get("revision") != revision:
        errors.append(_issue("stale_case_revision", "prepared artifacts do not match selection revision"))
    if set(map(str, build.get("vector_element_ids", []))) != target:  # build 矢量清单须覆盖全部 target
        errors.append(_issue("stale_vector_build", "build manifest does not contain the full vector inventory"))
    if build.get("formula_partition") != "disabled":  # build 必须显式关闭公式划分
        errors.append(_issue("formula_partition_enabled", "build manifest must disable formula partitioning"))
    if validation.get("valid") is not True or validation.get("status") != "complete":
        errors.append(_issue("validation_not_valid", "rule preparation validation must be complete and valid"))

    # 对 input.pdf 做底层 PDF 健康检查（是否 PDF、是否加密、是否单页、图形状态审计）
    page_rect: list[float] = []
    graphics_state: dict[str, Any] = {}
    try:
        count, page_rect, encrypted, is_pdf = _rect(case_dir / "input.pdf")
        if not is_pdf:
            errors.append(_issue("not_pdf", "input.pdf is not a PDF"))
        if encrypted:
            errors.append(_issue("encrypted_pdf", "input.pdf is encrypted"))
        if count != 1:  # 管线要求恰好一页
            errors.append(_issue("page_count", f"input.pdf has {count} pages; exactly one is required"))
        if not encrypted:  # 未加密才能解析内容流做图形状态审计
            graphics_state = _graphics_state(case_dir / "input.pdf")
            if not graphics_state.get("ok"):
                # 源 PDF 图形状态异常仅告警（不阻断），重建仍会尝试
                warnings.append(
                    _issue(
                        "source_graphics_state_warning",
                        "source PDF graphics-state audit reported an anomaly; reconstruction will still be attempted",
                        audit=graphics_state,
                    )
                )
    except Exception as exc:  # 打不开/无法解析 => 记为不可读 PDF
        errors.append(_issue("unreadable_pdf", f"input.pdf: {type(exc).__name__}: {exc}"))

    # validation 记录的计数须与实际 target 数量一致（target 与 vector 都应等于 |target|）
    counts = validation.get("counts") or {}
    if counts.get("target") != len(target) or counts.get("vector") != len(target):
        errors.append(_issue("validation_counts_mismatch", "validation vector counts do not match inventory"))
    return {
        "format": "pdf2pptx-input-preflight-v2",
        "ok": not errors,
        "case": str(case_dir),
        "mode": "all_vector_rule_reconstruction",
        "errors": errors,
        "warnings": warnings,
        "facts": {  # facts：供上层记录/展示的事实性数据（非门禁）
            "required_files": list(RULE_CASE_FILES),
            "source_sha256": source_hash,
            "page_rects": {"input.pdf": page_rect},
            "graphics_state_audits": {"input.pdf": graphics_state},
            "target_element_count": len(target),
            "vector_element_count": len(selected),
            "formula_element_count": 0,
            "selection_revision": revision,
            "core_file_sha256": case_file_hashes(case_dir),
        },
    }


def preflight_case(case_dir: Path) -> dict[str, Any]:
    # 预检入口：对一个已完成抽取的 case 目录做全面的只读校验。
    # 流程：确认必需文件齐全 -> 解析五份核心 JSON -> 按 mode 分派到全矢量分支或
    # 传统 shape/formula 分支 -> 逐项校验选区划分、摘要、revision、计数、PDF 健康度。
    # 返回统一的 preflight 结果字典（ok/errors/warnings/facts）。
    case_dir = case_dir.resolve()
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    required = required_case_files(case_dir)
    # 第一道门禁：必需文件若缺失，直接返回失败（无法继续解析）
    missing = [name for name in required if not (case_dir / name).is_file()]
    if missing:
        errors.append(_issue("missing_case_files", f"missing required files: {missing}", files=missing))
        return {
            "format": "pdf2pptx-input-preflight-v1",
            "ok": False,
            "case": str(case_dir),
            "errors": errors,
            "warnings": warnings,
            "facts": {"required_files": list(required)},
        }

    # 解析五份核心清单；任一 JSON 损坏/不可读则以 invalid_case_json 失败返回
    try:
        document = read_json(case_dir / "document.json")
        elements_payload = read_json(case_dir / "elements.json")
        state = read_json(case_dir / "selection_state.json")
        build = read_json(case_dir / "build_manifest.json")
        validation = read_json(case_dir / "validation.json")
    except (ValueError, OSError) as exc:
        errors.append(_issue("invalid_case_json", str(exc)))
        return {
            "format": "pdf2pptx-input-preflight-v1",
            "ok": False,
            "case": str(case_dir),
            "errors": errors,
            "warnings": warnings,
            "facts": {"required_files": list(required)},
        }

    # 全矢量规则重建模式走独立分支（v2），不做 shape/formula 语义划分校验
    if state.get("mode") == "all_vector_rule_reconstruction":
        return _preflight_rule_case(
            case_dir,
            document=document,
            elements_payload=elements_payload,
            state=state,
            build=build,
            validation=validation,
        )

    # ---- 以下为传统 shape/formula 划分流程（legacy partition）的校验 ----
    # 选区状态基本完整性：必须已完成，且没有遗留未审阅/未解决元素
    if state.get("status") != "complete":
        errors.append(_issue("partition_not_complete", "selection_state.status must be complete"))
    if state.get("unreviewed_ids"):
        errors.append(_issue("unreviewed_elements", "selection state still has unreviewed elements"))
    if state.get("unresolved"):
        errors.append(_issue("unresolved_elements", "selection state still has unresolved elements"))

    elements_list = elements_payload.get("elements", [])
    elements = _element_index(elements_payload)
    listed_ids = [
        str(item.get("element_id"))
        for item in elements_list
        if isinstance(item, dict) and item.get("element_id")
    ]
    # 逐个扫描以定位重复的 element_id（相比 set 比较，可给出具体的重复 ID 列表）
    seen_element_ids: set[str] = set()
    duplicate_element_ids: set[str] = set()
    for element_id in listed_ids:
        if element_id in seen_element_ids:
            duplicate_element_ids.add(element_id)
        seen_element_ids.add(element_id)
    if duplicate_element_ids:
        errors.append(
            _issue(
                "duplicate_element_ids",
                f"elements.json contains duplicate element IDs: {sorted(duplicate_element_ids)}",
            )
        )
    # target：应重建的目标元素全集；shape/confirmed_formula：选区给出的两个子集
    target = {key for key, item in elements.items() if item.get("target")}
    shape_values = list(map(str, state.get("shape_ids", [])))
    confirmed_formula_values = list(map(str, state.get("formula_confirmed_ids", [])))
    shape = set(shape_values)
    confirmed_formula = set(confirmed_formula_values)
    if len(shape_values) != len(shape):  # shape 集合内部重复
        errors.append(_issue("duplicate_shape_ids", "selection_state.shape_ids contains duplicates"))
    if len(confirmed_formula_values) != len(confirmed_formula):  # 公式集合内部重复
        errors.append(
            _issue(
                "duplicate_formula_ids",
                "selection_state.formula_confirmed_ids contains duplicates",
            )
        )
    if not shape <= target:  # shape 必须是 target 的子集
        errors.append(_issue("unknown_shape_ids", f"shape IDs are outside target inventory: {sorted(shape - target)}"))
    if not confirmed_formula <= target:  # 公式也必须是 target 的子集
        errors.append(
            _issue("unknown_formula_ids", f"formula IDs are outside target inventory: {sorted(confirmed_formula - target)}")
        )
    # 由 shape 推导出的“隐含公式集合” = target 中未被选为 shape 的部分
    formula = target - shape
    if shape & confirmed_formula:  # shape 与公式集合不允许有交集
        errors.append(
            _issue(
                "partition_overlap",
                f"shape and confirmed formula IDs overlap: {sorted(shape & confirmed_formula)}",
            )
        )
    if shape | confirmed_formula != target:  # 两集合的并集必须恰好覆盖 target（构成一个划分）
        errors.append(_issue("invalid_partition", "shape and formula sets do not partition target elements"))
    if confirmed_formula != formula:  # 显式确认的公式集合必须恰等于 target 减 shape 的补集
        errors.append(
            _issue(
                "formula_confirmation_mismatch",
                "formula_confirmed_ids must equal the exact target complement of shape_ids",
                missing_formula_ids=sorted(formula - confirmed_formula),
                extra_formula_ids=sorted(confirmed_formula - formula),
            )
        )

    # 源 PDF 摘要绑定校验：三份清单都必须绑定且等于 input.pdf 实际摘要
    actual_source_hash = sha256_file(case_dir / "input.pdf")
    source_hash_fields = {
        "document.json": document.get("source_sha256"),
        "selection_state.json": state.get("source_sha256"),
        "build_manifest.json": build.get("source_sha256"),
    }
    for owner, expected in source_hash_fields.items():
        if not expected:  # 未绑定源摘要
            errors.append(
                _issue(
                    "source_hash_missing",
                    f"{owner} does not bind the source PDF SHA256",
                    owner=owner,
                )
            )
        elif expected != actual_source_hash:  # 绑定了但与实际不符
            errors.append(
                _issue(
                    "source_hash_mismatch",
                    f"input.pdf SHA256 differs from {owner}",
                    owner=owner,
                )
            )

    # revision 校验：必须是非负整数（且不能是布尔值），派生清单 revision 须与之一致
    revision = state.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        errors.append(
            _issue(
                "invalid_selection_revision",
                "selection_state.revision must be a non-negative integer",
            )
        )
    for owner, value in (
        ("build_manifest.json", build.get("state_revision")),
        ("validation.json", validation.get("revision")),
    ):
        if value != revision:  # 派生产物 revision 与选区不符 => 陈旧
            errors.append(
                _issue(
                    "stale_case_revision",
                    f"{owner} revision {value!r} does not match selection revision {revision!r}",
                    owner=owner,
                    expected_revision=revision,
                    actual_revision=value,
                )
            )

    # build_manifest 记录的 shape/formula 划分必须与选区推导出的划分完全一致
    build_shape = set(map(str, build.get("shape_element_ids", [])))
    build_formula = set(map(str, build.get("formula_element_ids", [])))
    if build_shape != shape or build_formula != formula:
        errors.append(
            _issue(
                "stale_build_partition",
                "build manifest element IDs do not match the completed selection partition",
                missing_shape_ids=sorted(shape - build_shape),
                extra_shape_ids=sorted(build_shape - shape),
                missing_formula_ids=sorted(formula - build_formula),
                extra_formula_ids=sorted(build_formula - formula),
            )
        )

    # validation.json 自身的有效性判定
    if validation.get("status") != "complete":
        errors.append(
            _issue(
                "validation_status_not_complete",
                "validation.status must be complete",
            )
        )
    if validation.get("valid") is not True:
        # valid 非 True 时：把记录的错误拆成“硬错误”与“软诊断”（软诊断白名单前缀可放行）
        validation_errors = [str(message) for message in validation.get("errors", [])]
        hard_validation_errors = [
            message
            for message in validation_errors
            if not str(message).startswith(SOFT_VALIDATION_PREFIXES)
        ]
        # 存在硬错误、或干脆没记录任何错误却仍不 valid => 判为无效
        if hard_validation_errors or not validation_errors:
            errors.append(
                _issue(
                    "validation_not_valid",
                    "validation.valid must be true unless every recorded error is a configured soft diagnostic",
                    errors=hard_validation_errors,
                )
            )
        elif validation.get("valid") is not False:  # 既非 True 也非 False => 非法布尔
            errors.append(
                _issue(
                    "validation_not_valid",
                    "validation.valid must be a boolean",
                )
            )

    embedded_build = validation.get("build_manifest")
    # A legacy derived-artifact repair may intentionally update the standalone
    # build manifest's output digest before adopt-case invokes the isolated
    # rebuild.  Bind all partition/source fields here and let the dedicated
    # derived-file SHA checks below report that repairable difference.
    # 中文：validation.json 内嵌了一份 build_manifest 快照。由于历史上的派生产物修复
    # 可能在 adopt-case 隔离重建前刻意更新独立 build_manifest 的“输出摘要”，这里只
    # 绑定并比对“划分/源”相关的身份字段（不含输出摘要），输出摘要差异留给下方派生
    # 文件 SHA 检查单独报告为可修复项。
    build_identity_fields = (
        "format",
        "state_revision",
        "source_sha256",
        "shape_element_ids",
        "formula_element_ids",
        "shape_path_ids",
        "formula_path_ids",
        "target_path_count",
    )
    # 内嵌快照必须是字典，且每个身份字段都与独立 build_manifest.json 完全一致
    if not isinstance(embedded_build, dict) or any(
        embedded_build.get(key) != build.get(key) for key in build_identity_fields
    ):
        errors.append(
            _issue(
                "validation_build_manifest_mismatch",
                "validation.json embedded build partition does not match build_manifest.json",
            )
        )

    # 计数一致性：validation.counts 必须与选区/元素清单推导出的四类数量逐一相等
    counts = validation.get("counts") or {}
    expected_counts = {
        "target": len(target),
        "shape": len(shape),
        "formula": len(formula),
        "unreviewed": len(state.get("unreviewed_ids") or []),
    }
    count_mismatches = {
        key: {"expected": expected, "actual": counts.get(key)}
        for key, expected in expected_counts.items()
        if counts.get(key) != expected
    }
    if count_mismatches:
        errors.append(
            _issue(
                "validation_counts_mismatch",
                "validation counts do not match selection/elements inventory",
                mismatches=count_mismatches,
            )
        )

    # ---- 底层 PDF 健康检查：对输入及两份派生 PDF 逐个做几何/加密/图形状态审计 ----
    page_rects: dict[str, list[float]] = {}
    graphics_state_audits: dict[str, dict[str, Any]] = {}
    for name in ("input.pdf", "shape_only.pdf", "formula_only.pdf"):
        try:
            count, rect, encrypted, is_pdf = _rect(case_dir / name)
        except Exception as exc:  # 打不开则记不可读并跳过后续检查
            errors.append(_issue("unreadable_pdf", f"{name}: {type(exc).__name__}: {exc}"))
            continue
        page_rects[name] = rect
        if not is_pdf:
            errors.append(_issue("not_pdf", f"{name} is not a PDF"))
        if encrypted:
            errors.append(_issue("encrypted_pdf", f"{name} is encrypted"))
        if count != 1:  # v1 要求每个 PDF 恰好一页
            errors.append(_issue("page_count", f"{name} has {count} pages; v1 requires exactly one"))
        if not encrypted:
            try:
                state_audit = _graphics_state(case_dir / name)  # q/Q 图形状态栈审计
            except Exception as exc:
                errors.append(
                    _issue(
                        "graphics_state_audit_failed",
                        f"{name} graphics-state audit failed: {type(exc).__name__}: {exc}",
                        filename=name,
                    )
                )
            else:
                graphics_state_audits[name] = state_audit
                if not state_audit["ok"]:
                    # 区分两类失败：tokenization/遍历错误（审计本身失败） vs 仅 q/Q 不平衡
                    audit_failed = bool(state_audit.get("traversal_errors")) or any(
                        record.get("tokenization_errors")
                        for record in [
                            *state_audit.get("pages", []),
                            *state_audit.get("forms", []),
                        ]
                    )
                    # 源文件用 source_ 前缀，派生文件用 derived_ 前缀，便于定位问题来源
                    prefix = "source" if name == "input.pdf" else "derived"
                    code = f"{prefix}_graphics_state_{'audit_failed' if audit_failed else 'unbalanced'}"
                    errors.append(
                        _issue(
                            code,
                            (
                                f"{name} graphics-state token audit failed"
                                if audit_failed
                                else f"{name} has unbalanced q/Q operators in reachable content streams"
                            ),
                            filename=name,
                            audit=state_audit,
                        )
                    )
    # 页面几何一致性：以 input.pdf 首页矩形为基准，派生 PDF 需逐坐标对齐（容差 0.02 点）
    reference = page_rects.get("input.pdf")
    if reference:
        for name, rect in page_rects.items():
            if any(abs(left - right) > 0.02 for left, right in zip(reference, rect)):
                errors.append(_issue("page_geometry_mismatch", f"{name} page geometry differs from input.pdf"))

    # 派生 PDF 摘要校验：若 build_manifest 记录了输出摘要，实际文件摘要须与之一致
    outputs = build.get("outputs", {})
    for key, filename in (("shape_only", "shape_only.pdf"), ("formula_only", "formula_only.pdf")):
        expected = (outputs.get(key) or {}).get("sha256")
        if expected and sha256_file(case_dir / filename) != expected:
            errors.append(_issue("derived_hash_mismatch", f"{filename} SHA256 differs from build manifest"))

    # PyMuPDF 聚合绘制与内容流路径的一致性诊断：不匹配仅告警（严格匹配已默认关闭）
    drawing = elements_payload.get("drawing_match", {})
    if (
        drawing.get("pymupdf_target_count") != elements_payload.get("target_instance_count")
        or drawing.get("unmatched_element_ids")
        or drawing.get("unmatched_pymupdf_drawings")
    ):
        warnings.append(
            _issue(
                "pymupdf_drawing_match_diagnostic",
                "content-stream paths and PyMuPDF aggregate drawings differ; strict matching is disabled",
                requires_acceptance=False,
                stable_count=elements_payload.get("target_instance_count"),
                pymupdf_count=drawing.get("pymupdf_target_count"),
                unmatched_element_count=len(drawing.get("unmatched_element_ids") or []),
                unmatched_drawing_count=len(drawing.get("unmatched_pymupdf_drawings") or []),
            )
        )

    # 回放 validation.json 记录的历史错误/告警：软诊断降级为 warning，其余升级为硬错误
    for message in validation.get("errors", []):
        if str(message).startswith(SOFT_VALIDATION_PREFIXES):
            warnings.append(
                _issue(
                    "legacy_validation_warning",
                    str(message),
                    # shape_only 未保留原文这一类需要人工接受（requires_acceptance）
                    requires_acceptance=str(message).startswith("shape_only did not preserve"),
                )
            )
        else:
            errors.append(_issue("legacy_validation_error", str(message)))
    for message in validation.get("warnings", []):
        warnings.append(_issue("legacy_validation_warning", str(message), requires_acceptance=False))

    return {
        "format": "pdf2pptx-input-preflight-v1",
        "ok": not errors,  # 无任何硬错误才通过（warnings 不影响 ok）
        "case": str(case_dir),
        "errors": errors,
        "warnings": warnings,
        "facts": {  # facts：汇总的事实性数据，供上层记录与展示
            "required_files": list(LEGACY_PARTITION_CASE_FILES),
            "source_sha256": actual_source_hash,
            "page_rects": page_rects,
            "graphics_state_audits": graphics_state_audits,
            "target_element_count": len(target),
            "shape_element_count": len(shape),
            "formula_element_count": len(formula),
            "selection_revision": state.get("revision"),
            "core_file_sha256": case_file_hashes(case_dir),
        },
    }
