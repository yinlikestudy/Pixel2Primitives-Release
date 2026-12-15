from __future__ import annotations

from copy import deepcopy

import pytest

from pdf2pptx_harness.formula import place_formula_layers_on_top


def test_preserves_scene_and_places_formula_above_without_mutating_inputs() -> None:
    # Formula/top-layer portion migrated from pdf_pipeline_all's SceneMergeTests.
    scene = {
        "objects": [
            {"id": "S0", "type": "preset_shape", "z": 2},
            {"id": "I0", "type": "image", "z": 1, "path": "assets/native.png"},
        ],
        "provenance": {"shape": {"policy": "exact"}},
    }
    layers = [
        {
            "id": "FORMULA_0000",
            "type": "image",
            "bbox": [0, 0, 1, 1],
            "path": "assets/formula/formula_0000.png",
            "role": "formula_overlay",
        }
    ]
    original_scene = deepcopy(scene)
    original_layers = deepcopy(layers)
    merged = place_formula_layers_on_top(scene, layers)
    assert [item["id"] for item in merged["objects"]] == ["I0", "S0", "FORMULA_0000"]
    assert merged["objects"][-1]["z"] > max(item["z"] for item in scene["objects"])
    assert scene == original_scene
    assert layers == original_layers
    assert merged["provenance"]["shape"] == {"policy": "exact"}
    assert merged["provenance"]["formula"]["layer_count"] == 1


def test_reapplying_formula_layers_is_idempotent() -> None:
    scene = {"objects": [{"id": "S0", "type": "freeform", "z": 5}]}
    first_layers = [
        {"id": "FORMULA_0000", "type": "image", "path": "assets/formula/old.png"}
    ]
    second_layers = [
        {"id": "FORMULA_0000", "type": "image", "path": "assets/formula/new.png"}
    ]
    first = place_formula_layers_on_top(scene, first_layers)
    second = place_formula_layers_on_top(first, second_layers)
    assert [item["id"] for item in second["objects"]].count("FORMULA_0000") == 1
    assert second["objects"][-1]["path"] == "assets/formula/new.png"


def test_formula_layer_id_may_not_collide_with_non_formula_object() -> None:
    scene = {"objects": [{"id": "F0", "type": "freeform", "z": 0}]}
    layers = [{"id": "F0", "type": "image", "path": "assets/formula/f.png"}]
    with pytest.raises(ValueError, match="collide"):
        place_formula_layers_on_top(scene, layers)
