#!/usr/bin/env python3
"""Checkout-friendly entry point; equivalent to ``pdf2pptx-harness``."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))

from pdf2pptx_harness.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
