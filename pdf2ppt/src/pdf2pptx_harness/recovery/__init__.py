"""Editable PDF content recovery primitives."""

from .compound_fill_fix import repair_nonzero_compound_overlaps
from .dash_ooxml import inject_custom_dashes, parse_pdf_dash
from .group_arrow_representation import group_compound_arrows
from .image_clip_restore import restore_rectangular_image_clips
from .native_text import native_text_objects


def recover_scene(*args, **kwargs):
    """Lazily import the high-level service to avoid scene/recovery cycles."""

    from .service import recover_scene as implementation

    return implementation(*args, **kwargs)


def render_recovery_candidate(*args, **kwargs):
    """Lazily import the renderer-facing recovery entry point."""

    from .service import render_recovery_candidate as implementation

    return implementation(*args, **kwargs)

__all__ = [
    "group_compound_arrows",
    "inject_custom_dashes",
    "native_text_objects",
    "parse_pdf_dash",
    "repair_nonzero_compound_overlaps",
    "recover_scene",
    "render_recovery_candidate",
    "restore_rectangular_image_clips",
]
