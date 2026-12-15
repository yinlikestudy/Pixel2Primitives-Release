"""Stable command-line interface for rule reconstruction and model repair.

用于规则重建与模型修复的稳定命令行接口。

模块概述（中文）：
本文件是“基于图形学的 PDF -> PPTX 转换”重建流程的执行入口，由上层脚本
tools/pdf2pptx.py 调用。它使用 argparse 定义一组子命令，并把解析后的参数
分发（dispatch）到各编排（orchestration）与处理函数：

  - doctor       : 检查 Python、LibreOffice、字体等运行环境依赖；
  - init         : 清点输入 PDF 的每一条矢量路径，准备可复现（确定性）的重建；
  - adopt-case   : 从旧案例复用/重新清点 input.pdf（忽略其公式划分）；
  - reconstruct  : 执行规则重建 -> LibreOffice 渲染 -> 对比 -> 发布；
  - review       : 可选地记录一次视觉决策，或选择另一个候选结果；
  - intervention : 可选地创建（create）或应用（apply）案例内的局部修复；
  - status       : 展示某次 run 的当前状态及允许的后续动作；
  - batch        : 批量重建本地语料库根目录下所有已完成的案例。

整体流向：main() 解析命令行 -> dispatch() 按 args.command 分派 ->
调用对应编排函数 -> 结果以 JSON 打印到标准输出，异常时打印错误并返回非零码。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from .doctor import doctor
from .intervention import apply_intervention, create_intervention
from .orchestration.runs import adopt_case, create_run, load_manifest, status_run
from .provenance import repository_provenance
from .review import apply_review
from .utils import write_json


def _json(value: Any) -> None:
    # 将任意值以 UTF-8（不转义非 ASCII）、缩进 2 的 JSON 形式打印到标准输出。
    print(json.dumps(value, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器（中文）。

    定义顶层解析器及其全部子命令，并为每个子命令声明所需参数。
    子命令通过 dest="command" 记录，供 dispatch() 分派使用。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    # 顶层子命令集合：必须指定其一，选中的名称记录在 args.command 中。
    commands = parser.add_subparsers(dest="command", required=True)

    # doctor：环境自检子命令，无需额外参数。
    commands.add_parser("doctor", help="check Python, LibreOffice, and fonts")

    # init：清点输入 PDF 的所有矢量路径，准备确定性重建。
    init = commands.add_parser(
        "init", help="inventory every vector path and prepare deterministic reconstruction"
    )
    init.add_argument("--input", type=Path, required=True)  # 输入 PDF 路径
    init.add_argument("--run", type=Path, required=True)  # 本次 run 的工作目录

    # adopt-case：从旧案例目录复用并重新清点 input.pdf（忽略旧的公式划分）。
    adopt = commands.add_parser(
        "adopt-case", help="re-inventory input.pdf from an older case; ignore its formula partition"
    )
    adopt.add_argument("--shape-case", type=Path, required=True)  # 旧案例目录
    adopt.add_argument("--run", type=Path, required=True)  # 新 run 的工作目录

    # reconstruct：核心重建子命令——规则重建、LibreOffice 渲染、对比并发布。
    reconstruct = commands.add_parser(
        "reconstruct", help="rule-reconstruct, LibreOffice-render, compare, and publish"
    )
    reconstruct.add_argument("--run", type=Path, required=True)  # 已初始化的 run 目录

    # review：可选地记录一次视觉决策，或选择另一个候选结果。
    review = commands.add_parser(
        "review", help="optionally record a visual decision or select another candidate"
    )
    review.add_argument("--run", type=Path, required=True)  # run 目录
    review.add_argument("--response", type=Path, required=True)  # 评审响应文件

    # intervention：案例内局部修复，含 create/apply 两个二级子命令。
    intervention = commands.add_parser(
        "intervention", help="optionally create or apply a case-local repair"
    )
    # 二级子命令集合，记录在 args.intervention_command 中。
    intervention_commands = intervention.add_subparsers(dest="intervention_command", required=True)
    # create：创建一次修复（需给出原因 reason）。
    create = intervention_commands.add_parser("create")
    create.add_argument("--run", type=Path, required=True)  # run 目录
    create.add_argument("--reason", required=True)  # 创建修复的原因
    # apply：应用一次已存在的修复（按 id 定位）。
    apply = intervention_commands.add_parser("apply")
    apply.add_argument("--run", type=Path, required=True)  # run 目录
    apply.add_argument("--id", required=True)  # 待应用修复的标识

    # status：展示某次 run 的状态与允许的后续动作。
    status = commands.add_parser("status", help="show run state and allowed next actions")
    status.add_argument("--run", type=Path, required=True)  # run 目录

    # batch：批量重建某个本地语料库根目录下所有已完成的案例。
    batch = commands.add_parser("batch", help="reconstruct every completed case below a local corpus root")
    batch.add_argument("--cases-root", type=Path, required=True)  # 案例源根目录
    batch.add_argument("--output-root", type=Path, required=True)  # 输出根目录
    batch.add_argument("--resume", action="store_true")  # 断点续跑：复用已有 manifest
    return parser


def _batch(args: argparse.Namespace) -> dict[str, Any]:
    """批处理流程（中文）：遍历语料库根目录下每个案例并逐一重建。

    流程概要：
      1. 解析源目录与输出目录，校验 harness 仓库处于干净受控状态（保证可复现溯源）；
      2. 逐个案例：可选断点续跑，否则重新采纳（adopt）；对就绪的案例执行重建；
      3. 对完成的案例，将 final.pptx/pdf/png 复制到集中交付目录并记录相对路径；
      4. 收集每个案例的状态/结果或错误，构建批处理画廊与汇总 SUMMARY.json 并返回。
    """
    from .orchestration.gallery import build_batch_gallery
    from .orchestration.reconstruct import reconstruct_run

    cases_root = args.cases_root.resolve()  # 案例源根目录（绝对路径）
    output_root = args.output_root.resolve()  # 输出根目录（绝对路径）
    provenance = repository_provenance()  # 采集 harness 仓库溯源信息
    # 批处理要求受控文件干净，以保证结果可复现；否则直接报错终止。
    if not provenance["tracked_clean"]:
        raise RuntimeError(
            "batch requires a clean tracked harness for reproducible provenance: "
            + "; ".join(provenance["tracked_status"])
        )
    output_root.mkdir(parents=True, exist_ok=True)  # 确保输出根目录存在
    records: list[dict[str, Any]] = []  # 逐案例的结果记录
    # 按名称排序遍历源根目录下的每个子目录（即每个案例）。
    for case in sorted(path for path in cases_root.iterdir() if path.is_dir()):
        run = output_root / case.name  # 该案例对应的输出 run 目录
        try:
            # 断点续跑：若已有 manifest 则直接加载，避免重复采纳。
            if args.resume and (run / "manifest.json").is_file():
                manifest = load_manifest(run)
            else:
                manifest = adopt_case(case, run)  # 从源案例采纳并清点
            # 仅当案例处于就绪/划分完成状态时才执行重建。
            if manifest["status"] in {"ready_for_reconstruction", "partition_complete"}:
                result = reconstruct_run(run)
            else:
                # 否则沿用 manifest 中已有的状态与最终结果快照。
                result = {
                    "status": manifest["status"],
                    "final": manifest.get("stages", {})
                    .get("reconstruction", {})
                    .get("final", {}),
                }
            # 重建成功后，将三类交付产物复制到集中目录。
            if result.get("status") in {"reconstructed", "complete"}:
                delivered: dict[str, str] = {}
                for kind in ("pptx", "pdf", "png"):
                    source = run / f"final.{kind}"  # run 内的产物文件
                    if not source.is_file():
                        # 声明为完成却缺少产物，视为异常。
                        raise FileNotFoundError(
                            f"completed run is missing final.{kind}: {case.name}"
                        )
                    directory = output_root / f"final_{kind}"  # 按类型汇聚的交付目录
                    directory.mkdir(parents=True, exist_ok=True)
                    destination = directory / f"{case.name}.{kind}"
                    shutil.copy2(source, destination)  # 复制并保留元数据
                    delivered[kind] = destination.relative_to(output_root).as_posix()
                result["batch_delivery"] = delivered  # 记录交付相对路径
            records.append({"case": case.name, "status": result.get("status"), "result": result})
        except Exception as exc:
            # 单个案例失败不中断整体批处理；尝试读取其 manifest 状态。
            run_status = None
            if (run / "manifest.json").is_file():
                try:
                    run_status = load_manifest(run)["status"]
                except Exception:
                    pass
            # 若案例被标记为 blocked 则保留该状态，否则记为 failed。
            records.append(
                {
                    "case": case.name,
                    "status": run_status if run_status == "blocked" else "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    gallery = build_batch_gallery(output_root, records)  # 生成批处理预览画廊
    # 汇总本次批处理结果，含成功/失败/阻塞计数与交付目录约定。
    summary = {
        "format": "pdf2pptx-batch-v1",
        "repository": provenance,
        "case_count": len(records),
        "success_count": sum(item["status"] in {"reconstructed", "review_required", "complete"} for item in records),
        "failure_count": sum(item["status"] == "failed" for item in records),
        "blocked_count": sum(item["status"] == "blocked" for item in records),
        "gallery": {"image": gallery["image"], "index": gallery["index"]},
        "deliveries": {
            "pptx": "final_pptx",
            "pdf": "final_pdf",
            "png": "final_png",
        },
        "records": records,
    }
    write_json(output_root / "SUMMARY.json", summary)  # 写出汇总文件
    return summary


def dispatch(args: argparse.Namespace) -> Any:
    """按 args.command 将解析后的参数分派到对应处理/编排函数（中文）。

    每个分支对应一个子命令；未识别的命令会触发断言错误（理论上不会发生，
    因为 argparse 已限定了取值范围）。
    """
    if args.command == "doctor":
        return doctor()  # 环境自检
    if args.command == "init":
        return create_run(args.input, args.run)  # 初始化并清点，创建新 run
    if args.command == "adopt-case":
        return adopt_case(args.shape_case, args.run)  # 采纳旧案例
    if args.command == "reconstruct":
        # 延迟导入重建编排器，避免非重建命令承担其导入开销。
        from .orchestration.reconstruct import reconstruct_run

        return reconstruct_run(args.run.resolve())  # 执行重建
    if args.command == "review":
        return apply_review(args.run, args.response)  # 应用评审响应
    if args.command == "intervention":
        # 二级分派：create 创建修复，否则（apply）应用指定 id 的修复。
        if args.intervention_command == "create":
            return create_intervention(args.run, args.reason)
        return apply_intervention(args.run, args.id)
    if args.command == "status":
        return status_run(args.run)  # 查询 run 状态
    if args.command == "batch":
        return _batch(args)  # 批量重建
    raise AssertionError(args.command)  # 兜底：不应到达


def main(argv: list[str] | None = None) -> int:
    """命令行主入口（中文）：解析参数、分派执行、输出结果并返回退出码。

    退出码约定：
      - 0：正常结束；
      - 1：结果字典中 ok 显式为 False（业务层面失败）；
      - 2：捕获到已知异常（文件缺失/取值错误/运行时错误），错误写入 stderr。
    """
    parser = build_parser()
    args = parser.parse_args(argv)  # 解析命令行参数
    try:
        result = dispatch(args)  # 分派执行，得到结果
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        # 已知异常：以 JSON 形式写入标准错误，返回码 2。
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    _json(result)  # 正常结果打印到标准输出
    if isinstance(result, dict) and result.get("ok") is False:
        return 1  # 业务失败
    return 0


if __name__ == "__main__":
    # 作为脚本直接运行时，以 main() 的返回值作为进程退出码。
    raise SystemExit(main())
