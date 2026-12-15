"""Rule reconstruction, LibreOffice comparison, and repair handoff.

The module intentionally contains no agent loop. It publishes the deterministic
baseline even when diagnostics are imperfect, then prepares evidence for the
model to inspect and repair. Diagnostics are signals, not delivery gates.

中文模块概述
============
本模块是 ``reconstruct`` 命令的编排核心，位于“基于图形学的 PDF→PPTX 转换”
重建执行路径的中枢。它把上游的抽取/准备结果转换为可交付的确定性基线，并为
后续的模型修复环节准备好视觉证据。

它在整条流水线中所编排的步骤顺序为：
  1. 前置校验：校验已准备输入的哈希完整性（verify_case_file_hashes）与向量
     清单可用性（preflight_case）；
  2. 规则恢复：调用 recovery 服务的 recover_scene，从抽取目录重建可编辑场景，
     取其中的 ``exact_grouped`` 候选作为确定性基线；
  3. 场景规范化：统一坐标系（pt 单位、左上原点）与必需字段（_normalize_scene）；
  4. 回渲与对比：用源 PDF 渲染参考图，用 LibreOffice 把候选 PPTX 回渲为
     PDF/PNG（render_pptx），生成整页与分区（dash/arrow/text_image）的差异图、
     像素指标与拼贴证据（_candidate_evidence）；
  5. 收集告警：汇总恢复阶段告警（_recovery_warnings）与候选阶段告警
     （_candidate_warnings），但这些诊断仅作为信号，不阻断交付；
  6. 发布交付物：通过 review.publish_final_set 发布 final.pptx/pdf/png 与场景，
     写出 reconstruction.json 与 repair_request.json（及兼容别名
     review_request.json），并更新 run 清单（manifest）状态为 ``reconstructed``。

设计原则：本模块本身不包含任何“智能体循环”。即便诊断不完美，也会先发布确定性
基线，再把证据交给模型去检视与修复；诊断只是信号，不是交付闸门。
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import shutil
from typing import Any, Iterable, Mapping, Sequence

from jsonschema import Draft202012Validator
from ..contracts import SCENE_FORMAT
from ..provenance import repository_provenance, repository_root
from ..recovery import recover_scene, render_recovery_candidate
from ..utils import read_json, relative_to, sha256_file, write_json
from ..validation.artifacts import audit_candidate
from ..validation.preflight import preflight_case, verify_case_file_hashes
from .render_validation import (
    comparison_image,
    crop_montage,
    image_metrics,
    object_boxes,
    render_pdf,
    render_pptx,
)
from .runs import load_manifest, save_manifest


# 重建阶段会生成的子目录，重跑前需要整体清理，保证幂等
GENERATED_DIRECTORIES = ("assets", "candidates", "comparison", "scenes", "source_graph")
# 重建阶段会写入 reports/ 下的报告文件，重跑前需要逐个删除
GENERATED_REPORTS = (
    "reconstruction.json",
    "recovery.json",
    "repair_request.json",
    "review_request.json",
)
# 重建阶段发布到 run 根目录的最终交付物，重跑前需要清理
GENERATED_FINALS = ("final.pptx", "final.pdf", "final.png")


def _all_objects(scene: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """递归展开场景中的全部对象。

    场景（scene）既有顶层 ``objects``，又有可嵌套的 ``components``，每个 component
    内部又可包含自己的 objects 与更深的 components。本函数用广度优先遍历把所有
    层级的对象平铺成一个列表返回。

    参数:
        scene: 规范化后的场景映射。
    返回:
        平铺后的对象列表（含各层 component 内的对象）。
    """
    output: list[Mapping[str, Any]] = list(scene.get("objects", []))
    pending = list(scene.get("components", []))
    while pending:
        component = pending.pop(0)  # 取出队首 component
        output.extend(component.get("objects", []))  # 收集该 component 的直接对象
        pending.extend(component.get("components", []))  # 把其子 component 追加待处理
    return output


def _normalize_scene(scene: Mapping[str, Any]) -> dict[str, Any]:
    """规范化场景：统一格式版本、坐标系与必需字段。

    深拷贝输入场景，写入固定的 format/schema_version，并把坐标系统一为
    PPTX/PDF 一致的“pt 单位、左上原点、x 向右、y 向下”约定；同时为
    objects/components/groups/relations/provenance 等字段补齐默认空值，
    使后续渲染与审计逻辑无需再做存在性判断。

    参数:
        scene: 恢复阶段产出的原始场景（只读映射）。
    返回:
        规范化后的可变字典，可直接用于渲染与写盘。
    """
    result = deepcopy(dict(scene))
    result["format"] = SCENE_FORMAT  # 固定场景契约格式标识
    result["schema_version"] = 1  # 固定 schema 版本
    coordinate = dict(result.get("coordinate_system", {}))
    # 强制单位为 pt、原点在左上（与 PPTX/PDF 渲染坐标一致）
    coordinate.update({"unit": "pt", "origin": "top-left"})
    coordinate.setdefault("x_axis", "right")  # x 轴默认向右
    coordinate.setdefault("y_axis", "down")  # y 轴默认向下
    result["coordinate_system"] = coordinate
    result.setdefault("objects", [])
    result.setdefault("components", [])
    result.setdefault("groups", [])
    result.setdefault("relations", [])
    result.setdefault("provenance", {})
    return result


def _scene_schema_errors(scene: Mapping[str, Any]) -> list[dict[str, Any]]:
    """按场景 JSON Schema 校验场景，返回结构化错误列表。

    加载仓库内 schemas/scene.schema.json，用 Draft 2020-12 校验器逐项检查，
    并按错误路径排序，转换成 {code, message} 形式的诊断项。

    参数:
        scene: 待校验的规范化场景。
    返回:
        错误项列表；场景合法时为空列表。
    """
    schema = read_json(repository_root() / "schemas" / "scene.schema.json")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(scene), key=lambda item: list(item.path)
    )
    return [
        {
            "code": "scene_schema",
            # 用 . 连接错误路径；根级错误显示为 <root>
            "message": f"{'.'.join(map(str, item.path)) or '<root>'}: {item.message}",
        }
        for item in errors
    ]


def _region_boxes(scene: Mapping[str, Any], kind: str) -> list[list[float]]:
    """取某类对象的包围盒列表，用于分区像素对比。

    对 ``text_image`` 这一合成类别，合并 text 与 image 两类对象的包围盒；
    其余类别（如 dash/arrow）直接返回该类别的包围盒。

    参数:
        scene: 规范化场景。
        kind: 区域类别（"dash"/"arrow"/"text_image" 等）。
    返回:
        以 pt 为单位的包围盒列表（每个为 [x0,y0,x1,y1] 之类）。
    """
    if kind == "text_image":
        return [*object_boxes(scene, "text"), *object_boxes(scene, "image")]
    return object_boxes(scene, kind)


def _candidate_evidence(
    run_dir: Path,
    name: str,
    scene: Mapping[str, Any],
    *,
    reference_png: Path,
    provided_pptx: Path | None = None,
) -> dict[str, Any]:
    """为单个候选生成 PPTX 并采集完整的回渲/对比/审计证据。

    这是重建与人工干预两条路径共用的证据生成核心，执行顺序为：
      1. 生成或采纳候选 PPTX：若未提供 PPTX，则调用 recovery 的
         render_recovery_candidate 从场景生成 scene.json 与 candidate.pptx；
         否则直接写出场景并复制外部提供的 PPTX；
      2. LibreOffice 回渲：render_pptx 把 candidate.pptx 渲染为 PDF/PNG，
         并统一改名为 candidate.pdf / candidate.png；
      3. 整页对比：image_metrics 计算参考图与回渲图的整页像素指标，
         comparison_image 生成三联对比图；
      4. 分区对比：对 dash/arrow/text_image 三类区域取包围盒，计算区域内
         局部指标并生成裁剪拼贴图（crop_montage）；
      5. 结构审计：audit_candidate 审计场景与 PPTX 一致性，叠加场景 schema
         错误与回渲信息，得到综合 valid 标记；
      6. 落盘 render.json/metrics.json/audit.json，返回带各文件相对路径与
         sha256 的证据记录。

    参数:
        run_dir: run 根目录（所有相对路径以此为基准）。
        name: 候选名（如 "exact_grouped" 或 "intervention_*"）。
        scene: 规范化后的候选场景。
        reference_png: 源 PDF 渲染出的参考 PNG（对比基准）。
        provided_pptx: 外部提供的 PPTX；为 None 时从场景生成。
    返回:
        候选证据记录字典，含状态、各产物路径与哈希、指标与拼贴等。
    """
    candidate_dir = run_dir / "candidates" / name
    candidate_dir.mkdir(parents=True, exist_ok=True)
    scene_path = candidate_dir / "scene.json"
    pptx_path = candidate_dir / "candidate.pptx"
    render_report: dict[str, Any]
    if provided_pptx is None:
        # 无外部 PPTX：由恢复服务从场景直接生成场景文件与 PPTX
        render_report = render_recovery_candidate(
            scene,
            scene_path,
            pptx_path,
            base_dir=run_dir,
        )
        # 虚线转换记录用于后续告警提取
        dash_records: Iterable[Mapping[str, Any]] | None = render_report.get("dash_records", [])
    else:
        # 已提供 PPTX（如人工干预输出）：写出场景并复制该 PPTX
        write_json(scene_path, scene)
        shutil.copy2(provided_pptx, pptx_path)
        render_report = {
            "format": "pdf2pptx-render-result-v1",
            "provided_pptx": True,
            "dash_records": None,
        }
        dash_records = None
    # 用 LibreOffice 把候选 PPTX 回渲为 PDF/PNG（scale=4.0 表示 4 倍分辨率）
    output_pdf, output_png = render_pptx(pptx_path, candidate_dir, scale=4.0)
    canonical_pdf = candidate_dir / "candidate.pdf"
    canonical_png = candidate_dir / "candidate.png"
    # 将回渲输出统一改名为规范文件名，便于下游按固定名引用
    if output_pdf != canonical_pdf:
        output_pdf.replace(canonical_pdf)
    if output_png != canonical_png:
        output_png.replace(canonical_png)

    comparison_dir = run_dir / "comparison" / name
    diff_path = comparison_dir / "diff.png"
    # 整页像素指标：参考图 vs 回渲图，同时写出整页差异图
    metrics = image_metrics(reference_png, canonical_png, diff_path)
    # 生成参考图/回渲图/差异图三联对比图
    comparison_path = comparison_image(
        reference_png,
        canonical_png,
        diff_path,
        comparison_dir / "comparison.png",
    )
    regional: dict[str, Any] = {}
    montages: dict[str, str] = {}
    page_size = scene["canvas"]["slide_size_pt"]  # 幻灯片页面尺寸（pt），用于像素↔pt换算
    # 逐类计算分区对比：虚线、箭头、文本/图像合并区域
    for kind in ("dash", "arrow", "text_image"):
        boxes = _region_boxes(scene, kind)
        if not boxes:
            continue  # 该类别无对象则跳过
        # 局部像素指标：只在给定包围盒区域内比较（需传入页面尺寸做坐标换算）
        local = image_metrics(
            reference_png,
            canonical_png,
            comparison_dir / f"diff-{kind}.png",
            boxes_pt=boxes,
            page_size_pt=page_size,
        )
        regional[kind] = {
            "box_count": len(boxes),
            "mae": local.get("local_mae"),
            "ink_iou": local.get("local_ink_iou"),
            "pixel_count": local.get("local_pixel_count"),
        }
        # 生成该类别的裁剪拼贴图，便于人工/模型聚焦局部差异
        montage = crop_montage(
            reference_png,
            canonical_png,
            boxes,
            page_size,
            comparison_dir / f"{kind}-montage.png",
        )
        if montage:
            montages[kind] = relative_to(montage, run_dir)  # 记录拼贴图相对路径

    # 结构审计：核对场景与 PPTX 的一致性（含虚线记录）
    structure = audit_candidate(scene, pptx_path, dash_records=dash_records)
    schema_errors = _scene_schema_errors(scene)  # 场景 schema 校验错误
    structure["scene_schema"] = {"valid": not schema_errors, "errors": schema_errors}
    structure["render_back"] = {
        "valid": True,
        "pdf": relative_to(canonical_pdf, run_dir),
        "png": relative_to(canonical_png, run_dir),
    }
    structure["errors"].extend(schema_errors)  # 把 schema 错误并入总错误列表
    structure["valid"] = not structure["errors"]  # 无任何错误才算结构有效
    # 落盘三份报告：回渲结果、指标、审计
    write_json(candidate_dir / "render.json", render_report)
    write_json(candidate_dir / "metrics.json", {"full_page": metrics, "regions": regional})
    write_json(candidate_dir / "audit.json", structure)
    # 返回候选证据记录：产物路径均相对 run_dir，并附 sha256 便于完整性校验
    return {
        "name": name,
        # 结构有效则 ready，否则带告警交付（诊断不阻断交付）
        "status": "ready" if structure["valid"] else "ready_with_warnings",
        "scene": relative_to(scene_path, run_dir),
        "scene_sha256": sha256_file(scene_path),
        "pptx": relative_to(pptx_path, run_dir),
        "pptx_sha256": sha256_file(pptx_path),
        "pdf": relative_to(canonical_pdf, run_dir),
        "pdf_sha256": sha256_file(canonical_pdf),
        "png": relative_to(canonical_png, run_dir),
        "png_sha256": sha256_file(canonical_png),
        "audit": relative_to(candidate_dir / "audit.json", run_dir),
        "audit_sha256": sha256_file(candidate_dir / "audit.json"),
        "render_path": relative_to(candidate_dir / "render.json", run_dir),
        "render_sha256": sha256_file(candidate_dir / "render.json"),
        "metrics_path": relative_to(candidate_dir / "metrics.json", run_dir),
        "metrics_sha256": sha256_file(candidate_dir / "metrics.json"),
        "metrics": {"full_page": metrics, "regions": regional},
        "reference": relative_to(reference_png, run_dir),
        "reference_sha256": sha256_file(reference_png),
        "comparison": relative_to(comparison_path, run_dir),
        "comparison_sha256": sha256_file(comparison_path),
        "montages": montages,
        "montage_sha256": {
            kind: sha256_file(run_dir / relative)
            for kind, relative in montages.items()
        },
        "errors": structure["errors"],
    }


def _recovery_warnings(reports: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从恢复阶段报告中提取需要模型关注的告警。

    汇总原生文本编码异常、可疑字形映射、重复图像包围盒、无法安全还原的复杂
    图像裁剪，以及原生箭头候选失败等信号，转换为结构化告警项。部分告警带
    ``requires_acceptance``（需人工/模型显式接受），但都不阻断交付。

    参数:
        reports: recover_scene 产出的 reports 映射。
    返回:
        告警项列表（含 code/message/是否需接受/来源报告等）。
    """
    warnings: list[dict[str, Any]] = []
    native_text = reports.get("native_text", {})
    # 原生文本包含 XML 非法字符被清洗、或代理字符被跳过 → 语义文本可能受损
    if native_text.get("sanitized_span_count") or native_text.get(
        "skipped_surrogate_span_count"
    ):
        warnings.append(
            {
                "code": "native_text_encoding_anomaly",
                "message": (
                    f"{native_text.get('sanitized_span_count', 0)} native text span(s) "
                    f"contained XML-illegal characters and "
                    f"{native_text.get('skipped_surrogate_span_count', 0)} became empty; "
                    "verify semantic text content"
                ),
                "requires_acceptance": True,
                "report": "reports/recovery.json",
            }
        )
    glyph_audit = native_text.get("glyph_audit", {})
    # 内嵌字体的 Unicode 映射无法可靠恢复 → 可见文本语义存疑
    if glyph_audit.get("unreliable_mapping_span_count"):
        raster_fallback = native_text.get("raster_fallback", {})
        rasterized_count = int(raster_fallback.get("rasterized_object_count", 0))
        removed_count = int(raster_fallback.get("removed_text_object_count", 0))
        fallback_note = (
            f" {rasterized_count} source-PDF crop(s) protect visual fidelity, "
            f"{removed_count} replaced source-text object(s) were removed from rendering "
            "with original text snapshots retained in crop metadata;"
            if rasterized_count
            else ""
        )
        warnings.append(
            {
                "code": "native_text_unreliable_embedded_mapping",
                "message": (
                    f"{glyph_audit.get('unreliable_mapping_span_count', 0)} visible "
                    "native-text span(s) contain "
                    f"{glyph_audit.get('unreliable_mapping_character_count', 0)} "
                    "character(s) whose embedded-font Unicode mapping could not be "
                    f"verified or uniquely recovered;{fallback_note} inspect semantic "
                    "text content during model repair"
                ),
                "requires_acceptance": False,
                "report": "reports/recovery.json",
            }
        )
    duplicate = reports.get("duplicate_image_bboxes", {})
    # 同一图像包围盒对应多个放置位置 → 放置存在歧义
    if duplicate.get("ambiguous_bbox_count"):
        warnings.append(
            {
                "code": "duplicate_image_bbox_ambiguity",
                "message": f"{duplicate['ambiguous_bbox_count']} image bbox(es) have multiple placements",
                "requires_acceptance": True,
                "report": "reports/recovery.json",
            }
        )
    # 收集因旋转/错切/反射/裁剪等原因无法安全还原为原生变换几何的图像放置
    unsupported = [
        item
        for item in reports.get("image_clips", {}).get("records", [])
        if item.get("reason")
        in {
            "rotated_or_sheared_image",
            "reflected_image",
            "non_rectangular_or_unparsed_clip",
            "ambiguous_svg_placement_match",
            "source_svg_transform_mismatch",
            "invalid_or_missing_source_transform",
            "degenerate_image_transform",
            "sheared_image",
            "native_transform_reprojection_failed",
            "transformed_image_with_nontrivial_clip",
        }
    ]
    if unsupported:
        warnings.append(
            {
                "code": "unsupported_complex_image_clip",
                "message": f"{len(unsupported)} image placement(s) could not be safely restored as native transform/crop geometry",
                "requires_acceptance": True,
                "report": "reports/recovery.json",
            }
        )
    # 原生箭头候选构建失败逐条转为告警（不需显式接受）
    for failure in reports.get("candidate_failures", []):
        warnings.append(
            {
                "code": "native_arrow_candidate_failed",
                "message": f"{failure.get('candidate')}: {failure.get('error_type')}: {failure.get('message')}",
                "requires_acceptance": False,
            }
        )
    return warnings


