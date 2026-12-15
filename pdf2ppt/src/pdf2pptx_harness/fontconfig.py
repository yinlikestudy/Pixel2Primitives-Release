"""Shared repository-local fontconfig environment for metrics and rendering."""
# 中文模块概述：
# 本模块提供一个仓库内自带的 fontconfig 环境，供“字体度量”和“渲染”阶段共享使用。
# 通过设置 FONTCONFIG_FILE 环境变量，指向包内打包的 fonts.conf（内含 Office 字体别名），
# 使 LibreOffice 等工具在不同机器上得到一致的字体解析结果，提升渲染确定性。

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
import tempfile
from typing import Mapping
from xml.sax.saxutils import escape

from .libreoffice import libreoffice_executable


@lru_cache(maxsize=8)
def _runtime_config(config: Path, font_dir: Path) -> tempfile.TemporaryDirectory:
    """Retain a process-local config until exit, shared by metrics and office."""
    directory = tempfile.TemporaryDirectory(prefix="pdf2pptx-fontconfig-")
    path = Path(directory.name) / "fonts.conf"
    path.write_text(
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n'
        f'<fontconfig><include>{escape(str(config))}</include>'
        f'<dir>{escape(str(font_dir))}</dir></fontconfig>\n', encoding="utf-8"
    )
    return directory


def fontconfig_environment(
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return an environment that applies the packaged Office font aliases."""
    # 中文：返回一个应用了包内 Office 字体别名的环境变量字典。
    # 参数：
    #   base: 基础环境映射；为 None 时以当前进程的 os.environ 为基础。
    # 返回：
    #   在基础环境副本上（若配置文件存在）设置了 FONTCONFIG_FILE 的新字典。

    environment = dict(os.environ if base is None else base)  # 复制基础环境，避免原地修改
    # 定位包内打包的 fontconfig 配置文件：<本包>/resources/fontconfig/fonts.conf
    config = Path(__file__).resolve().parent / "resources" / "fontconfig" / "fonts.conf"
    if config.is_file():
        executable = libreoffice_executable()
        if executable:
            # LibreOffice privately loads share/fonts; fc-match otherwise cannot
            # see Carlito/Caladea on workers and computes tracking for a different
            # font than the one actually rendered. Expose the same runtime set.
            font_dir = Path(executable).resolve().parent.parent / "share" / "fonts"
            if font_dir.is_dir():
                config = Path(_runtime_config(config, font_dir).name) / "fonts.conf"
        environment["FONTCONFIG_FILE"] = str(config)
    return environment
