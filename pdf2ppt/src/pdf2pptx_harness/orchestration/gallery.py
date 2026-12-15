"""Deterministic batch overview used for the mandatory corpus-level review."""
# 中文模块概述：
# 本模块为“基于图形学的 PDF→PPTX 转换”管线生成批处理结果画廊（contact sheet 联系表），
# 用于强制性的语料级（corpus-level）人工审阅。核心产物有两个：
#   1. GALLERY.png：把每个 run 的重建结果预览拼成网格的单张总览图；
#   2. GALLERY.json：与图片一一对应的机读索引（记录每个 tile 的位置、状态、指标等）。
# 该过程是“确定性的”（deterministic）：records 会按 case 名排序后布局，保证结果可复现。
# 每个 tile 从对应 run 的 reports/reconstruction.json 读取推荐候选及其比对预览与指标
# （MAE、ink IoU），并以背景色区分状态（绿色系=可审阅/完成，红色系=其他）。

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from PIL import Image, ImageDraw, ImageOps

from ..utils import read_json, relative_to, write_json


GALLERY_FORMAT = "pdf2pptx-batch-gallery-v1"  # 画廊 JSON 索引的格式版本标识


def _preview_for_run(run_dir: Path) -> tuple[Path | None, str | None, dict[str, Any]]:
    """为单个 run 定位其“推荐候选”的预览图与记录。

    参数 run_dir：run 目录。
    读取：run_dir/reports/reconstruction.json（重建报告）。
    返回三元组：
      - 预览图路径（优先用候选记录的 comparison 比对图，其次用 png；文件不存在则为 None）；
      - 推荐候选的名称（无则 None）；
      - 该候选的完整记录字典（无则空字典）。
    """
    report_path = run_dir / "reports" / "reconstruction.json"
    if not report_path.is_file():
        return None, None, {}  # 无重建报告：该 run 尚未产出结果
    report = read_json(report_path)
    candidate = report.get("recommended_candidate")  # 推荐候选名
    record = report.get("candidates", {}).get(candidate, {}) if candidate else {}
    relative = record.get("comparison") or record.get("png")  # 优先比对图，退化为 png
    path = run_dir / str(relative) if relative else None
    return (path if path and path.is_file() else None), str(candidate) if candidate else None, record


def _tile(
    output_root: Path,
    record: Mapping[str, Any],
    *,
    width: int,
    height: int,
) -> tuple[Image.Image, dict[str, Any]]:
    """为单个批处理记录（record）渲染一张画廊 tile 图块，并返回其机读元信息。

    参数：
      output_root：批处理输出根目录（各 run 目录以 case 名作为子目录名）。
      record：批处理记录，至少含 case（用例名）、status（状态），可含 error。
      width/height：tile 的像素宽高。
    返回二元组：
      - 渲染好的 tile 图像（PIL.Image）；
      - 该 tile 的机读事实字典（case、status、candidate、preview 相对路径、metrics）。
    背景色：状态为 review_required/complete 用浅绿，其余用浅红，便于人工快速扫视。
    """
    case = str(record.get("case", "<unknown>"))
    status = str(record.get("status", "unknown"))
    run_dir = output_root / case  # 由 case 名定位对应 run 目录
    preview, candidate, candidate_record = _preview_for_run(run_dir)
    # 依据状态选择底色（绿=可审阅/完成，红=其它）
    background = (245, 250, 245) if status in {"review_required", "complete"} else (255, 241, 238)
    tile = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(tile)
    # 取整页比对指标（若有）：MAE 与 ink IoU
    metrics = candidate_record.get("metrics", {}).get("full_page", {})
    metric_text = ""
    if metrics:
        metric_text = f"  MAE={float(metrics.get('mae', 0.0)):.4f}  IoU={float(metrics.get('ink_iou', 0.0)):.4f}"
    title = f"{case}  [{status}]"  # 标题行：用例名 + 状态
    subtitle = f"candidate={candidate or '-'}{metric_text}"  # 副标题：候选名 + 指标
    draw.text((12, 8), title, fill=(20, 20, 20))
    draw.text((12, 26), subtitle, fill=(55, 55, 55))
    preview_box = (10, 48, width - 10, height - 10)  # 预览图可用区域（留出标题空间）
    if preview:
        # 有预览图：按比例缩放至预览框内并居中粘贴
        with Image.open(preview) as source:
            rendered = ImageOps.contain(source.convert("RGB"), (preview_box[2] - preview_box[0], preview_box[3] - preview_box[1]))
        x = preview_box[0] + (preview_box[2] - preview_box[0] - rendered.width) // 2
        y = preview_box[1] + (preview_box[3] - preview_box[1] - rendered.height) // 2
        tile.paste(rendered, (x, y))
        preview_relative = relative_to(preview, output_root)  # 记录相对路径供索引使用
    else:
        # 无预览图：显示错误信息或缺省提示（截断至 320 字符）
        message = str(record.get("error") or "no rendered comparison available")
        draw.multiline_text((16, 70), message[:320], fill=(125, 25, 25), spacing=4)
        preview_relative = None
    return tile, {
        "case": case,
        "status": status,
        "candidate": candidate,
        "preview": preview_relative,
        "metrics": metrics,
    }