def _candidate_warnings(record: Mapping[str, Any], run_dir: Path) -> list[dict[str, Any]]:
    """从候选证据与其回渲报告中提取告警。

    包含两类：其一，虚线转换记录中的告警（尤其 DrawingML 无法表示虚线相位
    时标记为需接受）；其二，整页像素指标越限（MAE 过高或墨迹 IoU 过低）时的
    视觉告警。

    参数:
        record: _candidate_evidence 返回的候选证据记录。
        run_dir: run 根目录，用于定位该候选的 render.json。
    返回:
        告警项列表。
    """
    warnings: list[dict[str, Any]] = []
    render_report = read_json(run_dir / "candidates" / str(record["name"]) / "render.json")
    # 遍历每条虚线记录携带的告警
    for dash in render_report.get("dash_records") or []:
        for warning in dash.get("warnings", []):
            warnings.append(
                {
                    # 相位被 DrawingML 丢弃属于不可表示，其余归为一般虚线转换告警
                    "code": "dash_phase_not_representable" if warning == "phase_dropped_by_drawingml" else "dash_conversion_warning",
                    "message": f"{dash.get('id')}: {warning}",
                    "requires_acceptance": warning == "phase_dropped_by_drawingml",
                    "candidate": record["name"],
                }
            )
    full = record.get("metrics", {}).get("full_page", {})
    # 整页像素指标越限阈值：MAE>0.05 或墨迹 IoU<0.5 触发视觉告警
    if float(full.get("mae", 0.0)) > 0.05 or float(full.get("ink_iou", 1.0)) < 0.5:
        warnings.append(
            {
                "code": "full_page_pixel_metric_alarm",
                "message": f"{record['name']} has MAE={full.get('mae')} and ink IoU={full.get('ink_iou')}; inspect visual evidence",
                "requires_acceptance": True,
                "candidate": record["name"],
            }
        )
    return warnings


