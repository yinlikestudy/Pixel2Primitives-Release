"""Render formula-only PDF vector paths into audited transparent PNG layers."""
# 中文模块概述：
# 本模块把“只含公式的单页 PDF”里的矢量路径渲染为一组透明背景 PNG 图层，并输出审计信息。
# 主要流程：
#   1. 从页面提取绘制片段(drawings)包围盒，按描边宽度外扩、再按页面边界裁剪；
#   2. 调用 clustering 模块做空间聚类，随后加边距并合并相交簇；
#   3. 每个簇以 scale(渲染缩放/DPI 倍率)渲染为透明 PNG，并按 alpha 通道紧致裁剪；
#   4. 先写临时暂存目录，再原子性整体替换目标资产目录，避免残留旧图；
#   5. 全程记录审计(audit)与告警/错误，返回图层列表 + 审计。
# 涉及图形学概念：包围盒(bbox)、描边外扩(stroke outset)、缩放矩阵、像素/点坐标换算、
# alpha 紧致裁剪与保护边(guard)等。

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Sequence
from uuid import uuid4

import fitz
from PIL import Image

from .clustering import BBox, FormulaCluster, cluster_formula_records, pad_and_merge_clusters
from .errors import FormulaRestorationError


# 审计信息的格式版本标识（写入返回的 audit 字典）。
AUDIT_FORMAT = "pdf2pptx-formula-audit-v1"


def _relative_posix(path: Path, run_dir: Path, *, label: str) -> str:
    # 中文说明：把绝对路径转成相对 run_dir 的 POSIX 风格路径字符串。
    # 要求 path 必须位于 run_dir 内部，否则报错。用于生成可移植、可复现的资产路径。
    resolved_path = path.resolve()
    resolved_run = run_dir.resolve()
    try:
        relative = resolved_path.relative_to(resolved_run)
    except ValueError as exc:
        raise ValueError(f"{label} must be inside the run directory: {path}") from exc
    return relative.as_posix()


def _clipped_drawing_boxes(page: fitz.Page) -> tuple[list[BBox], dict[str, Any]]:
    # 中文说明：遍历页面上的所有矢量绘制片段，计算其“绘制后并裁剪到页面内”的包围盒。
    # 返回 (被接受的盒子列表, 提取审计)。审计中区分 accepted(有效) 与 dropped(裁剪后空)。
    page_bbox: BBox = tuple(float(value) for value in page.rect)  # type: ignore[assignment]
    boxes: list[BBox] = []
    accepted: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    drawings = page.get_drawings(extended=False)
    for index, drawing in enumerate(drawings):
        raw_rect = tuple(float(value) for value in drawing["rect"])  # 片段原始几何包围盒
        drawing_type = str(drawing.get("type", ""))  # 绘制类型，含 "s" 表示有描边(stroke)
        try:
            stroke_width = max(0.0, float(drawing.get("width") or 0.0))  # 描边线宽(pt)
        except (TypeError, ValueError):
            stroke_width = 0.0
        # PyMuPDF's path rect describes geometry, not the full painted stroke.
        # Half the line width covers ordinary caps/joins and also turns a
        # horizontal or vertical stroked segment into a positive-area region.
        # 中文：PyMuPDF 的 rect 只是几何范围，不含描边实际占用的像素。
        # 向外扩“半个线宽”可覆盖常见端点/连接处，也能让纯水平/竖直描边线段获得正面积。
        stroke_outset = stroke_width / 2.0 if "s" in drawing_type else 0.0
        # 按描边外扩得到“实际绘制范围”。
        painted_rect = (
            raw_rect[0] - stroke_outset,
            raw_rect[1] - stroke_outset,
            raw_rect[2] + stroke_outset,
            raw_rect[3] + stroke_outset,
        )
        # 再裁剪到页面矩形内（取交集）。
        clipped: BBox = (
            max(page_bbox[0], painted_rect[0]),
            max(page_bbox[1], painted_rect[1]),
            min(page_bbox[2], painted_rect[2]),
            min(page_bbox[3], painted_rect[3]),
        )
        # 若裁剪后面积非正（完全落在页面外），记为 dropped 并跳过。
        if clipped[2] <= clipped[0] or clipped[3] <= clipped[1]:
            dropped.append(
                {
                    "drawing_index": index,
                    "reason": "empty_after_page_clip",
                    "raw_bbox": list(raw_rect),
                    "painted_bbox": list(painted_rect),
                    "clipped_bbox": list(clipped),
                    "drawing_type": drawing_type,
                    "stroke_width_pt": stroke_width,
                }
            )
            continue
        accepted_index = len(boxes)  # 该盒子在 boxes 中的下标（供后续聚类回溯）
        boxes.append(clipped)
        accepted.append(
            {
                "bbox_index": accepted_index,
                "drawing_index": index,
                "drawing_type": drawing_type,
                "stroke_width_pt": stroke_width,
                "raw_bbox": list(raw_rect),
                "painted_bbox": list(painted_rect),
                "clipped_bbox": list(clipped),
            }
        )
    return boxes, {
        "drawing_record_count": len(drawings),
        "accepted_bbox_count": len(boxes),
        "dropped_bbox_count": len(dropped),
        "accepted": accepted,
        "dropped": dropped,
    }


