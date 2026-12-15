#!/usr/bin/env python3
"""Render a harness scene while preserving PDF fill/stroke transparency.

The project renderer intentionally has a narrow style schema and currently
drops alpha values during scene conversion. This wrapper reuses that renderer
and adds the missing DrawingML ``a:alpha`` nodes without copying its logic.

中文模块概述：
本模块是 render_scene.py 的“透明度增强”包装器。基础渲染器的样式模式较窄，在场景
转换时会丢弃 alpha(不透明度)信息。本包装器复用基础渲染器，不复制其逻辑，而是临时
替换(monkey-patch)其若干方法，在生成的 DrawingML 颜色节点上补写缺失的
<a:alpha> 透明度节点，从而还原 PDF 的填充/描边透明度。

图形学背景：DrawingML 用 <a:srgbClr> 的子节点 <a:alpha val="..."> 表示颜色不
透明度，val 取 0..100000 的千分制(100000=完全不透明)。alpha 越小越透明，显示时
与下层内容做 alpha 合成(混合)。本模块只负责写入该值，实际混合由渲染器/阅读器完成。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pptx.oxml.xmlchemy import OxmlElement


from . import render_scene as _renderer


def _set_alpha(nodes: list[Any], alpha: Any) -> None:
    """在给定的颜色节点上设置 alpha(不透明度) 子节点。

    参数 nodes 为一组 <a:srgbClr> 颜色节点；alpha 为 0..1 的不透明度(会被钳制到该
    区间)。先清除各节点已有的 alpha 子节点；当 alpha 近似为 1(完全不透明)时不写入，
    否则按千分制(alpha*100000)写入 <a:alpha val="...">。
    """
    value = max(0.0, min(1.0, float(alpha)))  # 不透明度钳制到 [0,1]
    for color_node in nodes:
        # 先移除已有 alpha 子节点，避免重复。
        for child in list(color_node):
            if child.tag.endswith("}alpha"):
                color_node.remove(child)
        if value >= 0.999999:
            continue  # 完全不透明则无需写入 alpha
        node = OxmlElement("a:alpha")
        node.set("val", str(int(round(value * 100_000))))  # 不透明度 → 千分制
        color_node.append(node)


def render(
    scene_path: Path, output_path: Path, *, base_dir: Path | None = None
) -> dict[str, Any]:
    """渲染场景并保留透明度：临时替换基础渲染器方法以补写 alpha，再委托其渲染。

    通过 monkey-patch 三处：_set_shape_style(填充/描边补 alpha)、_render_preset
    (补形状调整参数 adjustments)、_render_connector(补连接线描边 alpha 并关闭主题
    效果)。渲染完成后在 finally 中复原，确保同一进程渲染多个候选时互不污染。
    """
    renderer = _renderer
    # 保存原始函数/方法引用，用于渲染后复原。
    original = renderer._set_shape_style
    original_render_preset = renderer.SceneRenderer._render_preset
    original_render_connector = renderer.SceneRenderer._render_connector

    def disable_theme_effect(shape: Any) -> None:
        """关闭形状的继承阴影与主题效果(effectRef idx=0)，保证跨渲染器一致。"""
        try:
            shape.shadow.inherit = False
        except (AttributeError, NotImplementedError):
            pass
        for effect_ref in shape._element.xpath("./p:style/a:effectRef"):
            effect_ref.set("idx", "0")

    def set_shape_style(shape: Any, style: dict[str, Any]) -> None:
        """替换版样式设置：先调用原逻辑，再对填充色与描边色补写 alpha。"""
        original(shape, style)
        # 给纯色填充的颜色节点补 alpha(fill_alpha)。
        _set_alpha(
            shape._element.xpath("./p:spPr/a:solidFill/a:srgbClr"),
            style.get("fill_alpha", 1.0),
        )
        # 给描边(line)的填充颜色节点补 alpha(line.alpha)。
        _set_alpha(
            shape._element.xpath("./p:spPr/a:ln/a:solidFill/a:srgbClr"),
            style.get("line", {}).get("alpha", 1.0),
        )

    def render_preset(self: Any, shapes: Any, obj: dict[str, Any]) -> Any:
        """替换版预设形状渲染：先按原逻辑生成，再套用几何调整参数 adjustments。

        adjustments 为 DrawingML 预设几何的可调控制柄比例值。支持字典(取
        radius_ratio)或序列两种形式；逐项写入，超出形状可调数量则停止。
        """
        shape = original_render_preset(self, shapes, obj)
        adjustments = obj.get("adjustments", [])
        if isinstance(adjustments, Mapping):
            if "radius_ratio" in adjustments:
                adjustments = [adjustments["radius_ratio"]]  # 圆角半径比例
            else:
                return shape
        if not isinstance(adjustments, Sequence) or isinstance(
            adjustments, (str, bytes)
        ):
            return shape
        for index, value in enumerate(adjustments):
            if index >= len(shape.adjustments):
                break  # 超出该预设可调控制柄数量
            shape.adjustments[index] = float(value)  # 写入调整比例
        return shape

    def render_connector(self: Any, shapes: Any, obj: dict[str, Any]) -> Any:
        """替换版连接线渲染：先按原逻辑生成，再关闭主题效果并给描边补 alpha。"""
        connector = original_render_connector(self, shapes, obj)
        disable_theme_effect(connector)
        # 给连接线描边颜色节点补 alpha(style.alpha)。
        _set_alpha(
            connector._element.xpath("./p:spPr/a:ln/a:solidFill/a:srgbClr"),
            obj.get("style", {}).get("alpha", 1.0),
        )
        return connector

    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    # 安装替换方法(monkey-patch)。
    renderer._set_shape_style = set_shape_style
    renderer.SceneRenderer._render_preset = render_preset
    renderer.SceneRenderer._render_connector = render_connector
    try:
        return renderer.SceneRenderer(
            scene, scene_path.resolve(), base_dir=base_dir
        ).render(output_path.resolve())
    finally:
        # Rendering several candidates in one process must not stack wrapper
        # functions or leak candidate-specific behavior into later renders.
        # 复原被替换的方法，避免在同一进程内渲染多个候选时叠加包装或泄漏行为。
        renderer._set_shape_style = original
        renderer.SceneRenderer._render_preset = original_render_preset
        renderer.SceneRenderer._render_connector = original_render_connector


def main() -> int:
    """命令行入口：读取场景 → 保留透明度渲染为 PPTX → 打印清单。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    manifest = render(args.scene.resolve(), args.output.resolve())
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
