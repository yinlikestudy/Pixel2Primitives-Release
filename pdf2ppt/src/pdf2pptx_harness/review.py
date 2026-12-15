"""Optional compatibility review and candidate promotion."""

# ===========================================================================
# 中文模块概述
# ---------------------------------------------------------------------------
# 本模块负责“基于图形学的 PDF -> PPTX 转换”管线的**审查（review）与候选晋级**：
#   - 接收结构化的审查响应（review-response，含决策 approve/needs_intervention/blocked、
#     各类错误检查项、选定候选与证据清单），进行 schema 校验与业务规则校验；
#   - 严格核验“选定候选”的所有产物与证据文件仍与审计时登记的哈希一致，未被篡改；
#   - 当决策为 approve 时，把该候选晋级为 run 的用户可见 final 产物
#     （final.pptx / final.pdf / final.png / scenes/final.scene.json），采用
#     “临时暂存 + 原子 os.replace”方式发布，并拒绝经由符号链接覆盖。
#
# 关键概念：
#   - 候选注册表（candidate registry）：由 reconstruction 报告与最近一次
#     intervention 候选共同构成，仅收录状态为 ready / ready_with_warnings 的候选。
#   - 证据（evidence）：审查必须引用的候选证据文件（参考图、渲染图、整页对比、
#     审计、拼图等），须唯一且齐全。
#   - publish_final_set 是发布 final 的唯一出口，intervention.apply_intervention
#     修复完成后也复用它重新发布 final。
# ===========================================================================

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .contracts import REVIEW_FORMAT
from .orchestration.runs import load_manifest, save_manifest
from .utils import is_within, read_json, relative_to, sha256_file, write_json


# CHECK_FIELDS：审查响应中逐类错误的检查项名称集合。
# 覆盖形状、样式、虚线、箭头、文本、图像、公式、页面几何与渲染等维度；
# approve 要求全部为 False，needs_intervention 要求至少一项为 True。
CHECK_FIELDS = (
    "shape_error",
    "style_error",
    "dash_error",
    "arrow_error",
    "text_error",
    "image_error",
    "formula_error",
    "page_geometry_error",
    "render_error",
)


def _schema() -> dict[str, Any]:
    # 载入审查响应的 JSON Schema（用于校验 review-response 结构）。
    return read_json(Path(__file__).resolve().parents[2] / "schemas" / "review-response.schema.json")


def _validate_response(payload: dict[str, Any]) -> None:
    # 校验审查响应：先做 JSON Schema 校验，再叠加业务规则。
    errors = sorted(Draft202012Validator(_schema()).iter_errors(payload), key=lambda item: list(item.path))
    if errors:
        rendered = "; ".join(
            f"{'.'.join(map(str, item.path)) or '<root>'}: {item.message}" for item in errors
        )
        raise ValueError(f"invalid review response: {rendered}")
    if payload.get("format") != REVIEW_FORMAT:
        raise ValueError(f"unsupported review format: {payload.get('format')!r}")
    # approve：要求所有错误检查项均为 False（无任何缺陷）。
    if payload["decision"] == "approve" and any(bool(payload["checks"][key]) for key in CHECK_FIELDS):
        raise ValueError("approve requires every error check to be false")
    # needs_intervention：要求至少一项错误检查为 True（确有需修复的缺陷）。
    if payload["decision"] == "needs_intervention" and not any(
        bool(payload["checks"][key]) for key in CHECK_FIELDS
    ):
        raise ValueError("needs_intervention requires at least one error check to be true")
    # blocked：必须给出说明性备注。
    if payload["decision"] == "blocked" and not payload.get("notes", "").strip():
        raise ValueError("blocked review requires explanatory notes")


