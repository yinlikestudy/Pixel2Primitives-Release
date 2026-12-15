"""LibreOffice render-back, pixel metrics, and review montage helpers."""
# 中文模块概述：
# 本模块是“基于图形学的 PDF→PPTX 转换”管线的“回渲对比校验”环节。
# 核心思路：把生成的 PPTX 用 LibreOffice（无头模式）回渲成 PDF，再把 PDF 光栅化为 PNG，
# 然后与源图（参考 PDF 渲染出的 PNG）做像素级对比，输出 MAE/RMSE/IoU 等量化指标、
# 差异图（diff）以及供人工审阅的并排对比图（comparison / crop montage）。
# 主要能力分为三类：
#   1) 回渲：render_pdf（PDF→PNG）、render_pptx（PPTX→PDF→PNG）。
#   2) 像素对比与指标：_aligned（尺寸对齐）、image_metrics（MAE/RMSE/IoU/差异图）。
#   3) 审阅可视化：comparison_image（整页三联图）、crop_montage（按框裁剪拼接）、object_boxes（取出待检对象的包围盒）。

from __future__ import annotations

import math
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import fitz
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..fontconfig import fontconfig_environment
from ..libreoffice import libreoffice_executable


def render_pdf(pdf_path: Path, png_path: Path, *, scale: float = 4.0) -> Path:
    """将单页 PDF 光栅化为 PNG 图像。

    参数：
        pdf_path: 待渲染的 PDF 路径（必须只有一页）。
        png_path: 输出 PNG 的路径。
        scale: 渲染缩放系数（等价于提高 DPI），默认 4.0 表示放大 4 倍以获得高精度对比。
    返回：
        写出的 PNG 路径（即传入的 png_path）。
    """
    png_path.parent.mkdir(parents=True, exist_ok=True)  # 确保输出目录存在
    with fitz.open(pdf_path) as document:
        if document.page_count != 1:
            # 回渲对比只针对单页图，页数不为 1 直接报错
            raise ValueError(f"render-back accepts one-page PDFs, got {document.page_count}")
        # 用 scale×scale 的缩放矩阵渲染像素图；alpha=False 表示不含透明通道（白底）
        pixmap = document[0].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        pixmap.save(png_path)
    return png_path


def render_pptx(pptx_path: Path, output_dir: Path, *, scale: float = 4.0) -> tuple[Path, Path]:
    """用 LibreOffice 把 PPTX 回渲为 PDF，再将 PDF 光栅化为 PNG。

    参数：
        pptx_path: 待回渲的 PPTX 路径。
        output_dir: 输出目录（同时存放中间 PDF 与最终 PNG）。
        scale: 传给 render_pdf 的缩放系数（DPI 对齐用），默认 4.0。
    返回：
        (回渲得到的 PDF 路径, 光栅化得到的 PNG 路径) 二元组。
    """
    output_dir.mkdir(parents=True, exist_ok=True)  # 确保输出目录存在
    executable = libreoffice_executable()
    if not executable:
        raise RuntimeError("LibreOffice unavailable; check PDF2PPTX_LIBREOFFICE or install a render runtime")
    # 使用独立的临时 LibreOffice 用户配置目录，避免并发/残留配置互相干扰
    with tempfile.TemporaryDirectory(prefix="pdf2pptx-lo-") as profile:
        profile_uri = Path(profile).resolve().as_uri()  # 配置目录需以 file:// URI 形式传给 LibreOffice
        command = [
            executable,
            "--headless",  # 无头模式，无 GUI
            f"-env:UserInstallation={profile_uri}",  # 指定临时用户配置目录
            "--convert-to",
            "pdf",  # 转换目标格式为 PDF
            "--outdir",
            str(output_dir),
            str(pptx_path.resolve()),
        ]
        # 运行转换命令；捕获输出、限制超时 180 秒，并注入 fontconfig 环境保证字体一致
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            env=fontconfig_environment(),
        )
    # LibreOffice 以输入文件名（去扩展名）命名输出 PDF
    output_pdf = output_dir / f"{pptx_path.stem}.pdf"
    if result.returncode != 0 or not output_pdf.is_file():
        # 返回码非零或未生成 PDF 时，拼接 stderr/stdout 作为错误信息抛出
        message = (result.stderr or result.stdout or "LibreOffice produced no PDF").strip()
        raise RuntimeError(f"LibreOffice conversion failed: {message}")
    output_png = output_dir / f"{pptx_path.stem}.png"
    render_pdf(output_pdf, output_png, scale=scale)  # 把回渲 PDF 转成 PNG，供后续像素对比
    version = subprocess.run([executable, "--version"], capture_output=True,
                             text=True, timeout=30, env=fontconfig_environment())
    (output_dir / f"{pptx_path.stem}.render-runtime.json").write_text(
        json.dumps({"executable": executable, "version": version.stdout.strip()}, indent=2)+"\n",
        encoding="utf-8",
    )
    return output_pdf, output_png


