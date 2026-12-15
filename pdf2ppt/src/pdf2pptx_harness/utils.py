"""Small, dependency-light helpers shared by all stages."""
# 中文模块概述：
# 本模块提供各阶段共享的、几乎不依赖第三方库的通用小工具，包括：
# - 时间戳（now_iso）；
# - 文件哈希与 JSON 读写（sha256_file / read_json / write_json，写入为原子操作）；
# - 路径相对化与包含关系判断（relative_to / is_within）；
# - Python 运行环境信息（python_facts）；
# - PowerPoint 幻灯片尺寸的合法化缩放（powerpoint_compatible_slide_size）。

from __future__ import annotations

import hashlib
import json
import os
import platform
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# PowerPoint 允许的幻灯片边长范围（单位：点 pt）。1 英寸 = 72pt。
POWERPOINT_MIN_SLIDE_PT = 72.0  # 最小边长：1 英寸
POWERPOINT_MAX_SLIDE_PT = 56.0 * 72.0  # 最大边长：56 英寸


def now_iso() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串（带时区）。"""
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    """流式计算文件的 SHA-256 摘要（十六进制字符串）。

    参数：
        path: 待哈希的文件路径。
    返回：
        文件内容的十六进制 SHA-256 摘要。
    """
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        # 分块读取（每块 1MB），避免大文件一次性载入内存。
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> Any:
    """以 UTF-8 读取并解析 JSON 文件，返回解析后的对象。"""
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    """Atomically publish JSON so a failed stage never leaves a partial record."""
    # 中文：原子地写出 JSON——先写临时文件再 os.replace，确保阶段失败时不会留下半截记录。
    # 参数 path 为目标文件路径，value 为可序列化对象；无返回值。

    path.parent.mkdir(parents=True, exist_ok=True)  # 确保父目录存在
    # ensure_ascii=False 保留非 ASCII（如中文）原样；缩进 2 便于阅读；结尾补换行。
    payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    # 在目标同目录下创建临时文件，保证与目标处于同一文件系统，使 os.replace 为原子操作。
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())  # 强制刷盘，确保数据落地
        os.replace(temporary, path)  # 原子替换：临时文件重命名为目标文件
    except Exception:
        # 出错时尽力清理临时文件，再向上抛出异常。
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def relative_to(path: Path, root: Path) -> str:
    """返回 path 相对于 root 的 POSIX 风格相对路径字符串（两者先解析为绝对路径）。"""
    return path.resolve().relative_to(root.resolve()).as_posix()


def is_within(path: Path, root: Path) -> bool:
    """判断 path 是否位于 root 目录之内（含自身），用于防止路径越界。

    返回：
        若 path 在 root 之内返回 True，否则返回 False。
    """
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        # relative_to 抛 ValueError 说明 path 不在 root 之下。
        return False
    return True


def python_facts() -> dict[str, str]:
    """返回当前 Python 运行环境的基本信息（版本、实现、可执行文件名）。"""
    return {
        "version": platform.python_version(),  # Python 版本号
        "implementation": platform.python_implementation(),  # 实现（如 CPython）
        "executable": os.path.basename(os.sys.executable),  # 解释器可执行文件名
    }


def powerpoint_compatible_slide_size(
    width_pt: float, height_pt: float
) -> tuple[list[float], float]:
    """Scale a page uniformly into PowerPoint's supported slide-size range."""
    # 中文：将页面尺寸等比缩放到 PowerPoint 支持的幻灯片尺寸区间内。
    # 参数：width_pt/height_pt 为原始页面宽高（点 pt）。
    # 返回：([缩放后宽, 缩放后高], 缩放系数)。

    width = float(width_pt)
    height = float(height_pt)
    if width <= 0 or height <= 0:
        raise ValueError("slide dimensions must be positive")  # 尺寸必须为正
    # 先取下限约束：确保放大到最短边不小于最小边长（不缩小，故与 1.0 取最大）。
    scale = max(
        POWERPOINT_MIN_SLIDE_PT / width,
        POWERPOINT_MIN_SLIDE_PT / height,
        1.0,
    )
    # 再取上限约束：确保缩放后任一边都不超过最大边长（取最小以同时满足两边）。
    scale = min(
        scale,
        POWERPOINT_MAX_SLIDE_PT / width,
        POWERPOINT_MAX_SLIDE_PT / height,
    )
    return [width * scale, height * scale], scale  # 返回缩放后尺寸与缩放系数