def extract_formula_drawing_boxes(formula_pdf: Path | str) -> tuple[list[list[float]], dict[str, Any]]:
    """Extract clipped path/drawing boxes from a single-page formula PDF."""

    # 中文说明：打开单页公式 PDF，提取裁剪后的绘制包围盒。
    # 会校验文件存在、非加密、且恰好只有一页；否则抛 FormulaRestorationError。
    pdf_path = Path(formula_pdf)
    if not pdf_path.is_file():
        raise FormulaRestorationError(f"formula PDF does not exist: {pdf_path}")
    try:
        document = fitz.open(pdf_path)
    except Exception as exc:  # PyMuPDF raises several exception subclasses.
        raise FormulaRestorationError(f"cannot open formula PDF: {pdf_path.name}: {exc}") from exc
    with document:
        if document.needs_pass:  # 加密 PDF 不支持
            raise FormulaRestorationError("encrypted formula PDF is not supported")
        if document.page_count != 1:  # 必须恰好一页
            raise FormulaRestorationError(
                f"formula PDF must contain exactly one page, got {document.page_count}"
            )
        page = document[0]
        boxes, extraction_audit = _clipped_drawing_boxes(page)
        # 记录页面尺寸与旋转角，连同提取审计一起返回。
        audit = {
            "page_count": document.page_count,
            "page_bbox": [float(value) for value in page.rect],
            "page_rotation": int(page.rotation),
            **extraction_audit,
        }
    return [list(box) for box in boxes], audit


def _sha256_file(path: Path) -> str:
    # 中文说明：分块读取文件计算 SHA-256 摘要（用于审计与产物指纹，避免一次性读入大文件）。
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_publish_directory(staging: Path, destination: Path) -> list[str]:
    """Atomically swap a complete staging directory into place.

    The destination is fully replaced rather than updated file-by-file, so a
    rerun cannot retain a stale formula PNG from an earlier reconstruction.
    """

    # 中文说明：把整个暂存目录 staging 原子性地替换到 destination。
    # 采用“整体替换”而非逐文件更新，确保重跑不会残留上一次重建的旧 PNG。
    # 步骤：先把旧目标改名为备份，再把 staging 移动到目标；异常时回滚，最后清理备份。
    destination.parent.mkdir(parents=True, exist_ok=True)
    stale_files = []
    if destination.exists():
        # 记录被替换掉的旧文件（相对路径），用于审计。
        stale_files = sorted(
            path.relative_to(destination).as_posix()
            for path in destination.rglob("*")
            if path.is_file()
        )
    backup = destination.with_name(f".{destination.name}.old-{uuid4().hex}")  # 唯一命名的备份目录
    moved_old = False
    try:
        if destination.exists():
            os.replace(destination, backup)  # 旧目标 -> 备份
            moved_old = True
        os.replace(staging, destination)  # 暂存 -> 目标（原子替换）
    except BaseException:
        # 出错回滚：若目标已被移走且新目标未就位，把备份还原回来。
        if moved_old and backup.exists() and not destination.exists():
            os.replace(backup, destination)
        raise
    finally:
        if backup.exists():
            shutil.rmtree(backup)  # 清理备份
    return stale_files