def build_batch_gallery(
    output_root: Path,
    records: Sequence[Mapping[str, Any]],
    *,
    columns: int = 2,
    tile_width: int = 900,
    tile_height: int = 330,
) -> dict[str, Any]:
    """Write a single contact sheet plus a machine-readable tile index.

    中文说明：将所有批处理记录拼成单张联系表（GALLERY.png），并写出机读索引
    （GALLERY.json）。

    参数：
      output_root：批处理输出根目录（会 resolve 为绝对路径），产物写入此处。
      records：批处理记录序列，每条至少含 case、status。
      columns：网格列数（默认 2）。
      tile_width/tile_height：单个 tile 的像素尺寸（默认 900x330）。
    返回：画廊索引 payload 字典（含 format、image、size_px、columns、tile_size_px、
      records），并额外附带 "index": "GALLERY.json"。
    约束：columns、tile_width、tile_height 必须为正，否则抛 ValueError。
    确定性：records 按 case 名排序后再布局，保证输出可复现。
    """

    if columns <= 0 or tile_width <= 0 or tile_height <= 0:
        raise ValueError("gallery dimensions must be positive")
    output_root = output_root.resolve()
    ordered = sorted(records, key=lambda item: str(item.get("case", "")))  # 按 case 名排序
    rows = max(1, (len(ordered) + columns - 1) // columns)  # 向上取整算所需行数
    canvas = Image.new("RGB", (columns * tile_width, rows * tile_height), "white")  # 总画布
    index: list[dict[str, Any]] = []
    for position, record in enumerate(ordered):
        tile, facts = _tile(output_root, record, width=tile_width, height=tile_height)  # 渲染单块
        x = (position % columns) * tile_width  # 依序号计算列方向像素坐标
        y = (position // columns) * tile_height  # 依序号计算行方向像素坐标
        canvas.paste(tile, (x, y))  # 将 tile 贴到画布对应位置
        facts["tile"] = [x, y, x + tile_width, y + tile_height]  # 记录该块的包围盒
        index.append(facts)
    image_path = output_root / "GALLERY.png"  # 联系表图片输出路径
    index_path = output_root / "GALLERY.json"  # 机读索引输出路径
    canvas.save(image_path, format="PNG", optimize=True)
    payload = {
        "format": GALLERY_FORMAT,
        "image": "GALLERY.png",
        "size_px": list(canvas.size),
        "columns": columns,
        "tile_size_px": [tile_width, tile_height],
        "records": index,
    }
    write_json(index_path, payload)  # 写出 GALLERY.json
    return {**payload, "index": "GALLERY.json"}


__all__ = ["build_batch_gallery"]