def _aligned(
    reference: Image.Image, candidate: Image.Image
) -> tuple[Image.Image, Image.Image, dict[str, Any]]:
    """对齐参考图与候选图的像素尺寸，使二者可逐像素对比。

    由于 PDF 与 PPTX 回渲的光栅化尺寸可能因取整/缩放略有差异，这里做多档判定：
      - 尺寸完全一致：直接返回（mode=exact）。
      - 宽高各相差不超过 1 像素：视为取整误差，把候选图缩放到参考尺寸（mode=pixel_rounding）。
      - 水平/竖直缩放比一致（相对误差 ≤ 1%）：视为整页等比缩放，缩放候选图（mode=uniform_page_scale）。
      - 否则认为尺寸不可对齐，抛出异常。
    参数：
        reference: 参考图（源图渲染结果）。
        candidate: 候选图（PPTX 回渲结果）。
    返回：
        (参考图, 对齐后的候选图, 对齐说明字典)。说明字典记录原始尺寸、对齐模式及缩放比等信息。
    """
    facts: dict[str, Any] = {
        "reference_size_px": list(reference.size),  # 记录参考图原始像素尺寸 [宽, 高]
        "candidate_size_px": list(candidate.size),  # 记录候选图原始像素尺寸 [宽, 高]
    }
    if reference.size == candidate.size:
        return reference, candidate, {**facts, "mode": "exact"}  # 尺寸完全一致，无需缩放
    if abs(reference.width - candidate.width) <= 1 and abs(reference.height - candidate.height) <= 1:
        # 宽高相差均在 1 像素内，判为光栅化取整误差，用 LANCZOS 高质量重采样把候选图对齐到参考尺寸
        return (
            reference,
            candidate.resize(reference.size, Image.Resampling.LANCZOS),
            {**facts, "mode": "pixel_rounding"},
        )
    scale_x = candidate.width / max(reference.width, 1)  # 候选相对参考的水平缩放比
    scale_y = candidate.height / max(reference.height, 1)  # 候选相对参考的竖直缩放比
    scale_error = abs(scale_x - scale_y) / max(scale_x, scale_y, 1e-12)  # 两方向缩放比的相对误差
    if scale_error <= 0.01:
        # 水平/竖直缩放比几乎一致（≤1%），判为整页等比缩放，缩放候选图并记录缩放比
        return (
            reference,
            candidate.resize(reference.size, Image.Resampling.LANCZOS),
            {
                **facts,
                "mode": "uniform_page_scale",
                "scale_x": round(scale_x, 8),
                "scale_y": round(scale_y, 8),
                "relative_scale_error": round(scale_error, 8),
            },
        )
    # 尺寸差异无法用取整或等比缩放解释，判定对齐失败
    raise ValueError(f"rendered pixel dimensions differ: reference={reference.size}, candidate={candidate.size}")


