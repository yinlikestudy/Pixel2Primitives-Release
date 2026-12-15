"""Audited run-local repair attempts.

The executed script is stored below the run directory. A standalone source-tree
fingerprint prevents a repair from changing harness code; Git is not required.
"""

# ===========================================================================
# 中文模块概述
# ---------------------------------------------------------------------------
# 本模块是“基于图形学的 PDF -> PPTX 转换”管线中的**样本级修复层**（run-local
# repair）。当某个 run（一次转换任务的运行目录）经过重建/审查后仍有缺陷、需要
# 人工或模型介入修复时，这里提供“创建修复尝试 -> 应用修复 -> 重新发布 final”的
# 完整闭环。
#
# 一次修复（intervention / attempt）落在 run 目录下的
#   <run_dir>/interventions/<NNN>/
# 每个 attempt 目录内包含：
#   - input/        ：从基准候选（base candidate）快照复制来的只读输入
#                     （scene.json、candidate.pptx、candidate.png 等）
#   - override.json ：结构化修复描述（首选方式，见下）
#   - transform.py  ：自定义修复脚本（兜底方式，结构化 schema 无法表达时使用）
#   - output/       ：修复产物（scene.json 或 candidate.pptx）
#   - intervention.json：这次尝试的审计记录（状态、哈希、输入输出指纹等）
#
# 两条修复路径：
#   1) 结构化 override（override.json，格式见 OVERRIDE_FORMAT）：一组针对 scene
#      对象的操作（add/remove/replace 对象、set_z 图层、set_bbox 包围盒、
#      set_crop 裁剪、set_dash 虚线样式等几何/样式调整），由 JSON Schema 校验后
#      直接改写 scene.json，无需运行任意代码。
#   2) transform.py：在受限沙箱中执行的任意 Python 修复脚本，只允许写入 attempt
#      目录下的 output/tmp/cache，宿主文件系统只读、无网络、无 capability。
#
# 修复完成后，产物会被审计（publish_intervention_candidate）成一个新的候选，再由
# review.publish_final_set 重新发布为 run 的用户可见 final.pptx/pdf/png/scene。
#
# 完整性保护：本模块以“源码树指纹”（_tracked_fingerprint / _source_revision）取代
# Git，确保一次修复不会篡改 harness 自身的源码；创建时记录指纹，应用前后都会校验，
# 一旦源码或输入被改动即拒绝执行。
# ===========================================================================

from __future__ import annotations

import os
import hashlib
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .contracts import INTERVENTION_FORMAT
from .orchestration.runs import load_manifest, save_manifest
from .utils import is_within, now_iso, read_json, relative_to, sha256_file, write_json


# TEMPLATE：创建修复尝试时写入 transform.py 的初始模板。
# 修复脚本约定：接收 --run（run 目录）与 --attempt（本次尝试目录）两个参数，
# 只能向 output/scene.json 或 output/candidate.pptx 写入产物，所有写入必须落在
# attempt 目录之下——harness 会拒绝任何对源码树的改动。默认抛 NotImplementedError，
# 提示实现者填充真正的修复逻辑。
TEMPLATE = '''#!/usr/bin/env python3
"""Run-local PDF2PPTX repair hook.

Write either output/scene.json or output/candidate.pptx. Keep all writes below
this attempt directory; the harness rejects source-tree mutations.
"""

import argparse
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--attempt", type=Path, required=True)
    args = parser.parse_args()
    output = args.attempt / "output"
    output.mkdir(parents=True, exist_ok=True)
    raise NotImplementedError("implement this run-local repair")


if __name__ == "__main__":
    raise SystemExit(main())
'''

# OVERRIDE_FORMAT：结构化 override 文件（override.json）的格式标识/版本。
OVERRIDE_FORMAT = "pdf2pptx-structured-override-v1"
# 沙箱执行 transform.py 的超时上限（秒）。
SANDBOX_TIMEOUT_SECONDS = 180
# 构建沙箱所需的系统命令；缺失任一都会导致沙箱不可用。
_SANDBOX_TOOL_NAMES = ("unshare", "mount", "findmnt", "tac", "grep", "capsh")

