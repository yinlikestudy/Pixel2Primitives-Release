"""Versioned public contracts and state-machine constants."""
# 中文模块概述：
# 本模块集中定义 PDF→PPTX 转换管线的“数据契约”与“状态机常量”。
# - 各种 *_FORMAT 字符串是 JSON 记录的版本化格式标识，写入产物后可用于校验/迁移；
# - RUN_STATES 枚举一次运行（run）在生命周期中允许出现的所有状态；
# - RULE_CASE_FILES / LEGACY_PARTITION_CASE_FILES / REQUIRED_CASE_FILES 描述一个
#   “用例目录（case）”里期望包含的文件清单；
# - 末尾两个函数给出运行目录下关键文件/子目录的标准路径。
# 本模块只定义常量与纯路径拼接，不包含任何业务逻辑。

from __future__ import annotations

from pathlib import Path


# 各类持久化记录的版本化格式标识（写入 JSON 时作为 "format" 字段，便于版本识别）。
RUN_FORMAT = "pdf2pptx-run-v1"  # 一次运行（run）记录的格式标识
SCENE_FORMAT = "pdf2pptx-scene-v1"  # 场景（scene）记录的格式标识
REVIEW_FORMAT = "pdf2pptx-review-response-v1"  # 人工/自动复核响应记录的格式标识
INTERVENTION_FORMAT = "pdf2pptx-intervention-v1"  # 干预（intervention）记录的格式标识

# 一次运行在状态机中允许出现的全部状态集合（用于状态合法性校验）。
RUN_STATES = {
    "ready_for_reconstruction",  # 已就绪，可开始重建
    "partition_active",  # 分区（拆分形状/公式等）进行中
    "partition_complete",  # 分区完成
    "reconstructed",  # 已完成重建
    "review_required",  # 需要复核
    "needs_intervention",  # 需要人工干预
    "complete",  # 全流程完成
    "blocked",  # 被阻塞（无法继续）
}

# 当前契约下一个用例目录（case）应包含的文件清单。
RULE_CASE_FILES = (
    "input.pdf",  # 输入 PDF 原文件
    "document.json",  # 文档级结构化信息
    "elements.json",  # 页面元素（图元/文本等）
    "selection_state.json",  # 元素选择/分组状态
    "build_manifest.json",  # 构建清单
    "validation.json",  # 校验结果
)

# 旧版分区流程使用的文件清单：在前 4 个文件之后额外插入 shape_only / formula_only
# 两个中间 PDF，再接上原清单的其余文件（保持顺序）。
LEGACY_PARTITION_CASE_FILES = (
    *RULE_CASE_FILES[:4],  # input.pdf / document.json / elements.json / selection_state.json
    "shape_only.pdf",  # 仅保留形状的中间 PDF
    "formula_only.pdf",  # 仅保留公式的中间 PDF
    *RULE_CASE_FILES[4:],  # build_manifest.json / validation.json
)

# New runs use RULE_CASE_FILES.  Keep the old name as the public default for
# callers that only need the current contract.
# 中文：新版运行使用 RULE_CASE_FILES；保留 REQUIRED_CASE_FILES 这个旧名字作为
# 对外默认值，方便只关心当前契约的调用方沿用。
REQUIRED_CASE_FILES = RULE_CASE_FILES


def manifest_path(run_dir: Path) -> Path:
    """返回运行目录下清单文件 manifest.json 的路径。

    参数：
        run_dir: 运行目录。
    返回：
        run_dir/manifest.json 的 Path。
    """
    return run_dir / "manifest.json"


def extraction_dir(run_dir: Path) -> Path:
    """返回运行目录下抽取（extraction）子目录的路径。

    参数：
        run_dir: 运行目录。
    返回：
        run_dir/extraction 的 Path。
    """
    return run_dir / "extraction"