def image_metrics(
    reference_path: Path,
    candidate_path: Path,
    diff_path: Path,
    *,
    boxes_pt: Sequence[Sequence[float]] = (),
    page_size_pt: Sequence[float] | None = None,
) -> dict[str, Any]:
    """计算参考图与候选图的像素级对比指标，并生成差异图。

    参数：
        reference_path: 参考图 PNG 路径（源图）。
        candidate_path: 候选图 PNG 路径（PPTX 回渲）。
        diff_path: 差异图输出路径。
        boxes_pt: 可选，感兴趣区域包围盒列表，单位为点（pt），用于计算“局部指标”。
        page_size_pt: 可选，页面尺寸（宽, 高，单位 pt），用于把 pt 坐标换算成像素坐标。
    返回：
        指标字典，含：
          - mae:            平均绝对误差（越小越接近）。
          - rmse:           均方根误差。
          - changed_ratio:  显著变化像素比例（任一通道差 > 0.04）。
          - ink_iou:        “墨迹”前景的交并比（IoU，越大越吻合）。
          - reference/candidate_size_px、size_alignment: 尺寸与对齐信息。
          - 若给定 boxes_pt 且 page_size_pt，追加 local_mae / local_ink_iou / local_pixel_count 局部指标。
    """
    reference = Image.open(reference_path).convert("RGB")  # 读取并统一为 RGB
    candidate = Image.open(candidate_path).convert("RGB")
    reference, candidate, size_alignment = _aligned(reference, candidate)  # 先做尺寸对齐
    first = np.asarray(reference, dtype=np.float32) / 255.0  # 归一化到 [0,1] 便于计算
    second = np.asarray(candidate, dtype=np.float32) / 255.0
    delta = np.abs(first - second)  # 逐像素逐通道的绝对差
    # 差异图：把差值放大 4 倍再映射回 [0,255]，让细微差异更醒目（clip 防溢出）
    difference = Image.fromarray(np.clip(delta * 4.0 * 255.0, 0, 255).astype(np.uint8), mode="RGB")
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    difference.save(diff_path)
    gray_first = first.mean(axis=2)  # 转灰度（三通道均值）
    gray_second = second.mean(axis=2)
    ink_first = gray_first < 0.96  # 阈值 0.96 以下判为“墨迹”前景（非白底）
    ink_second = gray_second < 0.96
    union = np.logical_or(ink_first, ink_second)  # 墨迹并集
    intersection = np.logical_and(ink_first, ink_second)  # 墨迹交集
    metrics: dict[str, Any] = {
        "mae": round(float(delta.mean()), 8),  # 全图平均绝对误差
        "rmse": round(float(np.sqrt(np.mean(np.square(first - second)))), 8),  # 全图均方根误差
        "changed_ratio": round(float(np.mean(np.max(delta, axis=2) > 0.04)), 8),  # 显著变化像素占比
        "ink_iou": round(float(intersection.sum() / max(1, union.sum())), 8),  # 墨迹 IoU = 交集/并集
        "reference_size_px": size_alignment["reference_size_px"],
        "candidate_size_px": size_alignment["candidate_size_px"],
        "size_alignment": size_alignment,
    }
    if boxes_pt and page_size_pt:
        # 若提供了关注区域，计算局部指标：先构造覆盖这些框的布尔掩码
        mask = np.zeros((reference.height, reference.width), dtype=bool)
        scale_x = reference.width / max(float(page_size_pt[0]), 1e-9)  # pt→px 水平换算比
        scale_y = reference.height / max(float(page_size_pt[1]), 1e-9)  # pt→px 竖直换算比
        for box in boxes_pt:
            # 把 pt 坐标框映射到像素坐标，并向外扩 4 像素余量，同时裁剪到图像边界内
            x0 = max(0, int(math.floor(float(box[0]) * scale_x)) - 4)
            y0 = max(0, int(math.floor(float(box[1]) * scale_y)) - 4)
            x1 = min(reference.width, int(math.ceil(float(box[2]) * scale_x)) + 4)
            y1 = min(reference.height, int(math.ceil(float(box[3]) * scale_y)) + 4)
            if x1 > x0 and y1 > y0:
                mask[y0:y1, x0:x1] = True  # 标记该区域为关注像素
        if mask.any():
            local_union = union[mask]  # 仅在掩码区域内统计墨迹并集
            local_intersection = intersection[mask]  # 掩码区域内墨迹交集
            metrics["local_mae"] = round(float(delta[mask].mean()), 8)  # 局部平均绝对误差
            metrics["local_ink_iou"] = round(
                float(local_intersection.sum() / max(1, local_union.sum())), 8
            )  # 局部墨迹 IoU
            metrics["local_pixel_count"] = int(mask.sum())  # 关注区域像素总数
    return metrics