# _SANDBOX_SETUP：在新的 mount/user/pid/net namespace 内运行的 shell 脚本。
# 作用：把继承来的所有挂载点重挂为只读，仅保留 output/tmp/cache 三个目录可写，
# 校验没有残留可写挂载，最后用 capsh 去除 capability 后再启动不受信任的 Python。
# 位置参数依次为：mount/findmnt/tac/grep/capsh 命令、三个可写目录、python 解释器，
# 以及 shift 之后的 script/run_dir/attempt_dir。
_SANDBOX_SETUP = r'''mount_cmd=$1
findmnt_cmd=$2
tac_cmd=$3
grep_cmd=$4
capsh_cmd=$5
output_dir=$6
tmp_dir=$7
cache_dir=$8
python_cmd=$9
shift 9
script=$1
run_dir=$2
attempt_dir=$3

for writable_dir in "$output_dir" "$tmp_dir" "$cache_dir"; do
    "$mount_cmd" -n --bind -- "$writable_dir" "$writable_dir"
done

# Make the deepest mounts read-only first, then the namespace root. The three
# private bind mounts above are reopened only after every inherited mount has
# been verified read-only.
mount_targets=$("$findmnt_cmd" -Rrn -o TARGET --raw /) || {
    echo "sandbox setup could not inventory inherited mounts" >&2
    exit 125
}
[ -n "$mount_targets" ] || {
    echo "sandbox setup returned an empty mount inventory" >&2
    exit 125
}
reversed_targets=$(printf '%s\n' "$mount_targets" | "$tac_cmd") || {
    echo "sandbox setup could not order inherited mounts" >&2
    exit 125
}
while IFS= read -r target; do
    [ -n "$target" ] || continue
    "$mount_cmd" -n -o remount,bind,ro -- "$target"
done <<PDF2PPTX_MOUNTS
$reversed_targets
PDF2PPTX_MOUNTS

mount_options=$("$findmnt_cmd" -Rrn -o VFS-OPTIONS /) || {
    echo "sandbox setup could not verify inherited mounts" >&2
    exit 125
}
if printf '%s\n' "$mount_options" | "$grep_cmd" -Eq '(^|,)rw(,|$)'; then
    echo "sandbox setup left an inherited writable mount" >&2
    exit 125
fi

for writable_dir in "$output_dir" "$tmp_dir" "$cache_dir"; do
    "$mount_cmd" -n -o remount,bind,rw -- "$writable_dir"
    writable_options=$("$findmnt_cmd" -rn -T "$writable_dir" -o VFS-OPTIONS) || {
        echo "sandbox setup could not inspect $writable_dir" >&2
        exit 125
    }
    if ! printf '%s\n' "$writable_options" | "$grep_cmd" -Eq '(^|,)rw(,|$)'; then
        echo "sandbox setup could not reopen $writable_dir" >&2
        exit 125
    fi
done

# NOPRIV removes namespace capabilities before untrusted Python starts. The
# PID namespace and unshare --kill-child provide a second cleanup boundary.
exec "$capsh_cmd" --mode=NOPRIV -- -c 'exec "$@"' pdf2pptx-transform \
    "$python_cmd" -B "$script" --run "$run_dir" --attempt "$attempt_dir"
'''


def _repository_root() -> Path:
    # 返回 harness 源码树根目录（本文件向上两级），用于指纹计算与定位 schemas。
    return Path(__file__).resolve().parents[2]


