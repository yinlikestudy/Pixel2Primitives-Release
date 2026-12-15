"""Deterministic provenance for a checkout or standalone skill directory."""
# 中文模块概述：
# 本模块为一次 checkout（Git 工作区）或独立技能目录生成“确定性溯源信息”，
# 用于记录本次运行所依据的源码状态，便于复现与审计。核心能力：
# - repository_root：定位当前 harness 所在的仓库根目录；
# - tracked_worktree_fingerprint：对工作区文件内容/权限/软链接目标计算 SHA-256 指纹；
# - repository_provenance：汇总仓库信息（Git 提交/分支或独立模式）与源码指纹。
# “确定性”指：即使没有干净的 Git checkout，也能给出可复现的源码指纹。

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
from typing import Any


def repository_root() -> Path:
    """Locate the active harness checkout for source, editable, or wheel use.

    The harness is repository-scoped, so an installed console command is
    expected to be invoked from somewhere inside the checkout.  Source imports
    retain a direct fallback for callers whose current directory is elsewhere.
    """
    # 中文：定位当前生效的 harness 仓库根目录，兼容源码运行、可编辑安装、wheel 安装三种场景。
    # 策略：先从“当前工作目录及其各级父目录”，再从“本文件所在包的上两级目录及其父目录”
    # 逐一寻找含 pyproject.toml 且项目名匹配的目录作为仓库根；找不到则抛异常。

    candidates: list[Path] = []
    current = Path.cwd().resolve()
    candidates.extend((current, *current.parents))  # 候选 1：CWD 及其所有父目录
    source = Path(__file__).resolve().parents[2]  # 本文件上两级（即包外的仓库目录）
    candidates.extend((source, *source.parents))  # 候选 2：源码目录及其父目录
    seen: set[Path] = set()  # 去重，避免重复检查同一目录
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        pyproject = candidate / "pyproject.toml"
        if not pyproject.is_file():
            continue  # 无 pyproject.toml，跳过
        try:
            header = pyproject.read_text(encoding="utf-8")[:4096]  # 仅读前 4KB 足够判断项目名
        except OSError:
            continue
        # 项目名匹配任一已知 harness 名称即认定为仓库根。
        if 'name = "pdf2pptx-rule-repair-harness"' in header or 'name = "pdf2pptx-codex-harness"' in header:
            return candidate
    raise RuntimeError(
        "cannot locate the pdf2pptx harness directory; run the command from inside it"
    )


def _standalone_files() -> list[Path]:
    """列出仓库根下参与指纹计算的所有文件（已排除构建/缓存等目录），并按路径排序。

    排序保证遍历顺序稳定，从而使指纹结果具有确定性。
    """
    root = repository_root()
    # 计算指纹时需忽略的目录（版本控制、缓存、虚拟环境、运行产物等）。
    excluded = {".git", ".pytest_cache", "__pycache__", "runs", ".venv", ".local", "build", "dist"}
    files = []
    for directory, children, names in os.walk(root):
        children[:] = [d for d in children if d not in excluded and not d.endswith(".egg-info")]
        files.extend(Path(directory) / name for name in names if name != ".env")
    return sorted(files)


def _git(*args: str, binary: bool = False) -> bytes | str:
    """在仓库根目录下执行 git 命令并返回其标准输出。

    参数：
        *args: 传给 git 的参数。
        binary: 为 True 返回原始 bytes；否则解码为去除首尾空白的字符串。
    返回：
        git 命令的 stdout（bytes 或 str）。命令失败会抛 CalledProcessError（check=True）。
    """
    result = subprocess.run(
        ["git", *args],
        cwd=repository_root(),  # 在仓库根目录下执行
        capture_output=True,
        check=True,  # 非零退出码即抛异常
    )
    if binary:
        return result.stdout
    return result.stdout.decode("utf-8", errors="replace").strip()


def tracked_worktree_fingerprint() -> str:
    """Hash tracked paths, modes, link targets, and current worktree bytes."""
    # 中文：对工作区内纳入统计的文件计算 SHA-256 指纹，覆盖：相对路径、文件权限位、
    # 软链接目标、以及文件当前字节内容。返回十六进制摘要字符串。
    # 每个字段之间以 \0 分隔，避免不同字段拼接产生歧义。

    digest = hashlib.sha256()
    root = repository_root()
    for path in _standalone_files():
        relative = path.relative_to(root).as_posix()
        raw = relative.encode("utf-8", errors="surrogateescape")
        digest.update(raw)  # 混入相对路径
        digest.update(b"\0")
        if path.is_symlink():
            digest.update(b"link\0")  # 标记为软链接
            digest.update(os.readlink(path).encode("utf-8", errors="surrogateescape"))  # 混入链接目标
        elif path.is_file():
            digest.update(f"file:{path.stat().st_mode & 0o777:o}\0".encode("ascii"))  # 标记为文件并混入权限位（八进制）
            with path.open("rb") as stream:
                # 分块读取文件内容并混入摘要（每块 1MB）。
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        else:
            digest.update(b"missing")  # 既非软链接也非普通文件（异常情况）
        digest.update(b"\0")
    return digest.hexdigest()


def repository_provenance() -> dict[str, Any]:
    """Return a source fingerprint without requiring a clean Git checkout."""
    # 中文：返回源码溯源信息，不要求 Git 工作区干净。
    # 若当前目录确为 Git 顶层则附带 HEAD 提交与分支（git 模式），否则为 standalone 模式；
    # 无论哪种模式都会给出工作区内容指纹 tracked_worktree_sha256。

    root = repository_root()
    head = None  # 当前 HEAD 提交号
    branch = None  # 当前分支名
    try:
        top = Path(str(_git("rev-parse", "--show-toplevel"))).resolve()  # git 顶层目录
        if top == root:
            # 仅当 git 顶层与识别出的仓库根一致时，采信 HEAD 与分支信息。
            head = str(_git("rev-parse", "HEAD"))
            branch = str(_git("branch", "--show-current"))
    except (OSError, subprocess.CalledProcessError):
        # 无 git 或非 git 目录：忽略，退化为 standalone 模式。
        pass
    return {
        "format": "pdf2pptx-source-provenance-v2",  # 溯源记录的版本化格式标识
        "mode": "git" if head else "standalone",  # 溯源模式
        "root": str(root),  # 仓库根目录
        "head": head,  # HEAD 提交（standalone 时为 None）
        "branch": branch,  # 分支名（standalone 时为 None）
        "tracked_worktree_sha256": tracked_worktree_fingerprint(),  # 工作区内容指纹
        "tracked_clean": None,  # 是否干净（此实现不判定，保留占位）
        "tracked_status": [],  # 变更状态列表（此实现留空占位）
    }