def comparison_image(reference_path: Path, candidate_path: Path, diff_path: Path, output: Path) -> Path:
    """合成整页三联对比图：参考图 | PPTX 回渲图 | 放大 4 倍的差异图。

    参数：
        reference_path: 参考图路径。
        candidate_path: 候选图（PPTX 回渲）路径。
        diff_path: 差异图路径（由 image_metrics 生成）。
        output: 合成图输出路径。
    返回：
        合成图输出路径。
    """
    images = [Image.open(path).convert("RGB") for path in (reference_path, candidate_path, diff_path)]
    images[0], images[1], _ = _aligned(images[0], images[1])  # 对齐参考图与候选图尺寸
    images[2] = images[2].resize(images[0].size, Image.Resampling.LANCZOS)  # 差异图也缩放到参考尺寸
    labels = ("REFERENCE", "PPTX", "DIFF ×4")  # 三块画面的标题
    margin = 16  # 各图之间及边缘留白
    header = 42  # 顶部标题区高度
    width = sum(image.width for image in images) + margin * 4  # 画布宽 = 三图宽之和 + 四段留白
    height = max(image.height for image in images) + header + margin * 2  # 画布高 = 最高图 + 标题 + 上下留白
    canvas = Image.new("RGB", (width, height), "white")  # 白底画布
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()  # 使用默认字体绘制标题
    cursor = margin  # 当前横向粘贴位置
    for label, image in zip(labels, images):
        draw.text((cursor, margin), label, fill="black", font=font)  # 在图上方写标题
        canvas.paste(image, (cursor, header))  # 把图粘贴到标题区下方
        cursor += image.width + margin  # 横向推进到下一张图的位置
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output)
    return output


def _union_bbox(boxes: Iterable[Sequence[float]]) -> list[float] | None:
    """计算若干包围盒的并集外接框（最小 x0/y0 与最大 x1/y1）。

    参数：
        boxes: 包围盒可迭代对象，每个为 [x0, y0, x1, y1]。
    返回：
        并集外接框 [x0, y0, x1, y1]；若输入为空则返回 None。
    """
    materialized = [list(map(float, box)) for box in boxes]  # 物化为 float 列表
    if not materialized:
        return None
    return [
        min(box[0] for box in materialized),  # 最左
        min(box[1] for box in materialized),  # 最上
        max(box[2] for box in materialized),  # 最右
        max(box[3] for box in materialized),  # 最下
    ]


