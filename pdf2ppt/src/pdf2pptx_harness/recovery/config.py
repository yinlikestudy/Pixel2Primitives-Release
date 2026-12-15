"""Small, JSON-backed configuration for recovery tolerances."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RecoveryConfig:
    """Recovery tolerances, expressed in PDF points."""

    fill_stroke_match_epsilon_pt: float = 1e-3

    def __post_init__(self) -> None:
        try:
            value = float(self.fill_stroke_match_epsilon_pt)
        except (TypeError, ValueError) as error:
            raise ValueError("fill_stroke_match_epsilon_pt must be numeric") from error
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                "fill_stroke_match_epsilon_pt must be a finite non-negative number"
            )
        object.__setattr__(self, "fill_stroke_match_epsilon_pt", value)


def default_recovery_config_path() -> Path:
    return Path(__file__).resolve().parents[3] / "configs" / "recovery.json"


def load_recovery_config(path: Path | None = None) -> RecoveryConfig:
    """Read the supplied config, or the repository default when omitted."""

    candidate = Path(path).expanduser().resolve() if path is not None else default_recovery_config_path()
    if not candidate.is_file():
        if path is not None:
            raise FileNotFoundError(f"recovery config not found: {candidate}")
        return RecoveryConfig()
    try:
        payload: Any = json.loads(candidate.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid recovery config JSON: {candidate}: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError(f"recovery config must be a JSON object: {candidate}")
    if "recovery" in payload:
        payload = payload["recovery"]
    if not isinstance(payload, dict):
        raise ValueError(f"recovery config section must be an object: {candidate}")
    allowed = {"fill_stroke_match_epsilon_pt"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"unknown recovery config key(s): {', '.join(unknown)}")
    return RecoveryConfig(**payload)


__all__ = ["RecoveryConfig", "default_recovery_config_path", "load_recovery_config"]
