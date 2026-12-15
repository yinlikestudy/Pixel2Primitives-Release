"""Restore visible PDF text spans as editable PowerPoint text objects."""

# ============================================================================
# 中文模块概述
# ----------------------------------------------------------------------------
# 本模块是“基于图形学的 PDF→PPTX 转换”管线中的“原生文字还原”核心。
# 它把 PDF 页面上可见的文本 span（rawdict 里的文字片段）重建为 PowerPoint 中
# 可编辑的原生文字对象（type: text），力求所见即所得：
#
#   1. 字体归一化/替换：把 PDF 里带子集前缀（如 ABCDEF+）与样式后缀的
#      PostScript/嵌入字体名，规约成 Office 可用的字体族名（如 Times New Roman、
#      Arial），保证换回可编辑字体后仍尽量接近原貌。
#   2. 字体度量与宽度：借助 LibreOffice 通过 fontconfig 解析出的本地替换字体，
#      读取 unitsPerEm、ascender/descender、cmap、hmtx 等度量，用于基线定位和
#      字符间距补偿。
#   3. 基线定位：以 PDF 的 baseline origin（基线原点）为准，用字体上/下伸量
#      (ascender/descender) 反推文本框的上下边界，得到稳定的单行几何。
#   4. 字符间距补偿 (character spacing / tracking)：当替换字体的自然排版宽度与
#      PDF 记录的实际占宽不一致时，把差值平摊到字符间隙上，并夹紧在合理范围内，
#      使还原后的整行宽度贴合原文。
#   5. 坐标与包围盒变换：处理行方向 (dir) 产生的旋转角，以及 bbox/裁图坐标的换算。
#   6. raster_fallback 裁图保真：数学/符号等无法可靠映射的文本，用源 PDF 的高分
#      辨率裁图替换以保证视觉保真；成功替换后删除可见的原文字，原对象快照留作溯源。
#   7. Scene 文本对象生成：每个可见且经审计的 span 产出一个 Scene 文本对象，
#      附带字体、字号、颜色、旋转、字距、审计信息等。
#
# 设计原则：字形到 Unicode 的映射只在“唯一可逆”时才自动修复，其余一律记入审计
# （unreliable/auto_repairs），绝不臆测猜字。
# ============================================================================

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Mapping, Sequence
import unicodedata

import fitz

from ..fontconfig import fontconfig_environment
from ..formula.clustering import cluster_formula_records

try:  # Optional at import time: unresolved mappings remain audited, never guessed.
    # fontTools 是可选依赖：缺失时不影响运行，未解析的映射会照常记入审计而非乱猜。
    from fontTools.ttLib import TTFont, TTLibError
except ImportError:  # pragma: no cover - exercised by installations without fontTools
    TTFont = None  # type: ignore[assignment]
    TTLibError = Exception  # type: ignore[misc,assignment]


def _valid_xml_character(character: str) -> bool:
    # 判断字符是否是 XML 1.0 合法码点（PPTX 底层是 XML，非法码点无法安全序列化）。
    # 允许：制表/换行/回车、以及若干连续的 Unicode 区间。
    value = ord(character)
    return (
        value in {0x9, 0xA, 0xD}
        or 0x20 <= value <= 0xD7FF
        or 0xE000 <= value <= 0xFFFD
        or 0x10000 <= value <= 0x10FFFF
    )


def sanitize_text(text: str) -> tuple[str, int]:
    """Remove only XML-illegal code points and retain the rest of the span.

    仅剔除 XML 非法码点，其余字符原样保留。
    返回 (清洗后的文本, 被移除的字符数)。
    """

    cleaned = "".join(character for character in text if _valid_xml_character(character))
    return cleaned, len(text) - len(cleaned)


# 子集前缀：嵌入子集字体名常带 6 个大写字母 + "+"（如 "ABCDEF+"），需剥离。
_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
# 常见样式词：用于从字体族名尾部剥离 bold/italic 等样式，仅保留族名。
_STYLE_WORDS = {
    "bold",
    "bolditalic",
    "boldoblique",
    "italic",
    "ital",
    "medium",
    "oblique",
    "regular",
}
# PostScript 名尾部的样式记号集合：用于识别 "Family-Bold" 这类命名中的样式段。
_POSTSCRIPT_STYLE_NAMES = {
    "black",
    "bold",
    "bolditalic",
    "boldoblique",
    "book",
    "demi",
    "demibold",
    "extrablack",
    "extrabold",
    "extralight",
    "heavy",
    "italic",
    "light",
    "medium",
    "normal",
    "oblique",
    "regular",
    "roman",
    "semibold",
    "thin",
    "bd",
    "bi",
    "it",
    "obl",
    "reg",
    "regu",
    "rg",
}
_STANDARD_FONT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^TimesNewRomanPS",
        r"^Times(?:-Roman|-Bold|-Italic|-BoldItalic)$",
        r"^NimbusRomNo9L",
        r"^Arial",
        r"^Helvetica",
        r"^NimbusSans",
        r"^Courier",
        r"^Symbol$",
        r"^ZapfDingbats$",
    )
)
# 轨迹匹配容差（单位 pt）：把 rawdict 字符与 texttrace 字形按原点/字号对齐时的允许误差。
_TRACE_ORIGIN_TOLERANCE_PT = 0.03  # 原点坐标容差
_TRACE_SIZE_TOLERANCE_PT = 0.03    # 字号容差
_TRACE_BUCKET_PT = 0.05            # 空间分桶粒度（按原点坐标建索引，加速邻域查找）
# 数学/符号类字体名的识别模式：命中则整个 span 走裁图保真（raster_fallback）。
_MATH_OR_SYMBOL_FONT = re.compile(
    r"(?:math|symbol|cmsy|cmmi|cmex|msam|msbm|stix|euclid|wingdings|dingbats)",
    re.IGNORECASE,
)


@lru_cache(maxsize=256)
def _local_font_face(
    family: str, bold: bool, italic: bool
) -> dict[str, Any] | None:
    """Resolve LibreOffice's local substitute and expose its layout metrics.

    通过 fc-match 找到 LibreOffice 实际会用的本地替换字体文件，并用 fontTools
    读出其排版度量（每 em 单位数、上/下伸量、cmap、字宽表），供基线定位与字距补偿使用。
    参数：family 字体族名、bold/italic 样式标志。
    返回：包含度量信息的字典；若无 fc-match/fontTools 或解析失败则返回 None。
    结果带 lru_cache 缓存，避免同一字体重复解析。
    """

    if not shutil.which("fc-match") or TTFont is None:
        return None
    styles = []
    if bold:
        styles.append("Bold")
    if italic:
        styles.append("Italic")
    # 构造 fontconfig 匹配模式，如 "Arial:style=Bold Italic"。
    pattern = family + (":style=" + " ".join(styles) if styles else "")
    try:
        result = subprocess.run(
            ["fc-match", "-f", "%{file}\t%{index}\t%{family}\n", pattern],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            env=fontconfig_environment(),
        )
        # 解析 fc-match 输出：字体文件路径、字体在文件内的索引、解析出的族名。
        path_text, index_text, resolved_family = result.stdout.splitlines()[0].split(
            "\t", 2
        )
        font_path = Path(path_text)
        if not font_path.is_file():
            return None
        with TTFont(font_path, fontNumber=int(index_text or 0), lazy=True) as font:
            units_per_em = float(font["head"].unitsPerEm)  # 每 em 的字体单位数，用于归一化
            os2 = font["OS/2"]
            cmap = dict(font.getBestCmap() or {})           # Unicode→字形名映射
            metrics = dict(font["hmtx"].metrics)            # 每个字形的水平步进(advance)与左边距
            # fsSelection 的 USE_TYPO_METRICS 位（0x80）决定用排版度量还是 Win 度量。
            use_typographic_metrics = bool(os2.fsSelection & 0x80)
            ascender = float(
                os2.sTypoAscender if use_typographic_metrics else os2.usWinAscent
            )
            descender = float(
                os2.sTypoDescender if use_typographic_metrics else -os2.usWinDescent
            )
    except (
        OSError,
        subprocess.SubprocessError,
        TTLibError,
        ValueError,
        IndexError,
        KeyError,
    ):
        return None
    return {
        "path": str(font_path),
        "index": int(index_text or 0),
        "family": resolved_family.split(",", 1)[0],
        "units_per_em": units_per_em,
        # 上/下伸量归一化为“每 pt 字号的比例”，乘以字号即得实际 pt 值。
        "ascender": ascender / units_per_em,
        "descender": descender / units_per_em,
        "cmap": cmap,
        "metrics": metrics,
    }


