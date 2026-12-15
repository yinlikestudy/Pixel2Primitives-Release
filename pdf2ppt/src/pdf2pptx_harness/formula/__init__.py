"""Formula vector-path rasterization subsystem."""

from .clustering import (
    FormulaCluster,
    cluster_formula_boxes,
    cluster_formula_records,
    pad_and_merge_clusters,
)
from .errors import FormulaRestorationError
from .rendering import (
    AUDIT_FORMAT,
    build_formula_layers,
    extract_formula_drawing_boxes,
    render_formula_layers,
)
from .scene import merge_formula_layers, place_formula_layers_on_top

__all__ = [
    "AUDIT_FORMAT",
    "FormulaCluster",
    "FormulaRestorationError",
    "build_formula_layers",
    "cluster_formula_boxes",
    "cluster_formula_records",
    "extract_formula_drawing_boxes",
    "merge_formula_layers",
    "pad_and_merge_clusters",
    "place_formula_layers_on_top",
    "render_formula_layers",
]
