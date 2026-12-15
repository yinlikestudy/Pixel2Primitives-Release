"""Resolve the renderer without relying on a developer's system layout."""

import os
from pathlib import Path
import shutil


def libreoffice_executable() -> str | None:
    """Prefer 25.8. A broken explicit override must never change renderers silently."""
    override = os.environ.get("PDF2PPTX_LIBREOFFICE")
    if override:
        return shutil.which(override)
    preferred = Path("opt/libreoffice25.8/program/soffice")
    for candidate in (
        Path(__file__).resolve().parents[2] / ".local/libreoffice" / preferred,
        Path("/") / preferred,
        Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("soffice") or shutil.which("libreoffice")