def _native_text_layout(
    span: Mapping[str, Any],
    text: str,
    *,
    family: str,
    bold: bool,
    italic: bool,
    direction: Sequence[float],
) -> tuple[list[float], dict[str, Any]]:
    """Translate a PDF baseline span into stable single-line PPT geometry.

    把一个基于 PDF 基线的文本 span 转换为稳定的单行 PPT 几何（包围盒 + 布局元信息）。
    核心步骤：基线定位、字体上/下伸量反推上下边界、字符间距补偿。

    参数：
      span      —— rawdict span，含 bbox、size、origin、ascender/descender 等。
      text      —— 修复后的显示文本。
      family    —— 目标 PowerPoint 字体族名。
      bold/italic —— 样式标志（用于选择本地替换字体面）。
      direction —— 行方向向量；在基线局部坐标中补偿，再恢复绕中心旋转前的文本框。
    返回：(bbox 包围盒[x0,y0,x1,y1], layout 布局元信息字典)。
    """

    source_bbox = [float(value) for value in span["bbox"]]
    size_pt = float(span.get("size", 10.0))
    # 基线原点：优先取 span 的 origin；缺失则退化为 bbox 左下角。
    origin = [
        float(value)
        for value in span.get("origin", [source_bbox[0], source_bbox[3]])
    ]
    layout: dict[str, Any] = {
        "source_bbox": source_bbox,
        "baseline_origin": origin,
        "source_ascender": float(span.get("ascender", 0.0)),
        "source_descender": float(span.get("descender", 0.0)),
        "baseline_compensated": False,
    }
    if len(direction) < 2 or math.hypot(*direction[:2]) < 1e-9:
        return source_bbox, layout
    length = math.hypot(*direction[:2])
    dx, dy = float(direction[0]) / length, float(direction[1]) / length
    # rawdict bbox is an axis-aligned *rotated* footprint, not the text
    # frame that PowerPoint rotates. Recover the baseline-aligned quad first.
    if abs(dy) < 1e-6 and dx > 0:
        start = source_bbox[0] - origin[0]
        source_width = max(0.0, source_bbox[2] - source_bbox[0])
    else:
        quad = fitz.recover_quad((dx, dy), dict(span))
        advances = [(p.x - origin[0]) * dx + (p.y - origin[1]) * dy for p in quad]
        start = min(advances)
        source_width = max(advances) - start

    face = _local_font_face(family, bold, italic)
    if face is None:
        # 无本地替换字体度量：退回用 span 自带的上/下伸量（并给默认值兜底）。
        ascender = max(0.0, float(span.get("ascender", 0.8)))
        descender = min(0.0, float(span.get("descender", -0.2)))
    else:
        ascender = max(0.0, float(face["ascender"]))
        descender = min(0.0, float(face["descender"]))

    # 安全余量：按字号取比例，最小 0.25pt，避免上升/下降部被裁切。
    safety_pt = max(0.25, size_pt * 0.04)
    # 以基线为基准反推文本框上下边界：上边 = 基线 - 上伸量*字号；下边 = 基线 - 下伸量*字号。
    # （descender 为负值，故减去负值等于向下扩展。）
    local_box = [start, -ascender * size_pt,
                 start + source_width + safety_pt, -descender * size_pt + safety_pt]
    layout.update(
        {
            "baseline_compensated": True,
            "resolved_render_family": face["family"] if face else None,
            "target_ascender": ascender,
            "target_descender": descender,
            "source_direction": [dx, dy],
            "placement_space": "unrotated_frame",
        }
    )

    # 字符间距补偿（tracking）：仅在有度量且不止一个字符时进行。
    if face is not None and len(text) > 1:
        cmap = face["cmap"]
        metrics = face["metrics"]
        # 逐字符查 cmap 得到字形名；空白字符允许无字形。
        glyphs = [cmap.get(ord(character)) for character in text]
        if all(
            glyph is not None or character.isspace()
            for glyph, character in zip(glyphs, text)
        ):
            advance_units = 0.0
            missing = False
            # 累加每个字形的水平步进（字体单位），得到替换字体的自然排版宽度。
            for glyph, character in zip(glyphs, text):
                if glyph is None:
                    missing = True
                    break
                advance_units += float(metrics[glyph][0])
            if not missing:
                # 归一化并乘字号，得到目标字体的自然占宽（pt）。
                target_width = advance_units / float(face["units_per_em"]) * size_pt
                # PDF 记录的实际占宽（源宽度）。
                gap_count = len(text) - 1  # 字符间隙数量
                # 把源宽与目标宽的差值平摊到每个间隙上，得到需要的字距增量。
                requested = (source_width - target_width) / gap_count
                # 夹紧字距在 ±(字号*0.2) 内，避免极端拉伸/挤压。
                limit = size_pt * 0.2
                spacing = max(-limit, min(limit, requested))
                # 补偿后的实际占宽 = 目标宽 + 字距 * 间隙数。
                occupied_width = target_width + spacing * gap_count
                # 右边界取源宽与补偿占宽的较大者，再加安全余量，确保不裁字。
                local_box[2] = start + max(source_width, occupied_width) + safety_pt
                layout.update(
                    {
                        "source_advance_pt": source_width,
                        "target_advance_pt": target_width,
                        "character_spacing_pt": spacing,
                        # 记录字距是否因夹紧而被截断（与理论值不一致）。
                        "character_spacing_clamped": not math.isclose(
                            spacing, requested, abs_tol=1e-6
                        ),
                    }
                )
    width, height = local_box[2] - local_box[0], local_box[3] - local_box[1]
    local_cx = (local_box[0] + local_box[2]) / 2
    local_cy = (local_box[1] + local_box[3]) / 2
    cx = origin[0] + dx * local_cx - dy * local_cy
    cy = origin[1] + dy * local_cx + dx * local_cy
    bbox = [cx - width / 2, cy - height / 2, cx + width / 2, cy + height / 2]
    return bbox, layout


def _needs_text_raster_fallback(
    source: Mapping[str, Any] | None, record: Mapping[str, Any]
) -> bool:
    """Protect symbols and proven undecodable glyphs with source-PDF crops.

    判断某个 span 是否需要走裁图保真（raster_fallback）。覆盖数学/符号和已证实
    无法解码的可见字形；普通正文仅因缺少字体不裁图。
    判定依据：
      1. 字体名命中数学/符号字体模式；或
      2. 存在不可靠字符，其码点落在替换字符/私有区，或属于标记(M)/符号(S)/控制(C)类。
      3. 已匹配可见 glyph，但 trace 返回 U+FFFD，即使 rawdict 猜测为普通文字也保真。
    """

    font_name = str(record.get("source_pdf_font", ""))
    if "Type3" in record.get("source_font_subtypes", []):
        # A Type3 glyph is a PDF drawing program, not a portable Unicode font.
        # Its ToUnicode value may look like ordinary CJK text but draw an icon.
        return True
    if source is not None:
        # 并入 Scene 对象里记录的源 PDF 字体名，一起参与匹配。
        font_name += " " + str(source.get("text_style", {}).get("source_pdf_font", ""))
    if _MATH_OR_SYMBOL_FONT.search(font_name):
        return True
    for item in record.get("unreliable_characters", []):
        # A matched painted glyph whose trace has U+FFFD is not trustworthy
        # Unicode, even if rawdict guessed an ordinary letter / CJK character.
        # Do not guess its meaning or delete it: preserve its source appearance.
        if (item.get("trace_codepoint") == "U+FFFD"
                and int(item.get("trace_glyph_id") or 0) > 0):
            return True
        raw = str(item.get("raw_codepoint", ""))
        try:
            # 把 "U+XXXX" 形式的码点还原为字符。
            codepoint = int(raw.removeprefix("U+"), 16)
            character = chr(codepoint)
        except (ValueError, OverflowError):
            continue
        category = unicodedata.category(character)
        # 替换字符 U+FFFD 或私有使用区 (PUA)：视为需裁图。
        if codepoint == 0xFFFD or 0xE000 <= codepoint <= 0xF8FF:
            return True
        # 标记/符号/其他类且非空白：视为数学或符号，需裁图。
        if category[:1] in {"M", "S", "C"} and not character.isspace():
            return True
    return False


def _normalized_pdf_font_name(value: Any) -> str:
    # 归一化 PDF 字体名：去掉前导 "/"、去掉两端空白、剥离 6 字母子集前缀。
    return _SUBSET_PREFIX.sub("", str(value or "").lstrip("/").strip())


def _is_postscript_style_name(value: str) -> bool:
    # 判断某个名字段是否是 PostScript 样式记号（如 Bold/Italic/MT 后缀等）。
    compact = re.sub(r"[^A-Za-z]", "", value).casefold()
    # 处理 "BoldMT" 这类带 "MT" 后缀的样式名。
    if compact.endswith("mt") and compact[:-2] in _POSTSCRIPT_STYLE_NAMES:
        compact = compact[:-2]
    return compact in _POSTSCRIPT_STYLE_NAMES


def _humanize_postscript_family(value: str) -> str:
    # 把紧凑的 PostScript 族名转成可读的空格分隔形式，例如插入空格分隔驼峰、字母数字边界。
    family = re.sub(r"[-_]+", " ", value)                    # 连字符/下划线 → 空格
    family = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", family)     # 小写→大写边界插空格
    family = re.sub(r"(?<=[A-Za-z])(?=[0-9])", " ", family)  # 字母→数字边界插空格
    family = re.sub(r"(?<=[0-9])(?=[A-Za-z])", " ", family)  # 数字→字母边界插空格
    return " ".join(family.split())