def _candidate_paths(run_dir: Path, name: str) -> dict[str, Path]:
    # 根据候选名解析其一组标准文件的安全路径（pptx/pdf/png/scene/audit/metrics/render）。
    # 先拒绝空名、. / .. 及包含路径分隔符的名字，避免路径穿越。
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"invalid candidate name: {name!r}")
    names = {
        "pptx": "candidate.pptx",
        "pdf": "candidate.pdf",
        "png": "candidate.png",
        "scene": "scene.json",
        "audit": "audit.json",
        "metrics": "metrics.json",
        "render": "render.json",
    }
    return {
        key: _regular_run_file(
            run_dir,
            f"candidates/{name}/{filename}",
            label=f"candidate {name} {key}",
        )
        for key, filename in names.items()
    }


def _regular_run_file(run_dir: Path, relative: str, *, label: str) -> Path:
    # 把一个“run 相对路径”安全地解析为 run 目录下的普通文件路径。
    # 校验：非绝对路径、无空/./.. 分量、逐级不经过符号链接、解析后仍在 run 内且确为文件。
    raw = Path(relative)
    if raw.is_absolute() or not raw.parts or any(part in {"", ".", ".."} for part in raw.parts):
        raise ValueError(f"{label} has an unsafe run-relative path: {relative!r}")
    lexical = run_dir.joinpath(*raw.parts)
    current = run_dir
    for part in raw.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"{label} traverses a symlink: {relative!r}")
    resolved = lexical.resolve()
    if not is_within(resolved, run_dir) or not lexical.is_file():
        raise ValueError(f"{label} is missing or outside the run: {relative!r}")
    return lexical


def _candidate_registry(run_dir: Path) -> dict[str, dict[str, Any]]:
    # 构建候选注册表：合并 reconstruction 报告与最近一次 intervention 的候选。
    # 仅收录 ready / ready_with_warnings 的候选，并校验 reconstruction 报告仍与
    # manifest 中登记的哈希一致（防止报告被替换）。
    reconstruction_path = run_dir / "reports" / "reconstruction.json"
    registry: dict[str, dict[str, Any]] = {}
    manifest = load_manifest(run_dir)
    if reconstruction_path.is_file():
        stage = manifest.get("stages", {}).get("reconstruction", {})
        if stage.get("report") != "reports/reconstruction.json" or not stage.get("report_sha256"):
            raise ValueError("reconstruction registry is not anchored in the run manifest")
        if sha256_file(reconstruction_path) != stage["report_sha256"]:
            raise ValueError("reconstruction registry changed after candidate generation")
        reconstruction = read_json(reconstruction_path)
        registry.update(
            {
                str(name): dict(record)
                for name, record in reconstruction.get("candidates", {}).items()
                if record.get("status") in {"ready", "ready_with_warnings"}
            }
        )
    # 叠加最近一次 intervention 修复产出的候选（若可用）。
    intervention = manifest.get("stages", {}).get("intervention", {}).get("candidate")
    if isinstance(intervention, dict) and intervention.get("status") in {"ready", "ready_with_warnings"}:
        registry[str(intervention.get("name"))] = dict(intervention)
    return registry