def _clean_reconstruction_outputs(run_dir: Path) -> None:
    """清理上一次重建生成的所有产物，保证重跑幂等。

    删除生成目录、reports/ 下的生成报告以及 run 根目录的 final.* 交付物。若某个
    应为目录的名字实际是文件，则抛错以避免误删非预期内容。

    参数:
        run_dir: run 根目录。
    """
    for name in GENERATED_DIRECTORIES:
        target = run_dir / name
        if target.is_dir():
            shutil.rmtree(target)  # 递归删除生成目录
        elif target.exists():
            # 期望是目录却发现同名文件，直接报错防止破坏用户数据
            raise ValueError(f"expected generated directory but found a file: {target}")
    reports = run_dir / "reports"
    for name in GENERATED_REPORTS:
        (reports / name).unlink(missing_ok=True)  # 删除生成报告（不存在则忽略）
    for name in GENERATED_FINALS:
        (run_dir / name).unlink(missing_ok=True)  # 删除最终交付物（不存在则忽略）


def _record_reconstruction_failure(
    run_dir: Path,
    error: Exception,
    *,
    code: str = "reconstruction_failed",
    terminal: bool = False,
) -> None:
    """把重建失败写入 run 清单，供上层与 UI 感知状态。

    将异常信息追加到 manifest 的 errors，并把 reconstruction 阶段与整体状态
    置为 ``blocked``（终止）或 ``needs_intervention``（可介入）。

    参数:
        run_dir: run 根目录。
        error: 触发失败的异常。
        code: 错误码，默认 "reconstruction_failed"。
        terminal: 是否为终止性失败（True→blocked，False→needs_intervention）。
    """
    manifest = load_manifest(run_dir)
    item = {
        "code": code,
        "message": f"{type(error).__name__}: {error}",
    }
    manifest.setdefault("errors", []).append(item)
    manifest.setdefault("stages", {})["reconstruction"] = {
        "status": "blocked" if terminal else "needs_intervention",
        "error": item,
    }
    manifest["status"] = "blocked" if terminal else "needs_intervention"
    save_manifest(run_dir, manifest)


