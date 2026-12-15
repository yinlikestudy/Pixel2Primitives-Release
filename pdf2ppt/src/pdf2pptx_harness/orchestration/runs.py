"""Immutable-input run creation and versioned state transitions."""
# 中文模块概述：
# 本模块负责“基于图形学的 PDF→PPTX 转换”管线中单个 run（运行/任务）目录的
# 生命周期管理，核心职责包括：
#   1. 校验输入 PDF（单页矢量图 PDF），以“不可变输入”方式复制进 run 目录；
#   2. 创建/读取/保存 run 的 manifest.json（清单文件，记录状态、阶段、警告、错误等）；
#   3. 通过 transition() 驱动 run 的状态机在各合法状态间迁移；
#   4. adopt_case()：仅复用旧语料的原始 input.pdf，重建全新的全矢量清单；
#   5. status_run()：汇报当前状态并给出建议的下一步动作。
# run 状态机（合法状态定义于 ..contracts.RUN_STATES）在 status_run() 中列出了每个状态
# 对应的 next_actions（下一步操作）。manifest 的结构由 _base_manifest() 定义。

from __future__ import annotations

import importlib.metadata
import shutil
import uuid
from pathlib import Path
from typing import Any, Iterable

import fitz

from ..contracts import RUN_FORMAT, RUN_STATES, extraction_dir, manifest_path
from ..utils import now_iso, python_facts, read_json, relative_to, sha256_file, write_json
from ..validation.preflight import case_file_hashes, preflight_case


def _package_version(name: str) -> str:
    """返回已安装 Python 包的版本号字符串。

    参数 name：包名（如 "numpy"）。
    返回：版本号字符串；若包未安装则返回 "not-installed"。
    """
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


def tool_versions() -> dict[str, Any]:
    """收集当前环境中管线依赖的关键工具/库的版本信息。

    返回一个字典，写入 manifest 的 tool_versions 字段，用于结果可复现性追踪，
    包含 Python 运行环境信息、PyMuPDF(fitz)、python-pptx、Pillow、numpy、lxml、
    Shapely、OpenCV、scikit-image 等的版本。
    """
    return {
        "python": python_facts(),
        "pymupdf": getattr(fitz, "VersionBind", "unknown"),
        "python-pptx": _package_version("python-pptx"),
        "Pillow": _package_version("Pillow"),
        "numpy": _package_version("numpy"),
        "lxml": _package_version("lxml"),
        "Shapely": _package_version("Shapely"),
        "opencv-python-headless": _package_version("opencv-python-headless"),
        "scikit-image": _package_version("scikit-image"),
    }


