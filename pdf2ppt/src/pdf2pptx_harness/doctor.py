"""Environment preflight for deterministic local reconstruction."""
# 中文模块概述：
# 本模块实现“环境自检（doctor）”，在本地执行确定性重建前做前置检查，确认运行环境齐备：
# - 必需的 Python 依赖模块（fitz/pptx/numpy 等）是否可导入及其版本；
# - LibreOffice 是否可用（用于 PPTX 渲染校验）；
# - git 是否可用（用于仓库溯源与干预防护）；
# - 字体清单（通过 fc-list）中是否包含常用字体族；
# - Python 干预沙箱（fail-closed）是否可用。
# 返回结构化报告：errors 阻塞、warnings 提醒，并汇总各类版本信息。

from __future__ import annotations

import importlib
import shutil
import subprocess
from typing import Any

from .intervention import probe_python_intervention_sandbox
from .orchestration.runs import tool_versions
from .libreoffice import libreoffice_executable


# 重建流程所需的 Python 依赖模块清单（缺失将记为 error）。
MODULES = (
    "fitz",  # PyMuPDF：解析/渲染 PDF
    "pptx",  # python-pptx：生成 PPTX
    "numpy",  # 数值计算
    "PIL",  # Pillow：图像处理
    "lxml",  # XML 处理
    "shapely",  # 几何运算
    "cv2",  # OpenCV：图像/视觉处理
    "skimage",  # scikit-image：图像处理
    "jsonschema",  # JSON Schema 校验
    "fontTools",  # 字体解析/度量
)


def doctor() -> dict[str, Any]:
    """执行环境自检并返回结构化报告。

    检查项：Python 依赖模块、LibreOffice、git、字体清单、Python 干预沙箱。
    返回：
        含 ok / errors / warnings / modules / libreoffice / git /
        font_family_count / intervention_sandbox / tool_versions 的字典；
        当且仅当 errors 为空时 ok 为 True。
    """
    errors: list[dict[str, str]] = []  # 阻塞性问题
    warnings: list[dict[str, str]] = []  # 非阻塞性提醒
    modules: dict[str, str] = {}  # 已成功导入模块及其版本
    # 逐个尝试导入必需模块，记录版本；导入失败记为 error。
    for name in MODULES:
        try:
            module = importlib.import_module(name)
            modules[name] = str(getattr(module, "__version__", "installed"))  # 无 __version__ 时记为 installed
        except Exception as exc:
            errors.append({"code": "missing_python_dependency", "message": f"{name}: {type(exc).__name__}: {exc}"})
    # 检查 LibreOffice：PPTX 渲染校验依赖它。
    executable = libreoffice_executable()
    libreoffice = None
    if executable is None:
        errors.append({"code": "missing_libreoffice", "message": "libreoffice is required for PPTX render validation"})
    else:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True)
        libreoffice = (result.stdout or result.stderr).strip().splitlines()[0]  # 取版本输出首行
        if result.returncode != 0:
            errors.append({"code": "libreoffice_failed", "message": libreoffice})  # 执行失败

    # 检查 git：用于仓库溯源与干预防护。
    git_executable = shutil.which("git")
    git_version = None
    if git_executable is None:
        errors.append(
            {
                "code": "missing_git",
                "message": "git is required for repository provenance and intervention guards",
            }
        )
    else:
        result = subprocess.run([git_executable, "--version"], capture_output=True, text=True)
        git_version = (result.stdout or result.stderr).strip()
        if result.returncode != 0:
            errors.append({"code": "git_failed", "message": git_version})  # 执行失败

    # 检查字体清单：通过 fc-list 统计字体族并核对常用字体是否存在。
    font_count = None
    fc_list = shutil.which("fc-list")
    if fc_list:
        result = subprocess.run([fc_list, ":", "family"], capture_output=True, text=True)
        families = {line.strip().lower() for line in result.stdout.splitlines() if line.strip()}  # 去重、小写化的字体族集合
        font_count = len(families)
        # 缺少任一常用字体族仅记为 warning（可用替代字体，但可能影响外观）。
        for family in ("arial", "times new roman", "dejavu sans"):
            if not any(family in value for value in families):
                warnings.append(
                    {
                        "code": "font_family_missing",
                        "message": f"fontconfig did not report {family}; text may use a substitute",
                        "requires_acceptance": False,
                    }
                )
    else:
        # 无 fc-list 时无法核对字体，仅提醒。
        warnings.append(
            {
                "code": "fontconfig_unavailable",
                "message": "fc-list is unavailable; font inventory was not checked",
                "requires_acceptance": False,
            }
        )
    # 探测 fail-closed 的 Python 干预沙箱是否可用；不可用记为 error。
    intervention_sandbox = probe_python_intervention_sandbox()
    if not intervention_sandbox.get("ok"):
        detail = intervention_sandbox.get("error") or intervention_sandbox.get("stderr") or "probe failed"  # 尽量给出失败细节
        errors.append(
            {
                "code": "intervention_sandbox_unavailable",
                "message": f"fail-closed Python intervention sandbox is unavailable: {detail}",
            }
        )
    # 汇总自检报告；ok 取决于是否存在阻塞性 errors。
    return {
        "format": "pdf2pptx-doctor-v1",  # 报告的版本化格式标识
        "ok": not errors,  # 无 error 即通过
        "errors": errors,
        "warnings": warnings,
        "modules": modules,  # 依赖模块及版本
        "libreoffice": libreoffice,  # LibreOffice 版本信息
        "git": git_version,  # git 版本信息
        "font_family_count": font_count,  # 字体族数量（无 fc-list 时为 None）
        "intervention_sandbox": intervention_sandbox,  # 干预沙箱探测结果
        "tool_versions": tool_versions(),  # 其他工具版本信息
    }
