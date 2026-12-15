"""Pure Scene-IR helpers for formula overlays."""
# 中文模块概述：
# 本模块提供操作“场景中间表示(Scene-IR)”的纯函数工具，专门处理公式叠加层。
# 场景是一个字典，其中 objects 为对象列表，每个对象含 id、type、z（层叠顺序）等字段。
# 这里的“纯函数”指不修改输入、只返回新场景，从而保证重复执行结果一致（幂等）。

from __future__ import annotations

from copy import deepcopy
import math
from typing import Any, Mapping, Sequence


def _is_formula_layer(item: Mapping[str, Any]) -> bool:
    # 判断某个场景对象是否属于“公式叠加层”。
    # 判定规则：显式标注 role=="formula_overlay" 即认定为公式层；
    # 否则回退到启发式判断：类型为 image、id 以 "FORMULA_" 开头、且 source 以 "formula_only.pdf" 结尾。
    if item.get("role") == "formula_overlay":
        return True
    return (
        item.get("type") == "image"
        and str(item.get("id", "")).startswith("FORMULA_")
        and str(item.get("source", "")).endswith("formula_only.pdf")
    )


def place_formula_layers_on_top(
    scene: Mapping[str, Any],
    formula_layers: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return a new scene with formula overlays ordered above every object.

    The function never mutates either argument. Existing formula overlays are
    replaced, making repeated reconstruction idempotent.
    """

    # 中文说明：返回一个新场景，把所有公式叠加层放到全部对象“之上”（z 值最大）。
    # 该函数不修改任何入参（全程 deepcopy）；已有的公式层会被替换掉，因此重复重建是幂等的。
    # 参数：scene 原始场景；formula_layers 待放到顶层的公式层序列。
    result = deepcopy(dict(scene))
    source_objects = scene.get("objects", [])
    if not isinstance(source_objects, list):
        raise ValueError("scene.objects must be a list")
    # 保留所有“非公式”对象（旧的公式层被剔除，稍后用新的替换）。
    objects = [deepcopy(item) for item in source_objects if not _is_formula_layer(item)]
    object_ids = {str(item.get("id")) for item in objects}
    layer_ids = [str(layer.get("id")) for layer in formula_layers]
    # 校验：公式层 id 必须互不重复。
    if len(layer_ids) != len(set(layer_ids)):
        raise ValueError("formula layer IDs must be unique")
    # 校验：公式层 id 不能与保留下来的非公式对象 id 冲突。
    collisions = sorted(object_ids.intersection(layer_ids))
    if collisions:
        raise ValueError(f"formula layer IDs collide with non-formula objects: {collisions}")

    # 收集所有保留对象的 z 值，用于计算叠放到最上层所需的起始 z。
    z_values: list[float] = []
    for item in objects:
        try:
            value = float(item.get("z", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid scene z value on {item.get('id')!r}") from exc
        if not math.isfinite(value):
            raise ValueError(f"non-finite scene z value on {item.get('id')!r}")
        z_values.append(value)
    # 顶层起始 z：现有最大 z 再 +1（无对象时默认从 0 开始）。
    top_z = max(z_values, default=-1.0) + 1.0
    for index, source_layer in enumerate(formula_layers):
        layer = deepcopy(dict(source_layer))
        # 公式层必须是图片类型。
        if layer.get("type") != "image":
            raise ValueError(f"formula layer {layer.get('id')!r} must be an image")
        layer["role"] = "formula_overlay"
        # 依次递增 z，保证公式层彼此之间也维持传入顺序，且整体高于所有其他对象。
        layer["z"] = top_z + index
        objects.append(layer)
    # 按 (z, id) 排序，得到确定性的层叠顺序。
    result["objects"] = sorted(
        objects,
        key=lambda item: (float(item.get("z", 0.0)), str(item.get("id", ""))),
    )
    # 记录溯源信息(provenance)：说明公式采用透明 PNG 叠加、不可编辑及层数量。
    provenance = deepcopy(result.get("provenance", {}))
    if not isinstance(provenance, dict):
        raise ValueError("scene.provenance must be an object when present")
    provenance["formula"] = {
        "policy": "transparent PNG formula clusters above all reconstructed objects",
        "editable": False,
        "layer_count": len(formula_layers),
    }
    result["provenance"] = provenance
    return result


# A concise alias for callers migrating from the original experiment.
# 中文说明：为从早期实验代码迁移的调用者提供的简洁别名，等价于上面的函数。
merge_formula_layers = place_formula_layers_on_top