def _render_cluster(
    page: fitz.Page,
    cluster: FormulaCluster,
    output: Path,
    *,
    scale: float,
    guard_px: int,
    drawing_indices: Sequence[int],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    # 中文说明：把单个聚类簇渲染为透明 PNG，并按 alpha 通道紧致裁剪后保存。
    # 参数：scale 渲染缩放倍率；guard_px 在 alpha 边界外保留的保护边(像素)。
    # 返回 (渲染结果或 None, 详情审计)。当该簇渲染出的图完全透明时返回 None。
    # 用缩放矩阵 + 裁剪到簇包围盒，渲染带透明通道的位图(pixmap)。
    pixmap = page.get_pixmap(
        matrix=fitz.Matrix(scale, scale),  # 各向同性缩放矩阵（点 -> 像素）
        clip=fitz.Rect(cluster.bbox),  # 只渲染该簇的包围盒区域
        alpha=True,  # 输出含 alpha 通道（透明背景）
    )
    image = Image.open(BytesIO(pixmap.tobytes("png"))).convert("RGBA")
    alpha_bbox = image.getchannel("A").getbbox()  # alpha 非零区域的紧致包围盒（像素）
    detail: dict[str, Any] = {
        "cluster_bbox": list(cluster.bbox),
        "source_bbox_indices": list(cluster.source_indices),
        "source_drawing_indices": list(drawing_indices),
        "source_drawing_count": len(cluster.source_indices),
        "pixmap_origin_px": [pixmap.x, pixmap.y],  # 位图在页面像素坐标中的原点
        "pixmap_size_px": [pixmap.width, pixmap.height],
        "alpha_bbox_px": list(alpha_bbox) if alpha_bbox is not None else None,
    }
    # 若整张图都是透明的（无可见内容），标记为空 alpha 并跳过。
    if alpha_bbox is None:
        detail["status"] = "empty_alpha"
        return None, detail

    # 在 alpha 紧致框四周各扩 guard_px 像素（并夹紧在图像范围内），避免裁掉抗锯齿边缘。
    left = max(0, alpha_bbox[0] - guard_px)
    top = max(0, alpha_bbox[1] - guard_px)
    right = min(image.width, alpha_bbox[2] + guard_px)
    bottom = min(image.height, alpha_bbox[3] + guard_px)
    crop_bbox = (left, top, right, bottom)
    cropped = image.crop(crop_bbox)  # 紧致裁剪
    cropped.save(output, format="PNG", optimize=True)
    # 把裁剪框的像素坐标换算回页面坐标(pt)：加上位图原点后再除以 scale。
    page_bbox = [
        (pixmap.x + left) / scale,
        (pixmap.y + top) / scale,
        (pixmap.x + right) / scale,
        (pixmap.y + bottom) / scale,
    ]
    detail.update(
        {
            "status": "rendered",
            "guarded_crop_bbox_px": list(crop_bbox),
            "output_size_px": [cropped.width, cropped.height],
            "output_page_bbox": page_bbox,
        }
    )
    return {"bbox": page_bbox}, detail


def render_formula_layers(
    formula_pdf: Path | str,
    assets_dir: Path | str,
    *,
    run_dir: Path | str,
    expected_formula_count: int | None = None,
    scale: float = 6.0,
    horizontal_gap_pt: float = 5.0,
    vertical_gap_pt: float = 2.0,
    padding_pt: float = 0.3,
    guard_px: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Render clustered formula paths into tightly cropped transparent PNGs.

    Assets are staged in a sibling temporary directory and then swapped into
    place as a complete set. Returned Scene paths are always POSIX paths
    relative to ``run_dir``.
    """

    # 中文说明：端到端主入口。提取->聚类->加边合并->逐簇渲染->原子发布，返回图层列表与审计。
    # 关键参数：scale 渲染缩放；horizontal/vertical_gap_pt 聚类间距阈值；padding_pt 加边距；
    # guard_px alpha 保护边；expected_formula_count 上游期望的公式数量（用于告警/错误判定）。
    # 产物先写入同级临时目录，再整体换入，返回路径均为相对 run_dir 的 POSIX 路径。
    pdf_path = Path(formula_pdf)
    destination = Path(assets_dir)
    run_path = Path(run_dir)
    # 参数合法性校验。
    if scale <= 0:
        raise ValueError("formula render scale must be positive")
    if guard_px < 0:
        raise ValueError("formula alpha guard must be non-negative")
    if expected_formula_count is not None and expected_formula_count < 0:
        raise ValueError("expected formula count must be non-negative")
    source_relative = _relative_posix(pdf_path, run_path, label="formula PDF")
    destination_relative = _relative_posix(destination, run_path, label="formula asset directory")
    resolved_destination = destination.resolve()
    resolved_pdf = pdf_path.resolve()
    # 安全约束：资产目录必须是专用子目录，不能等于 run_dir，也不能是源 PDF 的祖先目录
    #（否则原子整体替换会误删源文件所在目录）。
    if resolved_destination == run_path.resolve() or resolved_destination in resolved_pdf.parents:
        raise ValueError("formula asset directory must be a dedicated descendant that does not contain the source PDF")

    # 第一步：提取绘制盒。
    boxes, extraction_audit = extract_formula_drawing_boxes(pdf_path)
    page_bbox: Sequence[float] = extraction_audit["page_bbox"]
    # 第二步：空间聚类。
    initial_clusters, cluster_audit = cluster_formula_records(
        boxes,
        horizontal_gap_pt=horizontal_gap_pt,
        vertical_gap_pt=vertical_gap_pt,
    )
    # 第三步：加边距并合并相交簇，得到真正用于渲染的簇。
    render_clusters, padding_audit = pad_and_merge_clusters(
        initial_clusters,
        page_bbox=page_bbox,
        padding_pt=padding_pt,
    )
    # 初始化审计字典（含状态、来源指纹、各阶段统计、渲染参数、告警与错误容器）。
    audit: dict[str, Any] = {
        "format": AUDIT_FORMAT,
        "status": "rendering",
        "source_pdf": source_relative,
        "source_pdf_sha256": _sha256_file(pdf_path),
        "assets_directory": destination_relative,
        "expected_formula_count": expected_formula_count,
        # 是否预期存在公式：上游给了数量，或页面确有绘制记录。
        "formula_expected": bool(expected_formula_count) or bool(extraction_audit["drawing_record_count"]),
        "extraction": extraction_audit,
        "clustering": cluster_audit,
        "padding_merge": padding_audit,
        "render": {
            "scale": scale,
            "alpha_guard_px": guard_px,
            "attempted_cluster_count": len(render_clusters),
            "nonempty_layer_count": 0,
            "empty_alpha_cluster_count": 0,
            "layers": [],
        },
        "warnings": [],
        "errors": [],
    }
    accepted_drawings = extraction_audit["accepted"]
    # 把初始聚类簇的 bbox 与源索引展开写入审计（source_drawing_indices 映射回原始 drawing 下标）。
    audit["clustering"]["clusters"] = [
        {
            "bbox": list(cluster.bbox),
            "source_bbox_indices": list(cluster.source_indices),
            "source_drawing_indices": [
                accepted_drawings[index]["drawing_index"] for index in cluster.source_indices
            ],
        }
        for cluster in initial_clusters
    ]
    # 对加边合并后的簇做同样的审计展开。
    audit["padding_merge"]["clusters"] = [
        {
            "bbox": list(cluster.bbox),
            "source_bbox_indices": list(cluster.source_indices),
            "source_drawing_indices": [
                accepted_drawings[index]["drawing_index"] for index in cluster.source_indices
            ],
        }
        for cluster in render_clusters
    ]
    drawing_record_count = extraction_audit["drawing_record_count"]
    # 告警：上游期望公式数量与 PyMuPDF 绘制记录数不一致（聚合是允许的，仅提示）。
    if expected_formula_count is not None and expected_formula_count != drawing_record_count:
        audit["warnings"].append(
            {
                "code": "formula_element_drawing_count_differs",
                "message": "upstream formula element count and PyMuPDF drawing record count differ; aggregation is allowed",
                "expected_formula_count": expected_formula_count,
                "drawing_record_count": drawing_record_count,
            }
        )
    # 告警：有绘制记录因裁剪后无面积（落在页面外）而被丢弃。
    if extraction_audit["dropped_bbox_count"]:
        audit["warnings"].append(
            {
                "code": "formula_drawings_outside_page_ignored",
                "count": extraction_audit["dropped_bbox_count"],
                "message": "drawing records with no painted area inside the page were excluded",
            }
        )

    # 准备暂存目录（与目标同级、隐藏前缀命名），逐簇渲染到暂存区。
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.tmp-", dir=destination.parent))
    layers: list[dict[str, Any]] = []
    try:
        with fitz.open(pdf_path) as document:
            page = document[0]
            for cluster_index, cluster in enumerate(render_clusters):
                layer_id = f"FORMULA_{cluster_index:04d}"  # 图层 ID（零填充四位序号）
                filename = f"formula_{cluster_index:04d}.png"  # 输出文件名
                staged_asset = staging / filename
                # 渲染当前簇；drawing_indices 为该簇对应的原始绘制下标（写入审计/图层元数据）。
                rendered, detail = _render_cluster(
                    page,
                    cluster,
                    staged_asset,
                    scale=scale,
                    guard_px=guard_px,
                    drawing_indices=[
                        accepted_drawings[index]["drawing_index"]
                        for index in cluster.source_indices
                    ],
                )
                detail.update({"id": layer_id, "asset": f"{destination_relative}/{filename}"})
                audit["render"]["layers"].append(detail)
                # 空 alpha 簇：计数并跳过（不产出图层）。
                if rendered is None:
                    audit["render"]["empty_alpha_cluster_count"] += 1
                    continue
                asset_relative = f"{destination_relative}/{filename}"
                asset_digest = _sha256_file(staged_asset)  # 产物指纹
                detail["asset_sha256"] = asset_digest
                # 组装一个 Scene 图层对象（image 类型的公式叠加层）。
                layers.append(
                    {
                        "id": layer_id,
                        "type": "image",
                        "space": "page",
                        "bbox": rendered["bbox"],
                        "path": asset_relative,
                        "source": source_relative,
                        "role": "formula_overlay",
                        "formula_path_bbox_count": len(cluster.source_indices),
                        "source_bbox_indices": list(cluster.source_indices),
                        "source_drawing_indices": [
                            accepted_drawings[index]["drawing_index"]
                            for index in cluster.source_indices
                        ],
                        "asset_sha256": asset_digest,
                    }
                )
        # 全部渲染完成后，原子性地把暂存目录整体换入目标目录。
        stale_assets = _atomic_publish_directory(staging, destination)
        audit["render"]["atomic_publish"] = True
        audit["render"]["stale_asset_count"] = len(stale_assets)
        audit["render"]["replaced_assets"] = stale_assets
        audit["render"]["nonempty_layer_count"] = len(layers)
    except BaseException:
        # 任何异常都要清理暂存目录，避免残留半成品。
        if staging.exists():
            shutil.rmtree(staging)
        raise

    # 预期有公式却没产出任何图层：判定为失败并给出细分错误码。
    if audit["formula_expected"] and not layers:
        audit["status"] = "failed"
        # 特殊情形：确有绘制记录，但每个绘制盒都在页面外（全部被裁掉）。
        all_drawings_outside_page = (
            bool(expected_formula_count)
            and extraction_audit["drawing_record_count"] > 0
            and extraction_audit["accepted_bbox_count"] == 0
            and extraction_audit["dropped_bbox_count"]
            == extraction_audit["drawing_record_count"]
        )
        error = (
            {
                "code": "formula_paths_outside_page",
                "message": (
                    "formula paths exist in the source partition, but every painted bounding box "
                    "is outside the single-page canvas"
                ),
            }
            if all_drawings_outside_page
            else {
                "code": "formula_layers_empty",
                "message": "formula content was expected but rendering produced no non-empty alpha layer",
            }
        )
        audit["errors"].append(error)
        raise FormulaRestorationError(error["message"], audit=audit)

    # 正常完成。若有被跳过的空 alpha 簇，补一条告警。
    audit["status"] = "complete"
    if audit["render"]["empty_alpha_cluster_count"]:
        audit["warnings"].append(
            {
                "code": "empty_formula_cluster_skipped",
                "count": audit["render"]["empty_alpha_cluster_count"],
            }
        )
    return layers, audit


def build_formula_layers(
    formula_pdf: Path | str,
    assets_dir: Path | str,
    *,
    run_dir: Path | str,
    scale: float = 6.0,
    expected_formula_count: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Stable orchestration API for the default formula restoration policy."""

    # 中文说明：面向编排层的稳定封装接口，使用默认公式还原策略（其余参数取默认值）。
    return render_formula_layers(
        formula_pdf,
        assets_dir,
        run_dir=run_dir,
        scale=scale,
        expected_formula_count=expected_formula_count,
    )