def reconstruct_run(run_dir: Path) -> dict[str, Any]:
    """Publish the deterministic baseline, then hand visual evidence to the model.

    重建命令的顶层编排入口。整体流程：
      1. 加载 run 清单并校验其状态必须为已准备（ready_for_reconstruction 或
         partition_complete）；
      2. 前置校验：核对已准备输入文件哈希（verify_case_file_hashes）与向量清单
         可用性（preflight_case），任一失败即抛错；
      3. 清理旧产物（_clean_reconstruction_outputs）后进入受保护流程；
      4. 规则恢复：recover_scene 生成候选，取 ``exact_grouped`` 作为确定性基线并
         规范化；
      5. 渲染参考图（render_pdf）并为基线生成完整证据（_candidate_evidence）；
      6. 汇总恢复告警与候选告警，并把基线结构诊断并入告警；
      7. 发布最终交付物（publish_final_set → final.pptx/pdf/png/scene），写出
         reconstruction.json 与 repair_request.json（及兼容别名
         review_request.json）；
      8. 更新清单状态为 reconstructed，登记 repair 阶段为待检视，返回结果摘要。

    任何异常都会经 _record_reconstruction_failure 记入清单后重新抛出。

    参数:
        run_dir: run 根目录。
    返回:
        结果摘要字典（状态、推荐候选、报告与修复请求路径、最终产物等）。
    """

    run_dir = run_dir.resolve()
    manifest = load_manifest(run_dir)
    # 只接受“已准备好重建”的 run 状态
    if manifest["status"] not in {"ready_for_reconstruction", "partition_complete"}:
        raise ValueError(
            f"reconstruct requires a prepared run, got {manifest['status']!r}"
        )
    provenance = repository_provenance()  # 记录代码仓库来源信息（用于可追溯）
    # 兼容两种阶段命名：优先 preparation，回退 extraction
    preparation = manifest.get("stages", {}).get("preparation") or manifest.get(
        "stages", {}
    ).get("extraction", {})
    # 校验已准备的抽取文件哈希是否与记录一致
    hash_audit = verify_case_file_hashes(
        run_dir / "extraction", preparation.get("core_file_sha256")
    )
    if not hash_audit["ok"]:
        messages = "; ".join(item["message"] for item in hash_audit["errors"])
        raise ValueError(f"prepared input integrity check failed: {messages}")
    # 重新做一遍向量清单前置检查，确保输入仍然可用
    current_preflight = preflight_case(run_dir / "extraction")
    if not current_preflight.get("ok"):
        messages = "; ".join(
            str(item.get("message", item))
            for item in current_preflight.get("errors", [])
        )
        raise ValueError(f"prepared vector inventory is unusable: {messages}")
    _clean_reconstruction_outputs(run_dir)  # 清理旧产物，保证本次重建幂等
    try:
        # 规则恢复：从抽取目录重建场景候选集
        recovery = recover_scene(run_dir / "extraction", run_dir)
        raw_scene = recovery.get("candidates", {}).get("exact_grouped")
        if raw_scene is None:
            raise RuntimeError("rule recovery did not produce exact_grouped")
        scene = _normalize_scene(raw_scene)  # 规范化确定性基线场景
        # 用源 PDF 渲染参考图（4 倍分辨率），作为对比基准
        reference_png = render_pdf(
            run_dir / "extraction" / "input.pdf",
            run_dir / "comparison" / "reference.png",
            scale=4.0,
        )
        # 为基线候选生成完整证据（PPTX/回渲/对比/审计）
        baseline = _candidate_evidence(
            run_dir,
            "exact_grouped",
            scene,
            reference_png=reference_png,
        )
        # 汇总恢复阶段与候选阶段告警
        warnings = _recovery_warnings(recovery["reports"])
        warnings.extend(_candidate_warnings(baseline, run_dir))
        # 把基线的结构诊断也并入告警（同样不阻断交付）
        warnings.extend(
            {
                "code": "structural_diagnostic",
                "message": str(item.get("message", item)),
                "diagnostic": item,
                "requires_acceptance": False,
                "candidate": "exact_grouped",
            }
            for item in baseline.get("errors", [])
        )

        # 延迟导入以避免模块级循环依赖
        from ..review import publish_final_set

        # 发布最终交付物：把基线的 pptx/pdf/png/scene 复制为 final.* 集合
        final_paths = publish_final_set(
            run_dir,
            {
                "pptx": run_dir / str(baseline["pptx"]),
                "pdf": run_dir / str(baseline["pdf"]),
                "png": run_dir / str(baseline["png"]),
                "scene": run_dir / str(baseline["scene"]),
            },
        )
        final_sha256 = {
            key: sha256_file(run_dir / relative)
            for key, relative in final_paths.items()
        }
        # 组装重建报告（v2）：策略、来源、公式处理策略、候选与告警、最终产物
        reconstruction_report = {
            "format": "pdf2pptx-rule-reconstruction-v2",
            "status": "reconstructed",
            "strategy": "deterministic_exact_grouped",
            "repository": provenance,
            "source": {
                "path": "extraction/input.pdf",
                "sha256": sha256_file(run_dir / "extraction" / "input.pdf"),
            },
            # 公式处理：不做分区、不做单独栅格叠加，所有矢量轮廓走常规形状适配器
            "formula_handling": {
                "partition": "disabled",
                "separate_raster_overlay": False,
                "path": "all vector contours use the normal shape/freeform adapter",
            },
            "candidates": {"exact_grouped": baseline},
            "recommended_candidate": "exact_grouped",
            "candidate_selection_gate": "disabled",  # 仅单一确定性候选，不设选择闸门
            "warnings": warnings,
            "final": final_paths,
            "final_sha256": final_sha256,
        }
        reconstruction_path = run_dir / "reports" / "reconstruction.json"
        write_json(reconstruction_path, reconstruction_report)
        # 组装修复请求：把源渲染、LibreOffice 回渲、对比、审计、指标与拼贴交给模型
        repair_request = {
            "format": "pdf2pptx-repair-request-v1",
            "status": "model_inspection_required",
            "candidate": "exact_grouped",
            "source_render": "comparison/reference.png",
            "libreoffice_render": baseline["png"],
            "full_page_comparison": baseline["comparison"],
            "audit": baseline["audit"],
            "metrics": baseline["metrics"],
            "montages": baseline["montages"],
            "diagnostics_are_gates": False,  # 再次声明：诊断只是信号，不是闸门
            # 模型需优先检查的项目：字体、颜色、矢量公式、几何/箭头/虚线/图像/层序
            "priority_checks": [
                "font family, substitution, size, weight, baseline, rotation, clipping and overlap",
                "fill/stroke colors, opacity, gradients and unexpected color shifts",
                "vector formulas: missing, duplicated, displaced, clipped or malformed contours",
                "shape geometry, arrows, dash rhythm, images, z-order and page geometry",
            ],
            "instruction": (
                "Inspect the source and LibreOffice render directly. If a visible defect exists, "
                "create the smallest run-local intervention, apply it, and compare the new render."
            ),
            "protocol": "prompts/repair-review.md",
        }
        repair_path = run_dir / "reports" / "repair_request.json"
        write_json(repair_path, repair_request)
        # Keep the old filename as a compatibility alias for existing UI code.
        # 以旧文件名再写一份，兼容仍在引用 review_request.json 的 UI 代码
        write_json(run_dir / "reports" / "review_request.json", repair_request)

        # 重新加载清单并更新状态、告警与各阶段信息
        manifest = load_manifest(run_dir)
        manifest["status"] = "reconstructed"
        manifest.setdefault("warnings", []).extend(warnings)
        manifest.setdefault("stages", {})["reconstruction"] = {
            "status": "reconstructed",
            "report": relative_to(reconstruction_path, run_dir),
            "report_sha256": sha256_file(reconstruction_path),
            "repository": provenance,
            "recommended_candidate": "exact_grouped",
            "candidate_count": 1,
            "candidate_selection_gate": "disabled",
            "final": final_paths,
            "final_sha256": final_sha256,
        }
        # 登记 repair 阶段为“待模型检视”，附上修复请求路径与哈希
        manifest["stages"]["repair"] = {
            "status": "inspection_required",
            "request": relative_to(repair_path, run_dir),
            "request_sha256": sha256_file(repair_path),
        }
        save_manifest(run_dir, manifest)
        return {
            "status": "reconstructed",
            "recommended_candidate": "exact_grouped",
            "candidate_count": 1,
            "report": relative_to(reconstruction_path, run_dir),
            "repair_request": relative_to(repair_path, run_dir),
            "final": final_paths,
        }
    except Exception as exc:
        # 任何失败都先记入清单（可介入状态），再向上抛出
        _record_reconstruction_failure(run_dir, exc)
        raise