def _verify_candidate(run_dir: Path, name: str) -> tuple[dict[str, Path], dict[str, Any]]:
    # 严格核验一个候选：确认它在注册表内，且其全部产物/证据文件的路径与哈希
    # 均与审计时登记的一致，最后确认它带有可识别的结构诊断与有效的 LibreOffice 回渲。
    # 返回 (文件路径字典, 注册记录)。
    registry = _candidate_registry(run_dir)
    if name not in registry:
        raise ValueError(f"candidate {name!r} is not registered by reconstruction or the latest intervention")
    record = registry[name]
    paths = _candidate_paths(run_dir, name)
    # 逐项核对候选主文件的登记路径与实际解析路径一致。
    expected_paths = {
        "pptx": record.get("pptx"),
        "pdf": record.get("pdf"),
        "png": record.get("png"),
        "scene": record.get("scene"),
        "audit": record.get("audit"),
        "metrics": record.get("metrics_path"),
        "render": record.get("render_path"),
    }
    for key, expected in expected_paths.items():
        if not expected or relative_to(paths[key], run_dir) != expected:
            raise ValueError(f"candidate registry path differs for {key}")
    # 逐项核对候选主文件哈希与登记值一致（防止审计后被改动）。
    for key, field in (
        ("pptx", "pptx_sha256"),
        ("pdf", "pdf_sha256"),
        ("png", "png_sha256"),
        ("scene", "scene_sha256"),
        ("audit", "audit_sha256"),
        ("metrics", "metrics_sha256"),
        ("render", "render_sha256"),
    ):
        if not record.get(field) or sha256_file(paths[key]) != record[field]:
            raise ValueError(f"candidate {key} changed after audit")
    # metrics 文件内容须与注册表内联的 metrics 摘要一致。
    if read_json(paths["metrics"]) != record.get("metrics"):
        raise ValueError("candidate metrics file and registry summary differ")

    # 核对参考图与整页对比图这两类证据文件的哈希一致。
    for path_key, hash_key in (
        ("reference", "reference_sha256"),
        ("comparison", "comparison_sha256"),
    ):
        evidence_path = _regular_run_file(
            run_dir,
            str(record.get(path_key, "")),
            label=f"candidate {name} {path_key}",
        )
        if not record.get(hash_key) or sha256_file(evidence_path) != record[hash_key]:
            raise ValueError(f"candidate {path_key} changed after audit")
    # 核对拼图（montage）证据集合完整且各文件哈希一致。
    montage_paths = record.get("montages", {})
    montage_hashes = record.get("montage_sha256", {})
    if set(montage_paths) != set(montage_hashes):
        raise ValueError("candidate montage registry is incomplete")
    for kind, relative in montage_paths.items():
        montage = _regular_run_file(
            run_dir,
            str(relative),
            label=f"candidate {name} {kind} montage",
        )
        if sha256_file(montage) != montage_hashes[kind]:
            raise ValueError(f"candidate {kind} montage changed after audit")
    # 确认审计文件格式受支持，且包含一次有效的 LibreOffice 回渲结果。
    audit = read_json(paths["audit"])
    if audit.get("format") != "pdf2pptx-candidate-audit-v1":
        raise ValueError("selected candidate does not have a recognized structural diagnostic")
    render_back = audit.get("render_back", {})
    if render_back.get("valid") is not True:
        raise ValueError("selected candidate lacks a valid LibreOffice render-back audit")
    return paths, record


def _required_evidence(run_dir: Path, selected_name: str, record: dict[str, Any]) -> set[str]:
    # 计算“选定候选”审查时必须提供的证据文件集合：
    # 参考图、渲染图、整页对比、审计，以及全部拼图。
    required = {
        str(record["reference"]),
        str(record["png"]),
        str(record["comparison"]),
        str(record["audit"]),
    }
    for path in record.get("montages", {}).values():
        required.add(str(path))
    return required


def _copy_to_staging(source: Path, directory: Path, name: str) -> Path:
    # 将 source 复制到暂存目录中的 name，并 fsync 落盘，
    # 为随后的原子 os.replace 发布做准备。使用 'xb' 确保目标不存在（防覆盖）。
    destination = directory / name
    with source.open("rb") as input_stream, destination.open("xb") as output_stream:
        shutil.copyfileobj(input_stream, output_stream)
        output_stream.flush()
        os.fsync(output_stream.fileno())
    return destination