def _ensure_new_run(run_dir: Path) -> None:
    """确保 run 目录为“全新或空”，否则拒绝创建，以保护不可变输入契约。

    参数 run_dir：目标 run 目录。
    行为：若目录已存在且非空则抛出 ValueError；否则创建该目录（含父目录）。
    """
    if run_dir.exists() and any(run_dir.iterdir()):
        raise ValueError(f"run directory must be new or empty: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)


def _base_manifest(run_dir: Path, source: Path, status: str) -> dict[str, Any]:
    """构造 run 的基础 manifest（清单）字典。

    参数：
      run_dir：run 目录，其目录名用作 run_id（缺省时用随机十六进制）。
      source：已复制进 run 目录的源 PDF 路径（记录为相对路径 + sha256）。
      status：初始状态，必须属于 RUN_STATES，否则抛出 ValueError。
    返回：manifest 字典，主要字段说明——
      format：manifest 格式版本标识（RUN_FORMAT）；
      run_id：运行标识；
      status：当前状态机状态；
      created_at/updated_at：创建/更新时间戳（ISO 格式）；
      source：源 PDF 的相对路径与 sha256 校验值；
      paths：run 内各子目录的相对路径映射（提取、资源、场景、候选、报告、比对、干预）；
      stages：各阶段的执行记录（初始为空，随流程填充）；
      warnings/errors/interventions：警告、错误、人工干预列表；
      tool_versions：工具版本快照。
    """
    if status not in RUN_STATES:
        raise ValueError(f"invalid run status: {status}")
    timestamp = now_iso()
    return {
        "format": RUN_FORMAT,
        "run_id": run_dir.name or uuid.uuid4().hex[:12],
        "status": status,
        "created_at": timestamp,
        "updated_at": timestamp,
        "source": {
            "path": relative_to(source, run_dir),
            "sha256": sha256_file(source),
        },
        "paths": {
            "extraction": "extraction",
            "assets": "assets",
            "scenes": "scenes",
            "candidates": "candidates",
            "reports": "reports",
            "comparison": "comparison",
            "interventions": "interventions",
        },
        "stages": {},
        "warnings": [],
        "errors": [],
        "interventions": [],
        "tool_versions": tool_versions(),
    }


def load_manifest(run_dir: Path) -> dict[str, Any]:
    """读取并校验 run 目录下的 manifest.json。

    参数 run_dir：run 目录。
    返回：manifest 字典。
    校验：format 必须等于 RUN_FORMAT，status 必须属于 RUN_STATES，否则抛 ValueError。
    """
    payload = read_json(manifest_path(run_dir))
    if payload.get("format") != RUN_FORMAT:
        raise ValueError(f"unsupported run manifest: {payload.get('format')!r}")
    if payload.get("status") not in RUN_STATES:
        raise ValueError(f"invalid run state: {payload.get('status')!r}")
    return payload


def save_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    """将 manifest 写回磁盘，并刷新 updated_at 时间戳。

    参数：run_dir（run 目录）、manifest（待保存的清单字典）。
    """
    manifest["updated_at"] = now_iso()
    write_json(manifest_path(run_dir), manifest)


def transition(
    run_dir: Path,
    status: str,
    *,
    stage: str | None = None,
    stage_payload: dict[str, Any] | None = None,
    warnings: Iterable[dict[str, Any]] = (),
    errors: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """驱动 run 状态机迁移：设置新状态，并可选记录阶段/警告/错误。

    参数：
      run_dir：run 目录。
      status：目标状态，必须属于 RUN_STATES，否则抛 ValueError。
      stage：可选，阶段名；若给出则在 manifest["stages"] 中记录该阶段。
      stage_payload：该阶段的详细载荷；缺省时记录 {"status": status}。
      warnings/errors：追加到 manifest 的警告/错误列表中的条目集合。
    返回：迁移并保存后的 manifest 字典。
    """
    if status not in RUN_STATES:
        raise ValueError(f"invalid run status: {status}")
    manifest = load_manifest(run_dir)  # 读取现有清单（含校验）
    manifest["status"] = status  # 更新为目标状态
    if stage:
        # 记录该阶段的执行结果（无载荷时以当前状态占位）
        manifest.setdefault("stages", {})[stage] = stage_payload or {"status": status}
    manifest.setdefault("warnings", []).extend(list(warnings))  # 追加警告
    manifest.setdefault("errors", []).extend(list(errors))  # 追加错误
    save_manifest(run_dir, manifest)  # 落盘并刷新时间戳
    return manifest


def _validate_source_pdf(path: Path) -> None:
    """校验源 PDF 是否满足 v1 管线的输入约束。

    参数 path：源 PDF 路径。
    约束（任一不满足即抛异常）：
      - 文件必须存在（否则 FileNotFoundError）；
      - 必须是 PDF；
      - 不支持加密/需要口令的 PDF；
      - v1 仅接受单页图形 PDF；多页需先拆分。
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    with fitz.open(path) as document:
        if not document.is_pdf:
            raise ValueError("input is not a PDF")
        if document.needs_pass:
            raise ValueError("encrypted PDF is not supported in v1")
        if document.page_count != 1:
            raise ValueError(
                f"v1 accepts a one-page figure PDF; got {document.page_count} pages. Split the PDF first."
            )


def create_run(
    input_pdf: Path,
    run_dir: Path,
    *,
    initialize_extraction: bool = True,
    extraction_zoom: float = 3.0,
    render_extraction: bool = True,
) -> dict[str, Any]:
    """创建一个全新的 run：校验输入、复制不可变源、初始化 manifest 与提取阶段。

    参数：
      input_pdf：输入的单页图形 PDF（会被 resolve 为绝对路径）。
      run_dir：目标 run 目录，必须为新建或空目录。
      initialize_extraction：是否立即执行矢量提取与预备（全矢量规则重建路径）。
      extraction_zoom / render_extraction：为保持函数签名兼容而保留，实际已弃用
        （新版 run 不再创建面向模型的提取审阅阶段）。
    返回：初始化完成后的 manifest 字典，初始状态为 "ready_for_reconstruction"。
    """
    input_pdf = input_pdf.resolve()
    run_dir = run_dir.resolve()
    _validate_source_pdf(input_pdf)  # 校验输入 PDF 满足约束
    _ensure_new_run(run_dir)  # 确保目标目录为新/空
    source = run_dir / "input" / "source.pdf"  # 不可变输入的固定落点
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(input_pdf, source)  # 复制源 PDF（保留元数据）
    manifest = _base_manifest(run_dir, source, "ready_for_reconstruction")  # 初始清单
    save_manifest(run_dir, manifest)
    if initialize_extraction:
        # ``extraction_zoom`` and ``render_extraction`` are retained in the
        # Python signature for source compatibility. New runs do not create a
        # model-facing extraction review stage.
        # 中文：这两个参数仅为签名兼容保留，此处显式删除以避免误用。
        del extraction_zoom, render_extraction
        from ..extraction import initialize_case, prepare_rule_case

        initialize_case(source, extraction_dir(run_dir))  # 初始化提取工作区
        prepared = prepare_rule_case(extraction_dir(run_dir))  # 全矢量规则重建预备
        audit = preflight_case(extraction_dir(run_dir))  # 预检（preflight）审计
        if not audit["ok"]:
            # 预检失败：汇总所有错误信息并中止创建
            messages = "; ".join(item["message"] for item in audit["errors"])
            raise ValueError(f"automatic vector preparation failed: {messages}")
        manifest = load_manifest(run_dir)  # 重新读取清单以在其上追加阶段信息
        manifest["status"] = "ready_for_reconstruction"
        manifest["warnings"].extend(audit["warnings"])  # 合并预检产生的警告
        # 记录 preparation（预备）阶段：模式为全矢量规则重建，并保存核心文件哈希
        manifest["stages"]["preparation"] = {
            "status": "complete",
            "mode": "all_vector_rule_reconstruction",
            "case": "extraction",
            "preflight": "reports/input_preflight.json",
            "vector_element_count": prepared["vector_element_count"],
            "formula_partition": "disabled",
            "core_file_sha256": case_file_hashes(extraction_dir(run_dir)),
        }
        (run_dir / "reports").mkdir(parents=True, exist_ok=True)
        write_json(run_dir / "reports" / "input_preflight.json", audit)  # 落盘预检报告
        save_manifest(run_dir, manifest)
    return manifest


def _case_hashes(case_dir: Path, names: Iterable[str]) -> dict[str, str]:
    """计算 case 目录下指定文件名列表中“实际存在文件”的 sha256 哈希。

    参数：case_dir（目录）、names（候选文件名集合）。
    返回：{文件名: sha256} 字典，仅包含存在的文件。
    """
    return {
        name: sha256_file(case_dir / name)
        for name in names
        if (case_dir / name).is_file()
    }


def _is_rebuildable_legacy_graphics_error(issue: dict[str, Any]) -> bool:
    """判断某个预检问题是否属于“可通过重建修复的旧图形状态失衡”类型。

    参数 issue：预检报告中的单个问题记录。
    返回：True 表示该问题是 derived_graphics_state_unbalanced，且其审计结果满足
      “存在无效流、无遍历错误、且每条无效流都无分词错误但深度不平衡（最终深度非 0
      或最小深度为负）”——即属于可重建修复的情形。
    """
    if issue.get("code") != "derived_graphics_state_unbalanced":
        return False
    audit = issue.get("audit") or {}
    invalid = audit.get("invalid_streams") or []
    return bool(invalid) and not audit.get("traversal_errors") and all(
        not record.get("tokenization_errors")
        and (record.get("final_depth") != 0 or record.get("minimum_depth", 0) < 0)
        for record in invalid
    )


def adopt_case(shape_case: Path, run_dir: Path) -> dict[str, Any]:
    """Adopt only the original PDF and rebuild a fresh all-vector inventory.

    Legacy shape/formula decisions and derived PDFs are deliberately ignored.
    This keeps old corpora usable without teaching the model the old semantic
    partition protocol.

    中文说明：仅“采纳”旧 case 中的原始 input.pdf，并据此重建一份全新的全矢量清单。
    旧的图形/公式划分决策与派生 PDF 会被刻意忽略，从而在不引入旧语义划分协议的
    前提下继续复用历史语料。

    参数：
      shape_case：旧 case 根目录，必须包含 input.pdf（否则 FileNotFoundError）。
      run_dir：新 run 目录。
    返回：manifest 字典，并在其 preparation 阶段记录被采纳的源 case 路径
      （adopted_source_case 字段）。
    """

    case_root = shape_case.resolve()
    input_pdf = case_root / "input.pdf"
    if not input_pdf.is_file():
        raise FileNotFoundError(f"adopted case is missing input.pdf: {case_root}")
    manifest = create_run(input_pdf, run_dir)  # 以旧 input.pdf 走标准 run 创建流程
    manifest = load_manifest(run_dir.resolve())  # 重新读取以追加采纳来源信息
    manifest["stages"]["preparation"]["adopted_source_case"] = str(case_root)  # 记录来源
    save_manifest(run_dir.resolve(), manifest)
    return manifest


def status_run(run_dir: Path) -> dict[str, Any]:
    """汇报 run 的当前状态，并根据状态机给出建议的下一步动作。

    参数 run_dir：run 目录。
    返回：包含 run 路径、run_id、当前状态、next_actions（下一步操作建议）、
      警告/错误计数与明细、以及各阶段记录的字典。

    run 状态机与对应 next_actions：
      ready_for_reconstruction → [reconstruct]（准备就绪，可重建）
      partition_active         → [extract status/inspect/render]（划分进行中）
      partition_complete       → [reconstruct]（划分完成，可重建）
      reconstructed            → [inspect comparison, intervention create]（已重建）
      review_required          → [review]（需人工审阅）
      needs_intervention       → [intervention create/apply, review]（需人工干预）
      complete                 → []（已完成）
      blocked                  → []（阻塞）
    """
    manifest = load_manifest(run_dir.resolve())
    status = manifest["status"]
    next_actions = {
        "ready_for_reconstruction": ["reconstruct"],
        "partition_active": ["extract status", "extract inspect", "extract render"],
        "partition_complete": ["reconstruct"],
        "reconstructed": ["inspect comparison", "intervention create"],
        "review_required": ["review"],
        "needs_intervention": ["intervention create", "intervention apply", "review"],
        "complete": [],
        "blocked": [],
    }[status]  # 依据当前状态查表得到建议动作（未知状态会触发 KeyError）
    return {
        "run": str(run_dir.resolve()),
        "run_id": manifest["run_id"],
        "status": status,
        "next_actions": next_actions,
        "warning_count": len(manifest.get("warnings", [])),
        "error_count": len(manifest.get("errors", [])),
        "warnings": manifest.get("warnings", []),
        "errors": manifest.get("errors", []),
        "stages": manifest.get("stages", {}),
    }
