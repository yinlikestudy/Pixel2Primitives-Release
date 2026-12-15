"""Stable PDF path inventory for the repository-level PDF-to-PPTX harness.

Runs inventory every addressable vector path and send it straight to
deterministic reconstruction.  There is no shape/formula partition stage and
the model is never asked to classify contours.
"""

from __future__ import annotations

from .case_data import initialize_case, prepare_rule_case

__all__ = [
    "initialize_case",
    "prepare_rule_case",
]