def _family_from_postscript_name(value: Any) -> str | None:
    """Recover an Office family from a styled PostScript font name.

    从带样式的 PostScript 字体名中还原出 Office 字体族名。
    做法：按 "-"/"_" 分段，从尾部剥离样式记号；若确实剥离过样式才认为有效，
    再做 Roman 尾缀处理与可读化。剥不掉样式则返回 None（交给别的规则）。
    """

    name = _normalized_pdf_font_name(value)
    parts = re.split(r"[-_]", name)
    removed_style = False
    # 从尾部逐段剥离样式记号（如 -Bold、-Italic）。
    while len(parts) > 1 and _is_postscript_style_name(parts[-1]):
        parts.pop()
        removed_style = True
    if not removed_style:
        return None
    root = "-".join(parts).strip("-_")
    # "XxxRoman" 通常是常规体标注；除 TimesNewRoman 外去掉 Roman 尾缀。
    if root.endswith("Roman") and not root.startswith("TimesNewRoman"):
        root = root[: -len("Roman")]
    family = _humanize_postscript_family(root)
    return family or None


def _font_prefix_score(left: str, right: str) -> int:
    """Return an exact/longest-prefix score without fuzzy family guessing.

    计算两个字体名的“精确/最长前缀”匹配得分，不做模糊猜测。
    完全相同得极高分(1_000_000+长度)；一方是另一方前缀则得较短名长度；否则 0。
    """

    first = _normalized_pdf_font_name(left)
    second = _normalized_pdf_font_name(right)
    if not first or not second:
        return 0
    if first == second:
        return 1_000_000 + len(first)
    if first.startswith(second) or second.startswith(first):
        return min(len(first), len(second))
    return 0


def _is_standard_font_name(value: Any) -> bool:
    # 判断是否为标准字体（Times/Arial/Helvetica/Courier/Symbol 等）。
    # 标准字体豁免于子集 cmap 告警（其字形映射是公认可信的）。
    name = _normalized_pdf_font_name(value)
    return any(pattern.search(name) for pattern in _STANDARD_FONT_PATTERNS)


def _family_from_embedded_name(value: Any) -> str | None:
    """Return a usable family while discarding subset/style-only names.

    从嵌入字体的内部名中提取可用族名，丢弃仅含子集/样式的无效名。
    做法：剥离尾部样式词；若剩余为空或仍是纯样式词则返回 None。
    """

    name = _normalized_pdf_font_name(value)
    if not name or name.casefold() in {"(null)", "null"}:
        return None
    words = name.split()
    # 从尾部剥离样式词（去掉连字符后比对 _STYLE_WORDS）。
    while words and words[-1].replace("-", "").casefold() in _STYLE_WORDS:
        words.pop()
    family = " ".join(words).strip()
    if not family or family.casefold() in _STYLE_WORDS:
        return None
    return family


def _reverse_cmap(buffer: bytes) -> tuple[dict[int, int], list[int], str]:
    """Build only unambiguous glyph-id to Unicode mappings.

    仅构建“无歧义”的 字形ID→Unicode 反向映射（用于后续字符修复）。

    FontTools is intentionally optional.  Without it, glyphs are still audited
    with PyMuPDF and uncertain text is surfaced to review instead of guessed.

    fontTools 有意设为可选：没有它时，字形仍会用 PyMuPDF 审计，不确定的文本
    交由人工复核而非猜测。
    返回：(唯一反向映射 gid->codepoint, 有歧义的 gid 列表, 状态字符串)。
    """

    if TTFont is None:
        return {}, [], "fonttools_unavailable"
    try:
        font = TTFont(BytesIO(buffer), lazy=True)
        try:
            # 收集每个字形ID 对应的所有 Unicode 码点（可能一对多）。
            by_gid: dict[int, set[int]] = defaultdict(set)
            cmap_table = font.get("cmap")
            for table in getattr(cmap_table, "tables", []):
                if not table.isUnicode():
                    continue
                for codepoint, glyph_name in table.cmap.items():
                    try:
                        glyph_id = int(font.getGlyphID(glyph_name))
                    except Exception:
                        continue
                    by_gid[glyph_id].add(int(codepoint))
        finally:
            font.close()
    except Exception as exc:
        return {}, [], f"{type(exc).__name__}: {exc}"
    # 只保留“一个字形恰好对应一个码点”的项，作为可信反向映射。
    reverse = {
        glyph_id: next(iter(codepoints))
        for glyph_id, codepoints in by_gid.items()
        if len(codepoints) == 1
    }
    # 一个字形对应多个码点的情况有歧义，仅记录 gid 供审计。
    ambiguous = sorted(
        glyph_id for glyph_id, codepoints in by_gid.items() if len(codepoints) > 1
    )
    return reverse, ambiguous, "ready"


def _embedded_font_inventory(
    document: fitz.Document, page: fitz.Page
) -> list[dict[str, Any]]:
    """Load each page font xref once, retaining private runtime helpers.

    为页面上每个字体 xref 建立一次“字体清单”记录，并保留私有运行期辅助对象
    （以 "_" 开头的键，如 _font/_reverse_cmap，不对外序列化）。
    每条记录含：xref、扩展名、子类型、PDF 名、族名、编码、是否标准字体豁免，
    以及（若字体嵌入）字形数、程序哈希、反向 cmap 等。
    """

    records: list[dict[str, Any]] = []
    seen: set[int] = set()
    # page.get_fonts(full=True) 返回本页引用的每个字体条目。
    for row in page.get_fonts(full=True):
        xref = int(row[0])
        if xref in seen:  # 同一 xref 只处理一次
            continue
        seen.add(xref)
        full_name = str(row[3] or "")
        pdf_font = _normalized_pdf_font_name(full_name)
        if not pdf_font and str(row[2]) == "Type3":
            pdf_font = "Unnamed-T3"  # MuPDF's rawdict/texttrace alias
        record: dict[str, Any] = {
            "xref": xref,
            "extension": str(row[1] or ""),
            "subtype": str(row[2] or ""),
            "pdf_full_name": full_name,
            "pdf_font": pdf_font,
            "resource_name": str(row[4] or ""),
            "encoding": str(row[5] or ""),
            "referencer_xref": int(row[6]) if len(row) > 6 else None,
            "standard_font_exempt": _is_standard_font_name(pdf_font),
        }
        try:
            # 抽取嵌入字体程序（字节缓冲）；未嵌入则抛错走 except 分支。
            _, _, _, buffer = document.extract_font(xref)
            if not buffer:
                raise ValueError("font program is not embedded")
            embedded = fitz.Font(fontbuffer=buffer)
            embedded_name = str(embedded.name or "").strip()
            reverse, ambiguous_gids, reverse_status = _reverse_cmap(buffer)
            family = _family_from_embedded_name(embedded_name)
            record.update(
                {
                    "status": "loaded",
                    "embedded_name": embedded_name,
                    "powerpoint_family": family,
                    "glyph_count": int(embedded.glyph_count),
                    "font_program_sha256": sha256(buffer).hexdigest(),  # 字体程序指纹
                    "reverse_cmap_status": reverse_status,
                    "reverse_cmap_count": len(reverse),
                    "ambiguous_reverse_glyph_ids": ambiguous_gids,
                    "_font": embedded,          # 私有：PyMuPDF 字体对象（用于 has_glyph 查询）
                    "_reverse_cmap": reverse,   # 私有：唯一反向 cmap（用于字符修复）
                }
            )
        except Exception as exc:
            # 字体未嵌入或加载失败：记为 unavailable，后续字符将无法据此校验/修复。
            record.update(
                {
                    "status": "unavailable",
                    "message": f"{type(exc).__name__}: {exc}",
                    "embedded_name": None,
                    "powerpoint_family": None,
                    "glyph_count": None,
                    "reverse_cmap_status": "unavailable",
                    "reverse_cmap_count": 0,
                    "ambiguous_reverse_glyph_ids": [],
                    "_font": None,
                    "_reverse_cmap": {},
                }
            )
        records.append(record)
    return records


def _public_font_record(record: Mapping[str, Any]) -> dict[str, Any]:
    # 过滤掉私有键（"_" 开头），得到可对外/可序列化的字体记录。
    return {key: value for key, value in record.items() if not key.startswith("_")}