def publish_final_set(run_dir: Path, selected: dict[str, Path]) -> dict[str, str]:
    """Copy one structurally valid candidate to the run's user-facing outputs."""
    # 把一个结构上有效的候选发布为 run 的用户可见 final 产物。
    # 步骤：先在临时暂存目录逐一复制（暂存避免半成品外泄），确认目标非符号链接、
    #       scenes 目录非符号链接后，用 os.replace 原子替换到最终路径。
    # 参数 selected：pptx/pdf/png/scene 四个源文件路径。返回各 final 的 run 相对路径。
    staging = Path(tempfile.mkdtemp(prefix=".final-stage-", dir=run_dir))
    destinations = {
        "pptx": run_dir / "final.pptx",
        "pdf": run_dir / "final.pdf",
        "png": run_dir / "final.png",
        "scene": run_dir / "scenes" / "final.scene.json",
    }
    prepared: dict[str, Path] = {}
    try:
        # 先全部复制到暂存目录。
        for key in destinations:
            prepared[key] = _copy_to_staging(selected[key], staging, destinations[key].name)
        # 拒绝覆盖符号链接形式的 final 产物（防重定向写入）。
        for destination in destinations.values():
            if destination.is_symlink():
                raise ValueError(f"refusing to replace symlink final artifact: {destination.name}")
        if destinations["scene"].parent.is_symlink():
            raise ValueError("refusing to publish through a symlinked scenes directory")
        destinations["scene"].parent.mkdir(parents=True, exist_ok=True)
        # 原子替换到最终位置。
        for key, destination in destinations.items():
            os.replace(prepared[key], destination)
        return {key: relative_to(path, run_dir) for key, path in destinations.items()}
    finally:
        shutil.rmtree(staging, ignore_errors=True)  # 清理暂存目录


def select_guarded_candidate(run_dir: Path, record: dict[str, Any], *, reason: str) -> dict[str, str]:
    """Restore/select an already rendered candidate, without claiming approval.

    Optional repair controllers use this to roll back a failed local trial.
    All artifact hashes are rechecked and final/report/manifest stay consistent.
    Baseline generation and the human review protocol are unchanged.
    """
    run_dir = run_dir.resolve()
    if not reason.strip():
        raise ValueError('guarded selection requires a reason')
    paths = _candidate_paths(run_dir, record['name'])
    for key, field in (('pptx', 'pptx_sha256'), ('pdf', 'pdf_sha256'),
                       ('png', 'png_sha256'), ('scene', 'scene_sha256'),
                       ('audit', 'audit_sha256'), ('metrics', 'metrics_sha256'),
                       ('render', 'render_sha256')):
        if sha256_file(paths[key]) != record.get(field):
            raise ValueError(f'guarded candidate changed: {key}')
    metrics = read_json(paths['metrics'])
    final = publish_final_set(run_dir, paths)
    request_path = run_dir / 'reports/repair_request.json'
    if request_path.is_file():
        request = read_json(request_path)
        request.update(status='guard_selected_inspection_required', candidate=record['name'],
                       libreoffice_render=relative_to(paths['png'], run_dir),
                       full_page_comparison=record['comparison'], audit=relative_to(paths['audit'], run_dir),
                       metrics=metrics, montages=record.get('montages', {}))
        write_json(request_path, request)
        write_json(run_dir / 'reports/review_request.json', request)
    manifest = load_manifest(run_dir)
    manifest['status'] = 'review_required'
    stage = manifest.setdefault('stages', {})
    stage['intervention'] = {'status': 'complete', 'candidate': record, 'final': final,
                             'final_sha256': {key: sha256_file(run_dir / value) for key, value in final.items()}}
    stage.setdefault('guarded_selection', []).append({'candidate': record['name'], 'reason': reason,
                                                     'visually_reviewed': False})
    if request_path.is_file():
        stage['repair'] = {'status': 'reinspection_required', 'request': relative_to(request_path, run_dir),
                          'request_sha256': sha256_file(request_path), 'candidate': record['name']}
    save_manifest(run_dir, manifest)
    return final