def publish_intervention_candidate(run_dir: Path, attempt: Path) -> dict[str, Any]:
    """Publish and fully audit one immutable run-local intervention output.

    发布并完整审计一次“run 内人工/模型干预”的不可变产物。用于模型在阅读修复
    请求后做出局部干预、需要重新回渲对比时。

    干预目录约定：
      - attempt/output/scene.json 存在时：以其为场景来源，从场景重新生成 PPTX；
      - 否则回退 attempt/input/scene.json 作为审计场景，并直接采纳
        attempt/output/candidate.pptx（PPTX-only 干预）。

    随后确保参考图存在（缺失则用源 PDF 现渲），再调用 _candidate_evidence 生成
    该干预候选的完整证据记录。

    参数:
        run_dir: run 根目录。
        attempt: 单次干预尝试目录（其名字用作候选标识）。
    返回:
        该干预候选的证据记录（同 _candidate_evidence 结构）。
    """

    run_dir = run_dir.resolve()
    attempt = attempt.resolve()
    identifier = attempt.name  # 用尝试目录名作为标识
    name = f"intervention_{identifier}"  # 候选名前缀 intervention_
    output = attempt / "output"
    source_scene = output / "scene.json"
    provided_pptx = output / "candidate.pptx"
    if source_scene.is_file():
        # 有场景输出：从场景重新生成 PPTX（pptx_source=None）
        scene = _normalize_scene(read_json(source_scene))
        pptx_source: Path | None = None
    else:
        # 无场景输出：PPTX-only 干预需借助 input/scene.json 才能审计
        fallback = attempt / "input" / "scene.json"
        if not fallback.is_file():
            raise ValueError("a PPTX-only intervention requires input/scene.json for auditing")
        scene = _normalize_scene(read_json(fallback))
        pptx_source = provided_pptx  # 直接采纳已提供的 PPTX
    reference = run_dir / "comparison" / "reference.png"
    if not reference.is_file():
        # 参考图缺失时用源 PDF 现渲（4 倍分辨率）
        render_pdf(run_dir / "extraction" / "input.pdf", reference, scale=4.0)
    # 生成该干预候选的完整证据
    record = _candidate_evidence(
        run_dir,
        name,
        scene,
        reference_png=reference,
        provided_pptx=pptx_source,
    )
    return record


__all__ = ["publish_intervention_candidate", "reconstruct_run"]