def _resolve_font_records(
    font_name: Any, records: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Resolve rawdict/texttrace names by exact name, then longest prefix.

    根据字体名，把 rawdict/texttrace 里的名字解析到字体清单记录：先精确匹配，
    再用最长前缀匹配（得分需 >= 8）。

    PyMuPDF does not expose the font xref on a rawdict span.  When several
    subset programs share the same base name, the result must remain explicit
    and ambiguous; downstream glyph checks use the union and never invent an
    xref.

    PyMuPDF 不在 rawdict span 上暴露字体 xref；当多个子集程序共享同一基名时，
    结果必须明确标注为“有歧义”，下游字形校验使用候选并集，绝不臆造 xref。
    返回：含 query/method/status/候选 xref 列表/选中 xref/私有候选记录 的字典。
    """

    query = _normalized_pdf_font_name(font_name)
    # 先尝试精确匹配（pdf_font 完全相等）。
    exact = [record for record in records if record.get("pdf_font") == query]
    if exact:
        candidates = exact
        method = "exact"
    else:
        # 否则按最长前缀打分，取最高分且 >= 8 的候选。
        scored = [
            (_font_prefix_score(query, str(record.get("pdf_font", ""))), record)
            for record in records
        ]
        best = max((score for score, _ in scored), default=0)
        candidates = [record for score, record in scored if score == best and score >= 8]
        method = "longest_prefix" if candidates else "unmatched"
    unique_xrefs = sorted({int(record["xref"]) for record in candidates})
    # 状态：唯一(unique)/有歧义(ambiguous)/未匹配(unmatched)。
    status = (
        f"{method}_unique"
        if len(unique_xrefs) == 1
        else f"{method}_ambiguous"
        if unique_xrefs
        else "unmatched"
    )
    return {
        "query": query,
        "method": method,
        "status": status,
        "candidate_xrefs": unique_xrefs,
        # 仅当唯一命中时才给出 selected_xref，否则为 None（不猜）。
        "selected_xref": unique_xrefs[0] if len(unique_xrefs) == 1 else None,
        "_candidates": candidates,
    }


def _canonical_font_name(value: Any, embedded_aliases: Mapping[str, str] | None = None) -> str:
    # Known PDF families outrank possibly truncated embedded names. Normalize
    # embedded aliases as well; returning them verbatim can force sans fallback.
    name = _normalized_pdf_font_name(value)
    aliases = {
        "ArialMT": "Arial",
        "Arial-BoldMT": "Arial",
        "Arial-ItalicMT": "Arial",
        "Arial-BoldItalicMT": "Arial",
        "Helvetica": "Arial",
        "Helvetica-Bold": "Arial",
        "Helvetica-Oblique": "Arial",
        "Helvetica-BoldOblique": "Arial",
        "Times-Roman": "Times New Roman",
        "Times-Bold": "Times New Roman",
        "Times-Italic": "Times New Roman",
        "Times-BoldItalic": "Times New Roman",
        "Courier": "Courier New",
        "Courier-Bold": "Courier New",
        "Courier-Oblique": "Courier New",
        "Courier-BoldOblique": "Courier New",
    }
    # Some PyMuPDF builds truncate the 31-character PostScript name to
    # ``TimesNewRomanPS-BoldItal``.  The stable family prefix is sufficient;
    # bold/italic continue to come from the span flags.
    # 部分 PyMuPDF 会把 31 字符的 PostScript 名截断（如 TimesNewRomanPS-BoldItal），
    # 用稳定的族名前缀即可判定族；粗体/斜体仍由 span 的 flags 决定。
    if name.startswith("TimesNewRomanPS"):
        return "Times New Roman"
    if name.startswith("Arial"):
        return "Arial"
    if name in aliases:
        return aliases[name]
    if re.fullmatch(r"CM(?:R|BX|B|TI|SL|BXTI)\d+", name, re.IGNORECASE):
        return "Latin Modern Roman"
    if re.fullmatch(r"CMSS(?:BX|I)?\d+", name, re.IGNORECASE):
        return "Latin Modern Sans"
    if re.fullmatch(r"CMTT\d+", name, re.IGNORECASE):
        return "Latin Modern Mono"
    if embedded_aliases and name in embedded_aliases:
        return _canonical_font_name(embedded_aliases[name])
    postscript_family = _family_from_postscript_name(name)
    if postscript_family:
        return postscript_family
    return name or "Arial"


def _resolved_powerpoint_family(
    font_name: Any, resolution: Mapping[str, Any]
) -> str:
    # 决定最终写入 PPTX 的字体族名。
    # 若设置环境变量禁用字体族映射，则直接用归一化后的 PDF 名（兜底 Arial）。
    if os.environ.get("PDF2PPTX_DISABLE_FONT_FAMILY_MAPPING", "").lower() in {
        "1",
        "true",
        "yes",
    }:
        return _normalized_pdf_font_name(font_name) or "Arial"
    # 收集候选记录里从嵌入名解析出的族名；若唯一，则据此建立别名再规范化。
    families = {
        str(record.get("powerpoint_family"))
        for record in resolution.get("_candidates", [])
        if record.get("powerpoint_family")
    }
    aliases = (
        {_normalized_pdf_font_name(font_name): next(iter(families))}
        if len(families) == 1
        else None
    )
    return _canonical_font_name(font_name, aliases)


def _trace_bucket(origin: Sequence[float]) -> tuple[int, int]:
    # 把一个原点坐标量化到分桶格子（按 _TRACE_BUCKET_PT 取整），用于邻域快速索引。
    return (
        int(round(float(origin[0]) / _TRACE_BUCKET_PT)),
        int(round(float(origin[1]) / _TRACE_BUCKET_PT)),
    )


def _visible_trace_char_index(
    page: fitz.Page, font_records: Sequence[Mapping[str, Any]]
) -> dict[tuple[int, int], list[dict[str, Any]]]:
    # 用 page.get_texttrace() 建立“可见字形”的空间索引：key 为原点分桶，value 为字形项列表。
    # 每个字形项含字体、字体解析、字号、unicode、字形ID、原点、bbox、序号，供后续
    # 与 rawdict 字符做几何对齐匹配（用于字符可信度审计与修复）。
    index: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for trace in page.get_texttrace():
        # type==3 是不可见文本渲染模式；opacity<=0 也不可见，都跳过。
        if int(trace.get("type", 0)) == 3 or float(trace.get("opacity", 1.0)) <= 0:
            continue
        trace_font = _normalized_pdf_font_name(trace.get("font"))
        trace_resolution = _resolve_font_records(trace_font, font_records)
        for unicode_value, glyph_id, origin, bbox in trace.get("chars", []):
            item = {
                "font": trace_font,
                "font_resolution": {
                    key: value
                    for key, value in trace_resolution.items()
                    if not key.startswith("_")  # 仅保留可序列化字段
                },
                "size": float(trace.get("size", 0.0)),
                "unicode": int(unicode_value),
                "glyph_id": int(glyph_id),
                "origin": [float(origin[0]), float(origin[1])],
                "bbox": [float(value) for value in bbox],
                "seqno": int(trace.get("seqno", -1)),
            }
            index[_trace_bucket(item["origin"])].append(item)
    return index


def _match_trace_character(
    character: Mapping[str, Any],
    *,
    font_name: str,
    font_size: float,
    font_resolution: Mapping[str, Any],
    trace_index: Mapping[tuple[int, int], Sequence[Mapping[str, Any]]],
) -> tuple[dict[str, Any] | None, str]:
    # 把一个 rawdict 字符与可见字形索引 (trace_index) 做几何+字体对齐匹配。
    # 返回：(匹配到的字形项 或 None, 状态字符串)。
    origin = [float(value) for value in character.get("origin", [0.0, 0.0])]
    center = _trace_bucket(origin)
    candidates: list[Mapping[str, Any]] = []
    # 搜索该原点所在桶及其 3x3 邻域，收集几何/字体都相容的候选字形。
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for item in trace_index.get((center[0] + dx, center[1] + dy), []):
                # 字体相容：候选 xref 集合有交集；否则回退到前缀分数 >= 8。
                raw_xrefs = set(font_resolution.get("candidate_xrefs", []))
                trace_xrefs = set(
                    item.get("font_resolution", {}).get("candidate_xrefs", [])
                )
                resolved_compatible = bool(raw_xrefs and trace_xrefs and raw_xrefs & trace_xrefs)
                if not resolved_compatible and _font_prefix_score(
                    font_name, str(item.get("font", ""))
                ) < 8:
                    continue
                # 几何相容：原点 x/y 与字号都需在容差内。
                item_origin = item.get("origin", [0.0, 0.0])
                if (
                    abs(float(item_origin[0]) - origin[0]) > _TRACE_ORIGIN_TOLERANCE_PT
                    or abs(float(item_origin[1]) - origin[1]) > _TRACE_ORIGIN_TOLERANCE_PT
                    or abs(float(item.get("size", 0.0)) - font_size)
                    > _TRACE_SIZE_TOLERANCE_PT
                ):
                    continue
                candidates.append(item)
    # 用 (字形ID, 字体, 序号) 作为字形身份，判断候选是否本质唯一。
    identities = {
        (
            int(item.get("glyph_id", -1)),
            str(item.get("font", "")),
            int(item.get("seqno", -1)),
        )
        for item in candidates
    }
    if len(candidates) == 1:
        return dict(candidates[0]), "matched"  # 唯一命中
    glyph_ids = {identity[0] for identity in identities}
    # 多个候选但字形ID 一致（重复绘制的等价字形），也视为匹配成功。
    if candidates and len(glyph_ids) == 1:
        # Coverage must be later than every equivalent occurrence, never just
        # the first copy of a glyph which may have been painted again on top.
        return dict(max(candidates, key=lambda item: int(item.get("seqno", -1)))), "matched_equivalent_duplicates"
    # 无候选 -> not_found；多候选且字形不一致 -> ambiguous（有歧义，不采用）。
    return None, "not_found" if not candidates else "ambiguous"


def _character_codepoint(character: str) -> str:
    # 把单字符格式化为 "U+XXXX" 码点串，用于审计记录。
    return f"U+{ord(character):04X}"


def _audit_and_repair_span(
    span: Mapping[str, Any],
    *,
    object_id: str,
    source_span_index: int,
    font_records: Sequence[Mapping[str, Any]],
    trace_index: Mapping[tuple[int, int], Sequence[Mapping[str, Any]]],
) -> tuple[str, dict[str, Any]]:
    """Repair only uniquely reversible glyph mappings and audit the rest.

    对一个 span 逐字符做“字形映射审计与修复”：只在“唯一可逆”时才自动改字，其余
    一律记入 unreliable（不可靠）清单，绝不猜测。
    流程：解析字体候选 -> 判断标准豁免/是否全部候选已加载 -> 逐字符匹配可见字形 ->
    校验候选嵌入字体是否含该字形 -> 不一致时尝试用唯一反向 cmap 恢复。
    返回：(修复后的整段文本, 该 span 的审计记录字典)。
    """

    font_name = _normalized_pdf_font_name(span.get("font"))
    resolution = _resolve_font_records(font_name, font_records)
    candidates = list(resolution.get("_candidates", []))
    # 候选中已成功加载字体程序的记录。
    loaded = [record for record in candidates if record.get("_font") is not None]
    # 是否所有候选都已加载（否则无法完整校验，倾向记为不可靠）。
    all_candidates_loaded = bool(candidates) and len(loaded) == len(candidates)
    # 标准字体豁免：字体名是标准字体，或全部候选都标记豁免。
    standard_exempt = _is_standard_font_name(font_name) or bool(
        candidates and all(bool(record.get("standard_font_exempt")) for record in candidates)
    )
    # 仅当解析唯一且恰好一个已加载候选时，才选定用于反向 cmap 修复的字体。
    selected = (
        loaded[0]
        if resolution.get("selected_xref") is not None and len(loaded) == 1
        else None
    )
    repaired_characters: list[str] = []
    repairs: list[dict[str, Any]] = []       # 自动修复记录
    unreliable: list[dict[str, Any]] = []    # 不可靠字符记录
    trace_matches = 0
    trace_misses = 0
    paint_seqnos: set[int] = set()
    painted_character_boxes: list[list[float]] = []
    unmatched_painted_characters = 0
    for character_index, raw_character in enumerate(span.get("chars", [])):
        value = str(raw_character.get("c", ""))
        if not value:
            continue
        if len(value) != 1:
            unmatched_painted_characters += 1
            # A rawdict character should identify one Unicode code point.  Keep
            # malformed/expanded values verbatim, but do not feed them to
            # ``ord`` or pretend a single trace glyph proves the whole string.
            # 正常一个 rawdict 字符应对应单个码点。非单码点值原样保留，但不喂给 ord，
            # 也不用单个字形去证明整串，直接记为不可靠。
            repaired_characters.append(value)
            unreliable.append(
                {
                    "character_index": character_index,
                    "raw_codepoints": [
                        _character_codepoint(character) for character in value
                    ],
                    "trace_glyph_id": None,
                    "trace_match_status": "not_attempted",
                    "candidate_glyph_ids": {},
                    "candidate_xrefs": resolution.get("candidate_xrefs", []),
                    "reason": "raw_character_is_not_one_codepoint",
                }
            )
            continue
        # 与可见字形做几何/字体匹配。
        trace, trace_status = _match_trace_character(
            raw_character,
            font_name=font_name,
            font_size=float(span.get("size", 0.0)),
            font_resolution=resolution,
            trace_index=trace_index,
        )
        if trace is None:
            trace_misses += 1
            if not value.isspace():
                unmatched_painted_characters += 1
        else:
            trace_matches += 1
            if trace.get("seqno") is not None:
                paint_seqnos.add(int(trace["seqno"]))
            if not value.isspace() and len(trace.get("bbox", [])) == 4:
                painted_character_boxes.append(list(trace["bbox"]))
        output = value
        raw_codepoint = ord(value)
        # 记录每个已加载候选字体是否含该码点对应的字形（has_glyph 返回字形ID，0 表示无）。
        candidate_glyph_ids: dict[str, int] = {}
        for record in loaded:
            try:
                candidate_glyph_ids[str(record["xref"])] = int(
                    record["_font"].has_glyph(raw_codepoint)
                )
            except Exception:
                candidate_glyph_ids[str(record["xref"])] = 0

        # A PDF space advances the text matrix but commonly has no painted
        # glyph and therefore no texttrace record or embedded glyph id.  It is
        # semantically trustworthy as whitespace without pretending that it
        # matched a visible glyph.
        # PDF 里的空格只推进文本矩阵，通常没有实际绘制的字形，因而没有 trace 记录，
        # 也没有嵌入字形ID。它作为空白语义可信，无需假装匹配到了可见字形。
        unpainted_whitespace = value.isspace() and trace is None
        if not standard_exempt and not unpainted_whitespace and not all_candidates_loaded:
            # 非豁免、非空白、且候选未全部加载：无法可靠校验，记为不可靠。
            unreliable.append(
                {
                    "character_index": character_index,
                    "raw_codepoint": _character_codepoint(value),
                    "trace_glyph_id": int(trace["glyph_id"]) if trace is not None else None,
                    "trace_codepoint": f"U+{int(trace['unicode']):04X}" if trace is not None else None,
                    "trace_match_status": trace_status,
                    "candidate_glyph_ids": candidate_glyph_ids,
                    "candidate_xrefs": resolution.get("candidate_xrefs", []),
                    "reason": (
                        "font_resolution_unmatched"
                        if not candidates
                        else "embedded_font_program_unavailable"
                    ),
                }
            )
        elif not standard_exempt and not unpainted_whitespace:
            # 可以校验：比较可见字形ID 与候选字体中该码点的字形ID 是否一致。
            trace_gid = int(trace["glyph_id"]) if trace is not None else None
            # 失配判定：有 trace 时看是否有候选字形ID 等于 trace_gid；
            # 无 trace 时看是否所有候选都不含该码点。
            mismatch = (
                not any(glyph_id == trace_gid for glyph_id in candidate_glyph_ids.values())
                if trace_gid is not None
                else bool(loaded) and not any(candidate_glyph_ids.values())
            )
            if mismatch:
                # 失配时尝试用选定字体的“唯一反向 cmap”从可见字形ID 反查真实码点。
                recovered_codepoint = (
                    selected.get("_reverse_cmap", {}).get(trace_gid)
                    if selected is not None and trace_gid is not None
                    else None
                )
                recovered_character = (
                    chr(int(recovered_codepoint))
                    if recovered_codepoint is not None
                    and 0 <= int(recovered_codepoint) <= 0x10FFFF
                    else None
                )
                recovered_gid = 0
                if recovered_character is not None:
                    # 反查后再正向验证：恢复码点在选定字体里的字形ID 应等于 trace_gid。
                    try:
                        recovered_gid = int(
                            selected["_font"].has_glyph(int(recovered_codepoint))
                        )
                    except Exception:
                        recovered_gid = 0
                if (
                    recovered_character is not None
                    and _valid_xml_character(recovered_character)
                    and recovered_gid == trace_gid  # 双向一致才接受修复
                ):
                    output = recovered_character
                    repairs.append(
                        {
                            "character_index": character_index,
                            "raw_codepoint": _character_codepoint(value),
                            "recovered_codepoint": _character_codepoint(output),
                            "trace_glyph_id": trace_gid,
                            "font_xref": int(selected["xref"]),
                        }
                    )
                else:
                    # 无法唯一恢复：记为不可靠，交审计/裁图保真处理。
                    unreliable.append(
                        {
                            "character_index": character_index,
                            "raw_codepoint": _character_codepoint(value),
                            "trace_glyph_id": trace_gid,
                            "trace_match_status": trace_status,
                            "trace_codepoint": f"U+{int(trace['unicode']):04X}" if trace is not None else None,
                            "candidate_glyph_ids": candidate_glyph_ids,
                            "candidate_xrefs": resolution.get("candidate_xrefs", []),
                            "reason": (
                                "reverse_cmap_not_unique_or_missing"
                                if trace_gid is not None
                                else "raw_unicode_missing_from_all_embedded_candidates"
                            ),
                        }
                    )
        repaired_characters.append(output)

    # 剔除私有键，得到可对外的字体解析信息。
    public_resolution = {
        key: value for key, value in resolution.items() if not key.startswith("_")
    }
    return "".join(repaired_characters), {
        "object_id": object_id,
        "source_span_index": source_span_index,
        "bbox": [float(value) for value in span.get("bbox", [])],
        "source_pdf_font": font_name,
        "source_font_subtypes": sorted({str(r.get("subtype", "")) for r in candidates}),
        "powerpoint_family": _resolved_powerpoint_family(font_name, resolution),
        "font_resolution": public_resolution,
        "standard_font_exempt": standard_exempt,
        "trace_match_count": trace_matches,
        "trace_miss_count": trace_misses,
        "source_paint_seqnos": sorted(paint_seqnos),
        "source_painted_character_boxes": painted_character_boxes,
        "unmatched_painted_character_count": unmatched_painted_characters,
        "auto_repairs": repairs,
        "unreliable_characters": unreliable,
    }


def _rgb_hex(color: Any) -> str:
    # 把 PDF 颜色（可能是打包的整数、灰度浮点、或 RGB 列表）转成 "#RRGGBB" 十六进制串。
    if isinstance(color, int) and color > 1:
        # 已打包的 24 位整数颜色，直接取低 24 位。
        return f"#{color & 0xFFFFFF:06X}"
    if isinstance(color, (int, float)):
        channels = [float(color)] * 3  # 单个浮点视为灰度，复制到三通道
    else:
        channels = list(color or [0.0, 0.0, 0.0])
        if len(channels) == 1:
            channels *= 3
    channels = (channels + [0.0, 0.0, 0.0])[:3]  # 补齐/截断到恰好 3 通道
    # 每通道从 0..1 归一化值映射到 0..255 并夹紧。
    values = [max(0, min(255, int(round(float(channel) * 255)))) for channel in channels]
    return "#" + "".join(f"{value:02X}" for value in values)


def _rounded_rectangle_interiors(items: Sequence[Any]) -> list[fitz.Rect]:
    """Proven interior strips of an axis-aligned four-corner rounded box.

    Do not use the outer bbox: its corner cutouts do not cover text. Require a
    continuous alternating line/cubic loop, four distinct axis-aligned sides,
    and corner controls confined to their endpoint rectangles.
    """
    if len(items) != 8 or sorted(item[0] for item in items) != ['c'] * 4 + ['l'] * 4:
        return []
    eps = 0.001
    for i, item in enumerate(items):
        following = items[(i + 1) % len(items)]
        if item[0] == following[0] or abs(fitz.Point(item[-1]) - fitz.Point(following[1])) > eps:
            return []
        if item[0] == 'c':
            a, b = fitz.Point(item[1]), fitz.Point(item[-1])
            corner = fitz.Rect(min(a.x,b.x)-eps, min(a.y,b.y)-eps,
                               max(a.x,b.x)+eps, max(a.y,b.y)+eps)
            if abs(a.x-b.x) < eps or abs(a.y-b.y) < eps or not all(
                corner.contains(fitz.Point(point)) for point in item[2:4]
            ):
                return []
    horizontal, vertical = [], []
    for item in items:
        if item[0] != 'l':
            continue
        a, b = fitz.Point(item[1]), fitz.Point(item[2])
        if abs(a.y-b.y) <= eps and abs(a.x-b.x) > eps:
            horizontal.append((a.y, min(a.x,b.x), max(a.x,b.x)))
        elif abs(a.x-b.x) <= eps and abs(a.y-b.y) > eps:
            vertical.append((a.x, min(a.y,b.y), max(a.y,b.y)))
        else:
            return []
    if len(horizontal) != 2 or len(vertical) != 2:
        return []
    top, bottom = sorted(horizontal)
    left, right = sorted(vertical)
    if not (left[0] < max(top[1],bottom[1]) < min(top[2],bottom[2]) < right[0]
            and top[0] < max(left[1],right[1]) < min(left[2],right[2]) < bottom[0]):
        return []
    # The two central strips exclude all four cubic corner regions.
    return [fitz.Rect(max(top[1],bottom[1]), top[0], min(top[2],bottom[2]), bottom[0]),
            fitz.Rect(left[0], max(left[1],right[1]), right[0], min(left[2],right[2]))]


def _opaque_rectangle_covers(page: fitz.Page, *, extended_shapes: bool = True) -> list[tuple[int, fitz.Rect]]:
    """Conservative occlusion evidence, respecting the PDF's clip stack.

    Bounding boxes of arbitrary paths are NOT coverage masks. Rectangles and
    proven interior strips of rounded rectangles are accepted. Only explicit
    opacity-one, Normal, non-knockout groups preserve this proof; unknown
    groups, transparent groups and unrecognized clips disable it.
    """
    active: list[tuple[int, fitz.Rect | None]] = []
    covers = []
    for drawing in page.get_drawings(extended=True):
        level = int(drawing.get("level", 0))
        active = [(depth, box) for depth, box in active if depth < level]
        kind = drawing.get("type")
        items = drawing.get("items", [])
        rectangle = fitz.Rect(items[0][1]) if len(items) == 1 and items[0][0] == "re" else None
        if kind in {"clip", "group"}:
            safe_group = (extended_shapes and kind == "group"
                          and drawing.get("opacity") == 1.0
                          and drawing.get("blendmode") == "Normal"
                          and drawing.get("knockout") is False)
            active.append((level, rectangle if kind == "clip" else page.rect if safe_group else None))
            continue
        regions = ([rectangle] if rectangle is not None else
                   _rounded_rectangle_interiors(items) if extended_shapes else [])
        if (kind not in {"f", "fs"} or not regions
                or drawing.get("fill") is None
                or float(drawing.get("fill_opacity", 0)) < 1.0
                or any(box is None for _, box in active)):
            continue
        for rectangle in regions:
            rectangle &= page.rect
            for _, box in active:
                rectangle &= box
            if not rectangle.is_empty and drawing.get("seqno") is not None:
                covers.append((int(drawing["seqno"]), rectangle))
    return covers


def _split_span_baselines(
    span: Mapping[str, Any], direction: Sequence[float]
) -> list[dict[str, Any]]:
    """Do not turn overlapping rows merged by MuPDF into horizontal tracking.

    A rawdict span can contain several painted baselines (e.g. stacked tick
    labels). Partition only on measured perpendicular displacement; kerning,
    horizontal gaps and a genuinely rotated baseline remain untouched.
    """
    characters = span.get("chars", [])
    length = math.hypot(*direction[:2])
    if len(characters) < 2 or length < 1e-9 or any(
        len(char.get("origin", ())) != 2 or len(char.get("bbox", ())) != 4
        for char in characters
    ):
        return [dict(span)]
    dx, dy = float(direction[0]) / length, float(direction[1]) / length
    tolerance = max(0.05, float(span.get("size", 10)) * 0.06)
    groups: list[list[dict[str, Any]]] = []
    baseline = None
    for char in characters:
        x, y = char["origin"]
        perpendicular = -dy * float(x) + dx * float(y)
        if baseline is None or abs(perpendicular - baseline) > tolerance:
            groups.append([])
            baseline = perpendicular
        groups[-1].append(char)
    if len(groups) == 1:
        return [dict(span)]
    return [
        {**span, "chars": chars, "origin": chars[0]["origin"],
         "bbox": [min(c["bbox"][0] for c in chars), min(c["bbox"][1] for c in chars),
                  max(c["bbox"][2] for c in chars), max(c["bbox"][3] for c in chars)]}
        for chars in groups
    ]


def native_text_objects(pdf_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Create one editable text object per visible, audited rawdict span.

    管线主入口：为 PDF 第一页每个“可见且经审计”的 rawdict span 生成一个可编辑的
    Scene 文本对象。同时产出统计与字形审计报告（含自动修复/不可靠映射记录）。
    返回：(文本对象列表, 汇总报告字典)。
    """

    objects: list[dict[str, Any]] = []
    # 各类计数器：源 span 数、跳过的不可见 span/字符数、代理项跳过数、清洗数等。
    source_text_span_count = 0
    skipped_invisible_span_count = 0
    skipped_invisible_character_count = 0
    skipped_surrogate_span_count = 0
    sanitized_span_count = 0
    removed_invalid_character_count = 0
    glyph_span_records: list[dict[str, Any]] = []
    auto_repair_records: list[dict[str, Any]] = []
    unreliable_mapping_records: list[dict[str, Any]] = []
    with fitz.open(pdf_path) as document:
        page = document[0]  # 仅处理第一页
        # 预建字体清单与可见字形空间索引。
        font_records = _embedded_font_inventory(document, page)
        trace_index = _visible_trace_char_index(page, font_records)
        rectangle_covers = _opaque_rectangle_covers(page)
        source_span_count = 0
        for block in page.get_text("rawdict").get("blocks", []):
            if block.get("type") != 0:  # type 0 才是文本块，跳过图片块
                continue
            for line in block.get("lines", []):
                # MuPDF page coordinates and DrawingML are both y-down:
                # clockwise positive. Do not negate the baseline angle.
                direction = line.get("dir", [1.0, 0.0])
                rotation = math.degrees(
                    math.atan2(float(direction[1]), float(direction[0]))
                )
                line_span_start = source_text_span_count
                source_text_span_count += len(line.get("spans", []))
                baseline_spans = (
                    (index, part, split)
                    for index, original in enumerate(line.get("spans", []))
                    for part, split in enumerate(_split_span_baselines(original, direction))
                )
                for line_span_index, part_index, span in baseline_spans:
                    source_span_index = line_span_start + line_span_index
                    raw_text = "".join(str(char.get("c", "")) for char in span.get("chars", []))
                    # PyMuPDF deliberately includes PDF text rendering mode 3
                    # (invisible/search text) in rawdict. Recent releases expose
                    # that fact as alpha=0. Repainting those spans makes OCR or
                    # accessibility text visible on top of the source's outlined
                    # glyph paths. It also duplicates formula overlays.
                    # rawdict 会包含渲染模式 3（不可见/检索层）文本，新版以 alpha=0 表示。
                    # 若重绘会把 OCR/无障碍文本盖在原轮廓字形上并重复公式叠层，故跳过。
                    if span.get("alpha") is not None and int(span["alpha"]) == 0:
                        skipped_invisible_span_count += 1
                        skipped_invisible_character_count += len(raw_text)
                        continue
                    object_id = f"NATIVE_TEXT_{source_span_index:04d}"
                    if part_index:
                        object_id += f"_PART{part_index:03d}"
                    # 字形审计与逐字符修复。
                    repaired_text, glyph_record = _audit_and_repair_span(
                        span,
                        object_id=object_id,
                        source_span_index=source_span_index,
                        font_records=font_records,
                        trace_index=trace_index,
                    )
                    glyph_record["source_span_part_index"] = part_index
                    source_seqno = (
                        max(glyph_record["source_paint_seqnos"])
                        if glyph_record["source_paint_seqnos"]
                        and not glyph_record["unmatched_painted_character_count"] else None
                    )
                    source_box = fitz.Rect(span["bbox"]) & page.rect
                    occluder_seqno = next((
                        seqno for seqno, box in rectangle_covers
                        if source_seqno is not None and seqno > source_seqno
                        and not source_box.is_empty and (
                            box.contains(source_box) or any(
                                not fitz.Rect(painted_box).is_empty
                                and box.contains(fitz.Rect(painted_box))
                                for painted_box in glyph_record["source_painted_character_boxes"]
                            )
                        )
                    ), None)
                    glyph_span_records.append(glyph_record)
                    if glyph_record["auto_repairs"]:
                        auto_repair_records.append(glyph_record)
                    if glyph_record["unreliable_characters"]:
                        unreliable_mapping_records.append(glyph_record)
                    # 剔除 XML 非法码点。
                    text, removed = sanitize_text(repaired_text)
                    if removed:
                        sanitized_span_count += 1
                        removed_invalid_character_count += removed
                    if not text:
                        # 清洗后为空：若确有移除（如孤立代理项）记为 surrogate 跳过。
                        if removed:
                            skipped_surrogate_span_count += 1
                        continue
                    font = str(span.get("font", ""))
                    flags = int(span.get("flags", 0))
                    # 粗体/斜体：优先看 span flags 位（16=bold, 2=italic），否则看字体名关键字。
                    normalized_font = _normalized_pdf_font_name(font)
                    bold = bool(flags & 16) or "bold" in font.lower() or bool(
                        re.fullmatch(r"CM(?:BX(?:TI)?|B|SSBX)\d+", normalized_font, re.I)
                    )
                    italic = bool(flags & 2) or "italic" in font.lower() or bool(
                        re.fullmatch(r"CM(?:TI|SL|BXTI|SSI)\d+", normalized_font, re.I)
                    )
                    family = str(glyph_record["powerpoint_family"])
                    # 计算稳定的单行几何（基线补偿 + 字距补偿）。
                    bbox, text_layout = _native_text_layout(
                        span,
                        text,
                        family=family,
                        bold=bold,
                        italic=italic,
                        direction=direction,
                    )
                    objects.append(
                        {
                            "id": object_id,
                            "type": "text",
                            "space": "page",
                            "bbox": bbox,
                            "z": float(source_span_count),  # 叠放次序（按可见顺序）
                            "source_paint_seqno": source_seqno,
                            "source_occluded_by_rect_seqno": occluder_seqno,
                            "text": text,
                            # Keep the pre-repair source text for downstream
                            # consumers, while excluding XML-illegal scalar
                            # values that cannot be serialized safely.
                            # 保留修复前的源文本（同样剔除 XML 非法码点）供下游使用。
                            "source_text_raw": sanitize_text(raw_text)[0],
                            "text_mapping_status": (
                                "unreliable" if glyph_record["unreliable_characters"]
                                else "repaired" if glyph_record["auto_repairs"] else "audited"
                            ),
                            "text_style": {
                                "font": family,
                                "size_pt": float(span.get("size", 10.0)),
                                "bold": bold,
                                "italic": italic,
                                "color": _rgb_hex(span.get("color")),
                                "align": "LEFT",
                                "vertical": "TOP",
                                "margin_pt": 0.0,
                                "word_wrap": False,
                                "source_pdf_font": font,
                                # 字距补偿值（pt），供 PPTX 写出时设置字符间距。
                                "character_spacing_pt": text_layout.get(
                                    "character_spacing_pt", 0.0
                                ),
                                "pdf_text_layout": text_layout,  # 完整布局元信息（基线/度量等）
                            },
                            "rotation": rotation,
                            "source": "input.pdf:get_text(rawdict)",
                        }
                    )
                    source_span_count += 1

    # 汇总自动修复与不可靠映射的字符总数。
    auto_repaired_character_count = sum(
        len(record["auto_repairs"]) for record in auto_repair_records
    )
    unreliable_mapping_character_count = sum(
        len(record["unreliable_characters"])
        for record in unreliable_mapping_records
    )
    return objects, {
        "source_text_span_count": source_text_span_count,
        "source_visible_text_span_count": source_span_count,
        "native_text_object_count": len(objects),
        "additional_baseline_run_count": sum(
            record["source_span_part_index"] > 0 for record in glyph_span_records
        ),
        "skipped_invisible_span_count": skipped_invisible_span_count,
        "skipped_invisible_character_count": skipped_invisible_character_count,
        "skipped_surrogate_span_count": skipped_surrogate_span_count,
        "sanitized_span_count": sanitized_span_count,
        "removed_invalid_character_count": removed_invalid_character_count,
        "embedded_font_aliases": [_public_font_record(record) for record in font_records],
        "glyph_audit": {
            "format": "pdf2pptx-native-text-glyph-audit-v1",
            "fonttools_available": TTFont is not None,
            "visible_span_record_count": len(glyph_span_records),
            "auto_repaired_span_count": len(auto_repair_records),
            "auto_repaired_character_count": auto_repaired_character_count,
            "unreliable_mapping_span_count": len(unreliable_mapping_records),
            "unreliable_mapping_character_count": unreliable_mapping_character_count,
            "auto_repair_records": auto_repair_records,
            "unreliable_mapping_records": unreliable_mapping_records,
        },
        "policy": (
            "nonzero-alpha rawdict spans only; exact/longest-prefix embedded-font resolution; "
            "glyph-id text repair only from a unique reverse cmap; standard PDF/Times/Arial "
            "families are exempt from subset cmap alarms"
        ),
    }


def _fallback_text_snapshot(source: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the semantic text payload beside a visual fallback image.

    为裁图保真图层保留其覆盖的原文本对象快照（文本/源文本/包围盒/样式/旋转），
    用于审计和显式还原；不再把不可靠文字绘制在裁图下方。
    """

    return {
        "id": str(source.get("id", "")),
        "type": "text",
        "text": str(source.get("text", "")),
        "source_text_raw": str(source.get("source_text_raw", source.get("text", ""))),
        "bbox": [float(value) for value in source.get("bbox", [])],
        "text_style": dict(source.get("text_style", {})),
        "rotation": float(source.get("rotation", 0.0)),
        "space": source.get("space", "page"),
        "z": source.get("z", 0.0),
        "text_mapping_status": source.get("text_mapping_status"),
        "source": source.get("source"),
        "source_paint_seqno": source.get("source_paint_seqno"),
        "source_occluded_by_rect_seqno": source.get("source_occluded_by_rect_seqno"),
    }


def rasterize_unreliable_text_spans(
    pdf_path: Path,
    objects: Sequence[Mapping[str, Any]],
    text_report: Mapping[str, Any],
    assets_dir: Path,
    *,
    run_dir: Path,
    scale: float = 6.0,
    padding_pt: float = 0.35,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Replace unreliable text only after its source-PDF crop is committed.

    成功写入裁图后仅移除对应源 ID 的可见文字，防止乱码从裁图边缘露出。
    原文字快照和 source_text_raw 保留在图层元数据中；无法裁图的文字不删除。

    参数：scale 光栅化倍率、padding_pt 裁剪外扩边距；assets_dir 须在 run_dir 内。
    返回：(更新后的对象列表, 裁图图层列表, 报告字典)。
    """

    if scale <= 0:
        raise ValueError("text fallback raster scale must be positive")
    if padding_pt < 0:
        raise ValueError("text fallback padding must be non-negative")
    run_path = Path(run_dir).resolve()
    destination = Path(assets_dir).resolve()
    try:
        # 安全约束：资产目录必须位于 run 目录内，否则拒绝。
        destination.relative_to(run_path)
    except ValueError as exc:
        raise ValueError("text fallback assets must remain inside the run") from exc

    glyph_audit = text_report.get("glyph_audit", {})
    records = glyph_audit.get("unreliable_mapping_records", [])
    # 按 id 建立对象与审计记录的索引。
    object_by_id = {str(item.get("id")): dict(item) for item in objects}
    record_by_id = {str(record.get("object_id")): dict(record) for record in records}
    # A subset math font can map a real formula glyph to ordinary punctuation.
    # Such mappings may pass the Unicode/glyph audit; preserve these spans from
    # the source as well, rather than depending on an unreliable-record entry.
    for object_id, source in object_by_id.items():
        font_name = str(source.get("text_style", {}).get("source_pdf_font", ""))
        if str(source.get("text", "")).strip() and _MATH_OR_SYMBOL_FONT.search(font_name):
            record_by_id.setdefault(object_id, {
                "object_id": object_id, "source_pdf_font": font_name,
                "bbox": source.get("text_style", {}).get("pdf_text_layout", {}).get(
                    "source_bbox", source.get("bbox", [])),
                "unreliable_characters": [],
            })
    # 从不可靠记录中筛出真正需要裁图保真的对象（数学/符号或无法解码的可见字形）。
    fallback_ids = {
        object_id
        for object_id, record in record_by_id.items()
        if _needs_text_raster_fallback(object_by_id.get(object_id), record)
    }
    selected_ids = sorted(fallback_ids)
    remaining = [dict(item) for item in objects]
    # 初始化报告：格式版本、源 PDF、倍率、边距、策略、各类计数与记录列表。
    report: dict[str, Any] = {
        "format": "pdf2pptx-native-text-raster-fallback-v3",
        "source_pdf": str(Path(pdf_path).name),
        "scale": scale,
        "padding_pt": padding_pt,
        "policy": "committed source-PDF crop replaces visible text; snapshots retain provenance",
        "unreliable_object_count": len({str(record.get("object_id")) for record in records}),
        "math_font_preservation_object_count": len(record_by_id) - len(records),
        "requested_object_count": len(fallback_ids),
        "rasterized_object_count": 0,
        "retained_text_object_count": 0,
        "removed_text_object_count": 0,
        "missing_object_ids": sorted(fallback_ids - set(object_by_id)),
        "records": [],
    }
    if not selected_ids:
        return remaining, [], {**report, "status": "skipped_no_unreliable_spans"}

    destination.parent.mkdir(parents=True, exist_ok=True)
    # 先写入临时暂存目录，全部成功后再原子替换目标目录，避免半成品。
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.tmp-", dir=destination.parent)
    )
    layers: list[dict[str, Any]] = []
    try:
        with fitz.open(pdf_path) as document:
            page = document[0]
            page_rect = page.rect
            matrix = fitz.Matrix(scale, scale)  # 光栅化缩放矩阵
            selected_sources: list[dict[str, Any]] = []
            selected_boxes: list[list[float]] = []
            for object_id in selected_ids:
                audit_record = record_by_id[object_id]
                # 取该 id 的文本对象；若对象已不在（如被清洗掉），用审计记录构造最小占位。
                source = object_by_id.get(
                    object_id,
                    {
                        "id": object_id,
                        "bbox": audit_record.get("bbox", []),
                        "text": "",
                        "source_text_raw": "",
                        "text_style": {
                            "source_pdf_font": audit_record.get(
                                "source_pdf_font", ""
                            )
                        },
                    },
                )
                # 优先用布局记录里的源 bbox（未做基线扩展的原始占位），否则用对象 bbox。
                layout = source.get("text_style", {}).get("pdf_text_layout", {})
                raw_bbox = layout.get("source_bbox", source.get("bbox", []))
                if len(raw_bbox) != 4:
                    report["records"].append(
                        {"source_object_ids": [object_id], "status": "invalid_bbox"}
                    )
                    continue
                box = [float(value) for value in raw_bbox]
                if box[2] <= box[0] or box[3] <= box[1]:
                    # Zero-advance / nonpainted math spans must not make the
                    # positive-area clustering fail for the whole figure.
                    # Retain the original object rather than inventing bounds.
                    report["records"].append(
                        {"source_object_ids": [object_id], "status": "degenerate_bbox_retained"}
                    )
                    continue
                clip = fitz.Rect(box)
                # 外扩 padding 后与页面矩形求交，得到实际裁剪区。
                clip = (
                    clip + (-padding_pt, -padding_pt, padding_pt, padding_pt)
                ) & page_rect
                if clip.is_empty or clip.is_infinite:
                    report["records"].append(
                        {"source_object_ids": [object_id], "status": "empty_bbox"}
                    )
                    continue
                selected_sources.append(source)
                selected_boxes.append(box)

            # 把相邻的不可靠框聚类，使同一公式/符号组合并到一张裁图，减少碎片。
            clusters, clustering_audit = cluster_formula_records(
                selected_boxes,
                horizontal_gap_pt=2.0,
                vertical_gap_pt=1.5,
            )
            report["clustering"] = clustering_audit
            for index, cluster in enumerate(clusters):
                # 该簇覆盖的源文本对象。
                cluster_sources = [
                    selected_sources[source_index]
                    for source_index in cluster.source_indices
                ]
                source_object_ids = [str(source["id"]) for source in cluster_sources]
                clip = fitz.Rect(cluster.bbox)
                clip = (
                    clip + (-padding_pt, -padding_pt, padding_pt, padding_pt)
                ) & page_rect
                # 按缩放矩阵渲染裁剪区为位图（不含 alpha）。
                pixmap = page.get_pixmap(matrix=matrix, clip=clip, alpha=False)
                filename = f"text_fallback_{index:04d}.png"
                asset = staging / filename
                pixmap.save(asset)
                # 位图像素坐标除以 scale 换算回 PDF 页面坐标，得到图层 bbox。
                page_bbox = [
                    pixmap.x / scale,
                    pixmap.y / scale,
                    (pixmap.x + pixmap.width) / scale,
                    (pixmap.y + pixmap.height) / scale,
                ]
                digest = sha256(asset.read_bytes()).hexdigest()  # 资产内容指纹
                # 相对 run 目录的 POSIX 路径，供 Scene 引用。
                relative = (destination / filename).relative_to(run_path).as_posix()
                fallback_id = f"TEXT_FALLBACK_{index:04d}"
                # 保留被覆盖文本对象的快照，便于显露/编辑。
                snapshots = [
                    _fallback_text_snapshot(source) for source in cluster_sources
                ]
                layer = {
                    "id": fallback_id,
                    "type": "image",
                    "space": "page",
                    "bbox": page_bbox,
                    "path": relative,
                    "asset_sha256": digest,
                    "role": "text_raster_fallback",
                    "source": "input.pdf:unreliable native text crop",
                    "source_object_ids": source_object_ids,
                    "source_text": "".join(
                        str(source.get("text", "")) for source in cluster_sources
                    ),
                    "source_text_raw": "".join(
                        str(source.get("source_text_raw", source.get("text", "")))
                        for source in cluster_sources
                    ),
                    "source_text_objects": snapshots,
                }
                layers.append(layer)
                report["records"].append(
                    {
                        "source_object_ids": source_object_ids,
                        "fallback_object_id": fallback_id,
                        "status": "rasterized_text_replaced",
                        "bbox": page_bbox,
                        "asset": relative,
                        "asset_sha256": digest,
                    }
                )
        # 全部渲染成功后：删除旧目标目录，把暂存目录原子替换上去。
        if destination.exists():
            shutil.rmtree(destination)
        staging.replace(destination)
    except BaseException:
        # 任何异常都清理暂存目录再抛出，避免残留半成品。
        if staging.exists():
            shutil.rmtree(staging)
        raise

    # 建立“源对象 id -> 覆盖它的裁图图层 id”映射。
    fallback_by_source = {
        str(object_id): str(layer["id"])
        for layer in layers
        for object_id in layer["source_object_ids"]
    }
    removed_ids = set(fallback_by_source) & set(object_by_id)
    remaining = [item for item in remaining if str(item.get("id")) not in removed_ids]

    report["rasterized_object_count"] = len(fallback_by_source)
    report["removed_text_object_count"] = len(removed_ids)
    report["retained_text_object_count"] = len((fallback_ids & set(object_by_id)) - removed_ids)
    report["raster_layer_count"] = len(layers)
    report["status"] = "complete_text_replaced" if not report["retained_text_object_count"] else "partial_text_replaced"
    return remaining, layers, report