def apply_review(run_dir: Path, response_path: Path) -> dict[str, Any]:
    # 应用一次审查响应，是审查阶段的主入口。
    # 流程：读取并校验响应 -> 校验 run 状态可审查 -> 核验选定候选未被篡改 ->
    #       规范化并校验证据（唯一、齐全）-> 校验 approve 已显式接受必需警告 ->
    #       按决策落库：
    #         needs_intervention/blocked 仅写响应并置相应状态；
    #         approve 则 publish_final_set 发布 final 并置 complete。
    run_dir = run_dir.resolve()
    response = read_json(response_path.resolve())
    _validate_response(response)
    manifest = load_manifest(run_dir)
    # 仅在这些状态下允许审查。
    if manifest["status"] not in {
        "reconstructed",
        "review_required",
        "needs_intervention",
        "complete",
    }:
        raise ValueError(f"run in state {manifest['status']!r} cannot be reviewed")

    selected_name = response["selected_candidate"]
    selected, record = _verify_candidate(run_dir, selected_name)  # 核验选定候选完整性
    # 证据路径去重（原始清单层面）。
    evidence = list(map(str, response["evidence"]))
    if len(evidence) != len(set(evidence)):
        raise ValueError("review evidence paths must be unique")
    # 逐个安全解析证据为 run 相对路径，并再次去重（解析后层面）。
    normalized: list[str] = []
    for raw in evidence:
        path = _regular_run_file(run_dir, raw, label="review evidence")
        normalized.append(relative_to(path, run_dir))
    if len(normalized) != len(set(normalized)):
        raise ValueError("review evidence must resolve to unique run files")
    # 校验选定候选的必需证据全部提供。
    missing_evidence = sorted(_required_evidence(run_dir, selected_name, record) - set(normalized))
    if missing_evidence:
        raise ValueError(f"review is missing required selected-candidate evidence: {missing_evidence}")

    # approve 时必须显式接受所有“需接受”的警告（针对该候选或全局）。
    accepted = {str(item["code"]) for item in response["accepted_warnings"]}
    required_codes = {
        str(item.get("code"))
        for item in manifest.get("warnings", [])
        if item.get("requires_acceptance")
        and (not item.get("candidate") or item.get("candidate") == selected_name)
    }
    if response["decision"] == "approve" and not required_codes <= accepted:
        raise ValueError(f"review did not explicitly accept warnings: {sorted(required_codes - accepted)}")

    # 落库时用规范化后的证据路径覆盖原始清单。
    output = dict(response)
    output["evidence"] = normalized
    report_path = run_dir / "reports" / "review_response.json"
    # 决策 needs_intervention：写响应，run 转入需介入状态（交给 intervention 层修复）。
    if response["decision"] == "needs_intervention":
        write_json(report_path, output)
        manifest["status"] = "needs_intervention"
        manifest["stages"]["review"] = {"status": "needs_intervention", "response": relative_to(report_path, run_dir)}
        save_manifest(run_dir, manifest)
        return {"status": "needs_intervention", "response": str(report_path)}
    # 决策 blocked：写响应，run 置为 blocked（人工阻断）。
    if response["decision"] == "blocked":
        write_json(report_path, output)
        manifest["status"] = "blocked"
        manifest["stages"]["review"] = {"status": "blocked", "response": relative_to(report_path, run_dir)}
        save_manifest(run_dir, manifest)
        return {"status": "blocked", "response": str(report_path)}

    # 决策 approve：将选定候选晋级为 final，写响应，run 置为 complete，
    # 并在 manifest 记录选定候选与各 final 的哈希。
    final_paths = publish_final_set(run_dir, selected)
    write_json(report_path, output)
    manifest["status"] = "complete"
    manifest["stages"]["review"] = {
        "status": "complete",
        "response": relative_to(report_path, run_dir),
        "selected_candidate": selected_name,
        "final": final_paths,
        "final_sha256": {
            key: sha256_file(run_dir / relative)
            for key, relative in final_paths.items()
        },
    }
    save_manifest(run_dir, manifest)
    return {"status": "complete", "selected_candidate": selected_name, "final": final_paths}