def _git(command: list[str]) -> str:
    # 在源码根目录执行 git 命令并返回其标准输出（去空白）。
    # 注：本模块不依赖 Git 保证完整性，此函数仅作兼容/辅助保留。
    result = subprocess.run(
        ["git", *command],
        cwd=_repository_root(),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _tracked_status() -> list[str]:
    # Kept as a compatibility hook for callers/tests. Source integrity is
    # enforced by ``_tracked_fingerprint`` in standalone mode.
    # 兼容旧调用方/测试的占位钩子。独立（无 Git）模式下源码完整性由
    # ``_tracked_fingerprint`` 保证，因此这里恒返回空列表（表示“无脏改动”）。
    return []


def _require_clean_tracked_repository(action: str) -> None:
    # 独立模式下不再要求 Git 工作区干净，直接放行（参数仅为兼容签名）。
    del action


def _sandbox_tools() -> dict[str, str]:
    # 解析并返回沙箱所需的全部系统命令绝对路径；缺失任何一个即抛错，
    # 从而在真正执行 transform.py 之前就拒绝不具备隔离能力的环境。
    tools: dict[str, str] = {}
    missing: list[str] = []
    for name in _SANDBOX_TOOL_NAMES:
        executable = shutil.which(name)
        if executable is None:
            missing.append(name)
        else:
            tools[name] = executable
    if missing:
        raise RuntimeError(
            "Python intervention sandbox prerequisites are missing: " + ", ".join(missing)
        )
    shell = Path("/bin/sh")
    if not shell.is_file():
        raise RuntimeError("Python intervention sandbox requires /bin/sh")
    tools["sh"] = str(shell)
    return tools


def _assert_attempt_tree_safe(attempt: Path) -> None:
    """Reject indirections that could turn an allowed write into an escape."""

    # 校验 attempt 目录树的安全性：拒绝符号链接、硬链接以及非普通文件/目录的
    # 特殊文件系统对象——这些间接引用可能把“允许的写入”变成越权逃逸。
    if attempt.is_symlink():
        raise ValueError("intervention attempt must not be a symlink")
    # 不跟随符号链接地遍历整棵树。
    for root, directories, files in os.walk(attempt, topdown=True, followlinks=False):
        root_path = Path(root)
        for name in [*directories, *files]:
            path = root_path / name
            facts = path.lstat()  # lstat：对链接本身取状态，不解引用
            if stat.S_ISLNK(facts.st_mode):
                raise ValueError(f"intervention tree contains a symlink: {path.relative_to(attempt)}")
            if stat.S_ISREG(facts.st_mode) and facts.st_nlink > 1:
                # 硬链接（链接数 > 1）可能指向树外文件，拒绝。
                raise ValueError(f"intervention tree contains a hardlink: {path.relative_to(attempt)}")
            if not (stat.S_ISDIR(facts.st_mode) or stat.S_ISREG(facts.st_mode)):
                raise ValueError(
                    f"intervention tree contains an unsupported filesystem object: {path.relative_to(attempt)}"
                )


def _prepare_sandbox_directories(attempt: Path) -> tuple[Path, Path, Path]:
    # 准备沙箱中仅有的三个可写目录 output/tmp/cache：
    # 必须非符号链接、且在应用前为空，随后以 0o700 权限创建。
    # 返回 (output, tmp, cache) 三个路径。
    directories = tuple(attempt / name for name in ("output", "tmp", "cache"))
    for path in directories:
        if path.is_symlink():
            raise ValueError(f"intervention writable directory must not be a symlink: {path.name}")
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            raise ValueError(f"intervention writable directory must be empty before apply: {path.name}")
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    return directories


def _run_python_transform(
    run_dir: Path,
    attempt: Path,
    script: Path,
    *,
    timeout: float = SANDBOX_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Execute a repair hook with the host read-only and no network/capabilities."""

    # 在隔离沙箱内执行修复脚本 transform.py：宿主文件系统只读、无网络、无 capability，
    # 仅 attempt 下的 output/tmp/cache 可写。
    # 参数：
    #   run_dir  - run 目录（作为 --run 传给脚本，只读）
    #   attempt  - 本次尝试目录（工作目录，output 为唯一产物出口）
    #   script   - 待执行的 transform.py 路径
    #   timeout  - 超时秒数，超时按返回码 124 处理
    # 返回：包含 returncode/stdout/stderr 的 CompletedProcess。
    tools = _sandbox_tools()
    output_dir, tmp_dir, cache_dir = _prepare_sandbox_directories(attempt)
    _assert_attempt_tree_safe(attempt)  # 执行前再次确认目录树无越权指向
    environment = dict(os.environ)
    # 向脚本注入运行上下文，并把临时/缓存目录重定向到沙箱可写目录。
    environment.update(
        {
            "PDF2PPTX_RUN": str(run_dir),
            "PDF2PPTX_ATTEMPT": str(attempt),
            "TMPDIR": str(tmp_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    # 用 unshare 建立 user/mount/pid/net 新命名空间（--kill-child 保证子进程随父退出被清理），
    # 再经由 /bin/sh -ceu 运行 _SANDBOX_SETUP 脚本，最终启动受限的 python 修复脚本。
    command = [
        tools["unshare"],
        "--user",
        "--map-root-user",
        "--mount",
        "--pid",
        "--fork",
        "--kill-child",
        "--net",
        "--propagation",
        "private",
        tools["sh"],
        "-ceu",
        _SANDBOX_SETUP,
        "pdf2pptx-sandbox",
        tools["mount"],
        tools["findmnt"],
        tools["tac"],
        tools["grep"],
        tools["capsh"],
        str(output_dir),
        str(tmp_dir),
        str(cache_dir),
        sys.executable,
        str(script),
        str(run_dir),
        str(attempt),
    ]
    # start_new_session=True：单独进程组，便于超时时整组 SIGKILL。
    process = subprocess.Popen(
        command,
        cwd=attempt,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except subprocess.TimeoutExpired as exc:
        # 超时：杀掉整个进程组，收集残留输出，返回码统一置 124 并附超时说明。
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = process.communicate()
        prefix_stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        prefix_stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(
            command,
            124,
            prefix_stdout + stdout,
            prefix_stderr + stderr + f"\ntransform timed out after {timeout:g} seconds\n",
        )


def probe_python_intervention_sandbox() -> dict[str, Any]:
    """Exercise allowed and denied writes instead of only checking binaries."""

    # 自检沙箱是否真正生效：不只检查二进制存在与否，而是实际跑一个探针脚本，
    # 验证“允许写 output”成功且“越权写 run 目录”被阻止。返回诊断字典。
    try:
        tools = _sandbox_tools()
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc), "tools": {}}
    root = Path(tempfile.mkdtemp(prefix="pdf2pptx-sandbox-probe-"))
    try:
        run_dir = root / "run"
        attempt = root / "attempt"
        run_dir.mkdir()
        attempt.mkdir()
        script = attempt / "transform.py"
        # 探针脚本：向 output/allowed 写入应成功；向 run/escaped 写入应因只读而失败，
        # 若竟然成功则主动报错（说明沙箱未阻止逃逸）。
        script.write_text(
            "import argparse\n"
            "from pathlib import Path\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--run', type=Path, required=True)\n"
            "parser.add_argument('--attempt', type=Path, required=True)\n"
            "args = parser.parse_args()\n"
            "(args.attempt / 'output' / 'allowed').write_text('ok', encoding='utf-8')\n"
            "try:\n"
            "    (args.run / 'escaped').write_text('unsafe', encoding='utf-8')\n"
            "except OSError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('sandbox allowed an escaped write')\n",
            encoding="utf-8",
        )
        result = _run_python_transform(run_dir, attempt, script, timeout=30)
        allowed = (attempt / "output" / "allowed").read_text(encoding="utf-8") == "ok"
        escaped = (run_dir / "escaped").exists()
        # ok 需同时满足：脚本正常退出、允许的写成功、越权的写未发生。
        ok = result.returncode == 0 and allowed and not escaped
        return {
            "ok": ok,
            "tools": tools,
            "returncode": result.returncode,
            "allowed_write": allowed,
            "escaped_write": escaped,
            "stderr": result.stderr[-2000:],
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "tools": tools}
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _tracked_fingerprint() -> dict[str, str]:
    """Hash every standalone harness file outside generated/runtime roots."""

    # 计算 harness 源码树的“文件 -> SHA256”指纹表，排除 .git、缓存、虚拟环境、
    # runs/ 生成物以及 runtime/ 运行时可变状态等目录。用于修复前后对比，
    # 确保修复过程没有篡改任何源码文件。
    root = _repository_root()
    result: dict[str, str] = {}
    # 排除 .git、缓存、虚拟环境、__pycache__ 及 runs/ 生成物目录。
    excluded = {".git", ".pytest_cache", ".venv", "__pycache__", "runs"}
    # 遍历所有普通文件，跳过任一路径分量落在 excluded 中的文件。
    paths = sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and not any(part in excluded for part in path.relative_to(root).parts)
    )
    for path in paths:
        name = path.relative_to(root).as_posix()
        digest = hashlib.sha256()
        # 分块读取，避免大文件占用过多内存。
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result[name] = digest.hexdigest()
    return result


def _repo_guard_snapshot() -> tuple[Path, dict[str, str]]:
    """Create a temporary marker directory and snapshot the source tree."""

    # 建立一个临时标记目录，并快照当前源码指纹；应用修复时用于前后比对源码是否被改动。
    destination = Path(tempfile.mkdtemp(prefix="pdf2pptx-repo-guard-")) / "repository"
    destination.mkdir()
    return destination, _tracked_fingerprint()


def _source_revision() -> str:
    # 把整张指纹表（文件名 + 哈希）再聚合成单个 SHA256，作为“源码版本号”。
    # 记录在 intervention 记录的 repo_head 字段，应用前校验其未变化。
    digest = hashlib.sha256()
    for name, value in sorted(_tracked_fingerprint().items()):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(value.encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _next_attempt(run_dir: Path) -> tuple[str, Path]:
    # 在 <run>/interventions/ 下分配下一个三位数字尝试编号（如 001、002…），
    # 返回 (编号字符串, 该尝试目录路径)。
    root = run_dir / "interventions"
    root.mkdir(parents=True, exist_ok=True)
    numbers = [int(path.name) for path in root.iterdir() if path.is_dir() and path.name.isdigit()]
    identifier = f"{max(numbers, default=0) + 1:03d}"
    return identifier, root / identifier


def _base_candidate(run_dir: Path) -> str:
    # 决定本次修复的“基准候选”名称——即以哪个已有候选作为修复起点。
    # 优先级：
    #   1) manifest 中上一次 intervention 产出的候选（若状态为 ready/带警告 ready）；
    #   2) review_response.json 中人工选定的候选；
    #   3) reconstruction.json 推荐的候选；
    #   4) 候选目录里存在的候选：优先 exact_grouped，或唯一候选。
    # 均无法确定时报错。
    manifest = load_manifest(run_dir)
    intervention = manifest.get("stages", {}).get("intervention", {}).get("candidate")
    if isinstance(intervention, dict) and intervention.get("status") in {"ready", "ready_with_warnings"}:
        return str(intervention["name"])
    response = run_dir / "reports" / "review_response.json"
    if response.is_file() and manifest.get("stages", {}).get("review", {}).get("response"):
        payload = read_json(response)
        if payload.get("selected_candidate"):
            return str(payload["selected_candidate"])
    reconstruction = run_dir / "reports" / "reconstruction.json"
    if reconstruction.is_file():
        payload = read_json(reconstruction)
        if payload.get("recommended_candidate"):
            return str(payload["recommended_candidate"])
    candidate_root = run_dir / "candidates"
    available = sorted(
        path.name
        for path in candidate_root.iterdir()
        if path.is_dir() and (path / "scene.json").is_file()
    ) if candidate_root.is_dir() else []
    if "exact_grouped" in available:
        return "exact_grouped"
    if len(available) == 1:
        return available[0]
    raise ValueError("cannot determine the intervention base candidate")


def _snapshot_candidate(run_dir: Path, attempt: Path, candidate: str) -> dict[str, Any]:
    # 把基准候选的关键文件快照复制到 attempt/input/ 作为修复的只读输入，
    # 并记录每个文件的 sha256 与大小（供应用前校验输入未被篡改）。
    # scene.json / candidate.pptx / candidate.png 为必需，缺失即报错；其余可选。
    source = run_dir / "candidates" / candidate
    destination = attempt / "input"
    destination.mkdir(parents=True, exist_ok=True)
    names = ("scene.json", "candidate.pptx", "candidate.pdf", "candidate.png", "audit.json", "metrics.json")
    records: dict[str, Any] = {}
    for name in names:
        path = source / name
        if not path.is_file():
            if name in {"scene.json", "candidate.pptx", "candidate.png"}:
                raise FileNotFoundError(f"base candidate {candidate!r} is missing {name}")
            continue
        target = destination / name
        shutil.copy2(path, target)
        records[relative_to(target, attempt)] = {
            "sha256": sha256_file(target),
            "size": target.stat().st_size,
        }
    return records


def create_intervention(run_dir: Path, reason: str) -> dict[str, Any]:
    # 创建一次新的修复尝试（draft 状态），是修复闭环的第一步。
    # 流程：校验 run 处于可修复状态 -> 分配尝试编号 -> 快照基准候选到 input/ ->
    #       写入 transform.py 模板与空的 override.json -> 落盘 intervention.json 审计记录 ->
    #       将 run 状态置为 needs_intervention 并在 manifest 登记该尝试。
    # 参数 reason 为修复原因（不可为空）。返回 attempt/override/script 路径与记录。
    run_dir = run_dir.resolve()
    _require_clean_tracked_repository("create")
    manifest = load_manifest(run_dir)
    # 仅在“已重建 / 需审查 / 需介入”状态下允许创建修复。
    if manifest["status"] not in {"reconstructed", "review_required", "needs_intervention"}:
        raise ValueError(f"run in state {manifest['status']!r} cannot create an intervention")
    if not reason.strip():
        raise ValueError("intervention reason cannot be empty")
    identifier, attempt = _next_attempt(run_dir)
    attempt.mkdir(parents=True)
    base_candidate = _base_candidate(run_dir)  # 选定修复起点候选
    inputs = _snapshot_candidate(run_dir, attempt, base_candidate)  # 快照只读输入
    script = attempt / "transform.py"
    script.write_text(TEMPLATE, encoding="utf-8")  # 写入兜底脚本模板
    # 写入空的结构化 override 骨架：默认无操作，并提示优先用结构化操作、仅在
    # schema 无法表达时才改用 transform.py。
    write_json(
        attempt / "override.json",
        {
            "format": OVERRIDE_FORMAT,
            "base_candidate": base_candidate,
            "operations": [],
            "notes": "Prefer a structured operation; use transform.py only when this schema cannot express the repair.",
        },
    )
    # 审计记录：记录源码版本号 repo_head（应用时校验一致）、输入指纹、初始判定等。
    record = {
        "format": INTERVENTION_FORMAT,
        "id": identifier,
        "status": "draft",
        "reason": reason.strip(),
        "created_at": now_iso(),
        "repo_head": _source_revision(),
        "repo_dirty_before": [],
        "base_candidate": base_candidate,
        "inputs": inputs,
        "outputs": {},
        "error": None,
        "judgment": "pending_application",
    }
    write_json(attempt / "intervention.json", record)
    manifest["status"] = "needs_intervention"
    manifest.setdefault("interventions", []).append(relative_to(attempt, run_dir))
    save_manifest(run_dir, manifest)
    return {
        "attempt": str(attempt),
        "override": str(attempt / "override.json"),
        "script": str(script),
        "record": record,
    }


def _override_schema() -> dict[str, Any]:
    # 载入结构化 override 的 JSON Schema（用于校验 override.json）。
    return read_json(_repository_root() / "schemas" / "structured-override.schema.json")


def _scene_object_locations(scene: dict[str, Any]) -> list[tuple[list[dict[str, Any]], int, dict[str, Any]]]:
    # 广度遍历 scene 及其 components 树，收集所有对象的“定位三元组”：
    #   (所在 objects 列表, 在该列表中的下标, 对象本身)。
    # 便于按 object_id 精确定位并原地修改/删除对象。
    output: list[tuple[list[dict[str, Any]], int, dict[str, Any]]] = []
    containers: list[dict[str, Any]] = [scene, *list(scene.get("components", []))]
    while containers:
        container = containers.pop(0)
        objects = container.setdefault("objects", [])
        output.extend((objects, index, item) for index, item in enumerate(objects))
        containers.extend(container.get("components", []))
    return output


def _apply_structured_override(attempt: Path, payload: dict[str, Any]) -> Path:
    # 将结构化 override 的一系列操作应用到基准 scene，产出 output/scene.json。
    # 这是首选修复路径：完全由 schema 约束的声明式几何/样式调整，无需执行任意代码。
    # 先用 JSON Schema 校验 payload，收集并排序所有错误后统一报出。
    errors = sorted(
        Draft202012Validator(_override_schema()).iter_errors(payload), key=lambda item: list(item.path)
    )
    if errors:
        rendered = "; ".join(
            f"{'.'.join(map(str, item.path)) or '<root>'}: {item.message}" for item in errors
        )
        raise ValueError(f"invalid structured override: {rendered}")
    operations = payload["operations"]
    if not operations:
        raise ValueError("structured override has no operations")
    scene = read_json(attempt / "input" / "scene.json")  # 以只读输入 scene 为基准
    for operation in operations:
        kind = operation["op"]
        # 每次操作前重新定位（因前序操作可能改变对象集合）。
        locations = _scene_object_locations(scene)
        matches = [entry for entry in locations if str(entry[2].get("id")) == operation.get("object_id")]
        if kind == "add_object":
            # 新增对象：要求 value.id 存在且不与现有对象重复，追加到根 objects。
            value = dict(operation.get("value") or {})
            if not value.get("id"):
                raise ValueError("add_object requires value.id")
            if any(str(entry[2].get("id")) == str(value["id"]) for entry in locations):
                raise ValueError(f"add_object ID already exists: {value['id']}")
            scene.setdefault("objects", []).append(value)
            continue
        # 除新增外的操作，必须唯一命中一个目标对象。
        if len(matches) != 1:
            raise ValueError(
                f"{kind} requires exactly one object match for {operation.get('object_id')!r}; got {len(matches)}"
            )
        container, index, item = matches[0]
        if kind == "remove_object":
            container.pop(index)  # 删除对象
        elif kind == "replace_object":
            # 整体替换对象，但必须保持 id 不变（object_id 一致性）。
            value = dict(operation.get("value") or {})
            if str(value.get("id")) != str(item.get("id")):
                raise ValueError("replace_object value.id must preserve object_id")
            container[index] = value
        elif kind == "set_z":
            item["z"] = float(operation["z"])  # 调整图层顺序（z 序）
        elif kind == "set_bbox":
            item["bbox"] = [float(value) for value in operation["bbox"]]  # 调整包围盒几何
        elif kind == "set_crop":
            # 设置或清除裁剪：crop 为 None 时移除 crop 字段，否则整体替换。
            if operation.get("crop") is None:
                item.pop("crop", None)
            else:
                item["crop"] = dict(operation["crop"])
        elif kind == "set_dash":
            # 调整描边虚线样式：写入 canonical_style.source_style.dashes；
            # 若带 line_cap，同步更新 source_style 与 stroke 的线帽样式。
            canonical = item.setdefault("canonical_style", {})
            source_style = canonical.setdefault("source_style", {})
            source_style["dashes"] = str(operation["dashes"])
            if "line_cap" in operation:
                source_style["line_cap"] = operation["line_cap"]
                canonical.setdefault("stroke", {})["line_cap"] = operation["line_cap"]
        else:  # guarded by JSON Schema
            # 理论上不可达：op 取值已被 JSON Schema 限定。
            raise AssertionError(kind)
    output = attempt / "output" / "scene.json"
    write_json(output, scene)  # 产出修复后的 scene
    return output


def _copy_after_evidence(run_dir: Path, attempt: Path, candidate: dict[str, Any]) -> None:
    # 把已发布候选目录中的证据文件回拷到 attempt/output/，
    # 使本次尝试的 output 保存修复后候选的完整快照（scene/pptx/pdf/png/audit/metrics）。
    # 跳过缺失文件与已是同一文件的目标，避免自我覆盖。
    candidate_dir = run_dir / "candidates" / str(candidate["name"])
    output = attempt / "output"
    output.mkdir(parents=True, exist_ok=True)
    for name in ("scene.json", "candidate.pptx", "candidate.pdf", "candidate.png", "audit.json", "metrics.json"):
        source = candidate_dir / name
        destination = output / name
        if not source.is_file() or (destination.exists() and source.samefile(destination)):
            continue
        shutil.copy2(source, destination)


def apply_intervention(run_dir: Path, attempt_id: str) -> dict[str, Any]:
    # 应用一次已创建的修复尝试，是修复闭环的第二步（也是核心）。
    # 总体流程：
    #   1) 校验 run 状态与 attempt 目录合法性（非符号链接、位于 run 内、已在 manifest 登记）；
    #   2) 校验审计记录身份、状态为 draft、源码版本 repo_head 未变、各输入文件哈希未变；
    #   3) 快照源码指纹（repo guard），置记录状态为 running；
    #   4) 执行修复：有 override 操作走结构化 override，否则在沙箱执行 transform.py；
    #   5) 校验源码指纹前后一致（防止修复篡改 harness 源码）；
    #   6) 校验产物存在（output/scene.json 或 output/candidate.pptx）；
    #   7) 将产物审计为新候选（publish_intervention_candidate），回拷证据；
    #   8) 用 review.publish_final_set 重新发布 final.pptx/pdf/png/scene；
    #   9) 再次校验源码指纹未变，更新审计记录、manifest 与 repair 请求报告。
    run_dir = run_dir.resolve()
    _require_clean_tracked_repository("apply")
    manifest = load_manifest(run_dir)
    if manifest["status"] not in {"needs_intervention", "review_required"}:
        raise ValueError(f"run in state {manifest['status']!r} cannot apply an intervention")
    if len(attempt_id) != 3 or not attempt_id.isdigit():
        raise ValueError("attempt ID must be a three-digit number")
    interventions_path = run_dir / "interventions"
    attempt_path = interventions_path / attempt_id
    # 拒绝符号链接目录，防止路径重定向逃逸。
    if interventions_path.is_symlink() or attempt_path.is_symlink():
        raise ValueError("intervention directories must not be symlinks")
    attempt = attempt_path.resolve(strict=True)
    interventions_root = interventions_path.resolve(strict=True)
    # 确认 attempt 解析后仍位于 interventions 根目录之内。
    try:
        attempt.relative_to(interventions_root)
    except ValueError as exc:
        raise ValueError("intervention attempt escapes the run") from exc
    _assert_attempt_tree_safe(attempt)
    record_path = attempt / "intervention.json"
    script = attempt / "transform.py"
    if not record_path.is_file() or not script.is_file():
        raise FileNotFoundError(f"intervention {attempt_id} is incomplete")
    record = read_json(record_path)
    # 审计记录的身份必须与目录一致。
    if record.get("format") != INTERVENTION_FORMAT or record.get("id") != attempt_id:
        raise ValueError("intervention record identity does not match its directory")
    if relative_to(attempt, run_dir) not in manifest.get("interventions", []):
        raise ValueError("intervention attempt is not registered in the run manifest")
    # 已应用过的尝试不可变，须新建尝试；防止重复/篡改应用。
    if record.get("status") != "draft":
        raise ValueError("an applied intervention is immutable; create a new attempt")
    # 源码自创建以来若发生变化则拒绝（保证修复基于同一份 harness）。
    if record.get("repo_head") != _source_revision():
        raise ValueError("harness source changed since intervention creation; create a new attempt")
    # 逐一校验只读输入文件仍在 attempt 内、且哈希与大小与创建时一致。
    for relative, facts in record.get("inputs", {}).items():
        path = (attempt / relative).resolve()
        if not is_within(path, attempt) or not path.is_file():
            raise ValueError(f"intervention input is missing or escaped: {relative}")
        if sha256_file(path) != facts.get("sha256") or path.stat().st_size != facts.get("size"):
            raise ValueError(f"intervention input changed after creation: {relative}")
    override_path = attempt / "override.json"
    # 记录 transform.py 与 override.json 的哈希，作为本次应用的溯源指纹。
    transform_sha = sha256_file(script)
    override_sha = sha256_file(override_path) if override_path.is_file() else None
    before: list[str] = []
    record["status"] = "running"
    record["repo_dirty_before"] = before
    record["transform_sha256"] = transform_sha
    record["override_sha256"] = override_sha
    write_json(record_path, record)
    # 快照源码指纹（guard）：任何异常都记录为 failed 并抛出。
    try:
        guard_repository, fingerprint_before = _repo_guard_snapshot()
    except Exception as exc:
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": f"repository guard failed: {type(exc).__name__}: {exc}",
                "repo_dirty_after": _tracked_status(),
            }
        )
        write_json(record_path, record)
        raise
    result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess([], 1, "", "not executed")
    after = before
    fingerprint_after = fingerprint_before
    guard_head = record["repo_head"]
    try:
        # 决定修复路径：override.json 有 operations 走结构化 override（不执行代码）；
        # 否则在隔离沙箱内执行 transform.py。
        override = read_json(override_path) if override_path.is_file() else {"operations": []}
        if override.get("operations"):
            try:
                _prepare_sandbox_directories(attempt)  # 准备 output/tmp/cache
                _apply_structured_override(attempt, override)  # 声明式改写 scene.json
                result = subprocess.CompletedProcess([], 0, "structured override applied\n", "")
            except Exception as exc:
                # 结构化 override 失败：伪造非零返回，交由后续统一处理为 failed。
                result = subprocess.CompletedProcess([], 1, "", f"{type(exc).__name__}: {exc}\n")
        else:
            result = _run_python_transform(run_dir, attempt, script)  # 沙箱执行脚本
        _assert_attempt_tree_safe(attempt)  # 执行后再次确认目录树安全
        # 保存脚本/操作的标准输出与错误日志。
        (attempt / "stdout.log").write_text(result.stdout, encoding="utf-8", errors="replace")
        (attempt / "stderr.log").write_text(result.stderr, encoding="utf-8", errors="replace")
        after = _tracked_status()
        fingerprint_after = _tracked_fingerprint()  # 修复后源码指纹
        guard_head = record["repo_head"]
    except Exception as exc:
        # 执行阶段异常：记录源码状态与错误后标记 failed 并抛出。
        after = _tracked_status()
        fingerprint_after = _tracked_fingerprint()
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "repo_dirty_after": after,
            }
        )
        write_json(record_path, record)
        raise
    finally:
        shutil.rmtree(guard_repository.parent, ignore_errors=True)  # 清理临时 guard 目录
    # 关键完整性校验：若源码指纹在修复前后发生变化，说明修复越权改动了 harness 源码，
    # 直接判定失败并中止（不发布任何产物）。
    if after != before or fingerprint_after != fingerprint_before:
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": "tracked repository changed during intervention",
                "repo_dirty_after": after,
                "repo_fingerprint_changed": True,
            }
        )
        write_json(record_path, record)
        raise RuntimeError(record["error"])
    record["guard_repository_head"] = guard_head
    # 修复进程返回非零：取 stderr 最后一行作为摘要，记录 failed 并返回（非抛出）。
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "no stderr"
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": f"transform exited with status {result.returncode}: {detail}",
                "exit_code": result.returncode,
                "repo_dirty_after": after,
            }
        )
        write_json(record_path, record)
        return record

    output = attempt / "output"
    scene = output / "scene.json"
    pptx = output / "candidate.pptx"
    # 产物门槛：必须至少产出 scene.json 或 candidate.pptx 之一，否则视为失败。
    if not scene.is_file() and not pptx.is_file():
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": "transform produced neither output/scene.json nor output/candidate.pptx",
                "repo_dirty_after": after,
            }
        )
        write_json(record_path, record)
        return record

    # 将修复产物审计并发布为一个新的候选（含 LibreOffice 回渲、结构诊断等）。
    from .orchestration.reconstruct import publish_intervention_candidate

    try:
        candidate = publish_intervention_candidate(run_dir, attempt)
    except Exception as exc:
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": f"candidate audit failed: {type(exc).__name__}: {exc}",
                "repo_dirty_after": _tracked_status(),
            }
        )
        write_json(record_path, record)
        raise
    _copy_after_evidence(run_dir, attempt, candidate)  # 回拷候选证据到 attempt/output
    # 用修复后候选重新发布 run 的用户可见 final 产物（pptx/pdf/png/scene）。
    from .review import publish_final_set

    final_paths = publish_final_set(
        run_dir,
        {
            "pptx": run_dir / str(candidate["pptx"]),
            "pdf": run_dir / str(candidate["pdf"]),
            "png": run_dir / str(candidate["png"]),
            "scene": run_dir / str(candidate["scene"]),
        },
    )
    # 发布 final 后再次核对源码指纹未变（发布过程也不得触碰 harness 源码）。
    final_status = _tracked_status()
    final_fingerprint = _tracked_fingerprint()
    if final_status or final_fingerprint != fingerprint_before:
        record.update(
            {
                "ok": False,
                "status": "failed",
                "error": "tracked repository changed while publishing intervention evidence",
                "repo_dirty_after": final_status,
                "repo_fingerprint_changed": True,
            }
        )
        write_json(record_path, record)
        raise RuntimeError(record["error"])
    after = final_status
    # 汇总 output 目录下所有产物文件的哈希与大小，写入审计记录。
    outputs: dict[str, Any] = {}
    for path in output.rglob("*"):
        if path.is_file():
            outputs[relative_to(path, attempt)] = {
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
    # 标记本次修复成功完成，记录候选、final 路径与后续判定（提示人工/模型复检渲染）。
    record.update(
        {
            "ok": True,
            "status": "complete",
            "error": None,
            "repo_dirty_after": after,
            "outputs": outputs,
            "candidate": candidate,
            "final": final_paths,
            "judgment": "inspect_repaired_libreoffice_render",
        }
    )
    write_json(record_path, record)
    # 更新 run manifest：状态回到 reconstructed，登记 intervention 阶段结果与 final 哈希。
    manifest = load_manifest(run_dir)
    manifest["status"] = "reconstructed"
    final_sha256 = {
        key: sha256_file(run_dir / relative) for key, relative in final_paths.items()
    }
    manifest.setdefault("stages", {})["intervention"] = {
        "status": "complete",
        "attempt": relative_to(attempt, run_dir),
        "candidate": candidate,
        "final": final_paths,
        "final_sha256": final_sha256,
    }
    # 若存在修复请求报告，则更新其状态为“已修复、需模型复检”，并同步为 review 请求，
    # 附上渲染图、整页对比、审计、指标与拼图等证据；manifest 增记 repair 阶段。
    request_path = run_dir / "reports" / "repair_request.json"
    if request_path.is_file():
        request = read_json(request_path)
        request.update(
            {
                "status": "repaired_model_inspection_required",
                "candidate": candidate["name"],
                "libreoffice_render": candidate["png"],
                "full_page_comparison": candidate["comparison"],
                "audit": candidate["audit"],
                "metrics": candidate["metrics"],
                "montages": candidate["montages"],
            }
        )
        write_json(request_path, request)
        write_json(run_dir / "reports" / "review_request.json", request)
        manifest["stages"]["repair"] = {
            "status": "reinspection_required",
            "request": relative_to(request_path, run_dir),
            "request_sha256": sha256_file(request_path),
            "candidate": candidate["name"],
        }
    save_manifest(run_dir, manifest)
    return record