def crop_montage(
    reference_path: Path,
    candidate_path: Path,
    boxes_pt: Sequence[Sequence[float]],
    page_size_pt: Sequence[float],
    output: Path,
    *,
    limit: int = 48,
) -> Path | None:
    """按给定包围盒逐个裁剪参考图与候选图，纵向拼接成审阅长图。

    每行展示同一区域的“源图裁剪（蓝框）| PPTX 裁剪（红框）”，方便逐对象比对。

    参数：
        reference_path: 参考图路径。
        candidate_path: 候选图（PPTX 回渲）路径。
        boxes_pt: 待裁剪区域包围盒列表，单位为点（pt）。
        page_size_pt: 页面尺寸（宽, 高，单位 pt），用于 pt→px 换算。
        output: 拼接图输出路径。
        limit: 最多处理的框数量，默认 48。
    返回：
        拼接图路径；若无框或无有效裁剪区域则返回 None。
    """
    if not boxes_pt:
        return None  # 没有待检框，直接返回
    reference = Image.open(reference_path).convert("RGB")
    candidate = Image.open(candidate_path).convert("RGB")
    reference, candidate, _ = _aligned(reference, candidate)  # 对齐两图尺寸
    sx = reference.width / max(float(page_size_pt[0]), 1e-9)  # pt→px 水平换算比
    sy = reference.height / max(float(page_size_pt[1]), 1e-9)  # pt→px 竖直换算比
    rows: list[Image.Image] = []
    for index, box in enumerate(boxes_pt[:limit]):  # 仅取前 limit 个框
        # 把 pt 框映射到像素框，四周各扩 12 像素上下文，并裁剪到图像边界内
        pixel_box = (
            max(0, int(math.floor(float(box[0]) * sx)) - 12),
            max(0, int(math.floor(float(box[1]) * sy)) - 12),
            min(reference.width, int(math.ceil(float(box[2]) * sx)) + 12),
            min(reference.height, int(math.ceil(float(box[3]) * sy)) + 12),
        )
        if pixel_box[2] <= pixel_box[0] or pixel_box[3] <= pixel_box[1]:
            continue  # 无效（宽或高非正）区域跳过
        left = ImageOps.expand(reference.crop(pixel_box), border=2, fill="#2563eb")  # 源图裁剪，加蓝色边框
        right = ImageOps.expand(candidate.crop(pixel_box), border=2, fill="#dc2626")  # 候选裁剪，加红色边框
        height = max(left.height, right.height)  # 该行高度取两块较大者
        row = Image.new("RGB", (left.width + right.width + 24, height + 24), "white")  # 单行白底画布
        row.paste(left, (0, 24))  # 左侧粘贴源图裁剪（留出顶部标题空间）
        row.paste(right, (left.width + 24, 24))  # 右侧粘贴候选裁剪
        ImageDraw.Draw(row).text((4, 4), f"#{index:03d} source | pptx", fill="black", font=ImageFont.load_default())  # 行标题
        rows.append(row)
    if not rows:
        return None  # 没有任何有效行
    width = max(row.width for row in rows)  # 总宽取最宽行
    height = sum(row.height for row in rows)  # 总高为各行高之和
    canvas = Image.new("RGB", (width, height), "white")  # 整体白底画布
    y = 0  # 当前纵向粘贴位置
    for row in rows:
        canvas.paste(row, (0, y))  # 逐行自上而下粘贴
        y += row.height
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output)
    return output


def object_boxes(scene: Mapping[str, Any], kind: str) -> list[list[float]]:
    """从场景描述中按类别提取对象包围盒，供局部指标/裁剪对比使用。

    参数：
        scene: 场景字典，含 "objects" 及可选 "components"（每个组件也可含 "objects"）。
        kind: 需要提取的类别：
            - "arrow": 箭头，识别 RIGHT_ARROW 预设、带起止箭头的连接线、provenance/metadata 含 arrow 的对象及组件。
            - "dash": 虚线，依据 canonical_style 的 dashes 是否为非空虚线模式。
            - 其他: 按对象 type 精确匹配。
    返回：
        包围盒列表，每个为 [x0, y0, x1, y1]（float）。
    """
    objects = list(scene.get("objects", []))  # 顶层对象
    for component in scene.get("components", []):
        objects.extend(component.get("objects", []))  # 合并各组件内部对象
    if kind == "arrow":
        boxes = [
            list(map(float, item["bbox"]))
            for item in objects
            if (
                item.get("preset") == "RIGHT_ARROW"  # 明确的右箭头预设
                or (
                    item.get("type") == "connector"  # 或：连接线且带起箭头/止箭头样式
                    and (item.get("style", {}).get("start_arrow") or item.get("style", {}).get("end_arrow"))
                )
                or "arrow" in str(item.get("provenance", {})).lower()  # 或：来源信息里含 arrow
            )
        ]
        for component in scene.get("components", []):
            metadata = str(component.get("metadata", {})).lower()
            children = [item.get("bbox") for item in component.get("objects", []) if item.get("bbox")]
            # 组件元数据标记为箭头（或 shaft_exact_head，即杆身+箭头组合）且含子对象时，用子框并集作为整体箭头框
            if ("arrow" in metadata or "shaft_exact_head" in metadata) and children:
                union = _union_bbox(children)
                if union is not None:
                    boxes.append(union)
        return boxes
    if kind == "dash":
        return [
            list(map(float, item["bbox"]))
            for item in objects
            # dashes 归一化后不属于“无虚线”集合（空串或 "[] 0" 之类）则判为虚线
            if str(item.get("canonical_style", {}).get("source_style", {}).get("dashes", "[] 0")).strip()
            not in {"", "[] 0", "[]0"}
        ]
    # 其余类别：按对象 type 字段精确匹配
    return [list(map(float, item["bbox"])) for item in objects if item.get("type") == kind]
