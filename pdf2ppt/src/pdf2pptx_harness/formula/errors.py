"""Formula restoration errors with machine-readable diagnostics."""
# 中文模块概述：
# 本模块定义公式还原（formula restoration）流程中使用的异常类型。
# 该异常在携带纯文字错误信息之外，还可附带机器可读的“审计信息(audit)”字典，
# 便于上层编排（orchestration）在硬性校验失败时也能持久化保留诊断证据。

from __future__ import annotations

from typing import Any, Mapping


class FormulaRestorationError(RuntimeError):
    """A hard formula-restoration failure.

    ``audit`` is deliberately attached to the exception so orchestration can
    persist useful evidence even when the hard gate rejects a reconstruction.
    """

    # 中文说明：表示一次“硬性”的公式还原失败（无法继续，直接抛出终止）。
    # 参数 audit 会被特意挂在异常对象上，这样即使硬性校验拒绝了本次重建，
    # 编排层仍能读取到有用的审计证据（例如聚类/渲染的中间统计信息）。

    def __init__(self, message: str, *, audit: Mapping[str, Any] | None = None) -> None:
        # message：人类可读的错误描述；audit：可选的审计字典（拷贝一份保存，避免外部改动）。
        super().__init__(message)
        self.audit = dict(audit or {})
