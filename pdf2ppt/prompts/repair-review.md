# LibreOffice 回渲检查与修复

读取 `reports/repair_request.json`，分别查看源渲染、LibreOffice 回渲和并排 comparison；不要只依据 MAE/IoU。

先检查字体：字体替换、字号/粗细、基线、旋转、乱码、裁切和重叠。再检查填充/描边颜色、透明度、渐变方向与色标。然后检查公式轮廓是否缺失、重复、变形、错位或裁切。最后检查普通图形、箭头、虚线、图片、z-order 和页面尺寸。

若报告存在 `native_text.raster_fallback`，确认裁图视觉无误、成功替换的源文字
已移除，且原对象保存在 `source_text_objects` 快照中。无法裁图的文字仍须保留；
检查快照中 `source_text_raw`/`text` 的语义可靠性。若存在
`stable_shapes.gradients.unsupported` 记录，必须结合 Pattern/Shading 原因检查，
不要凭颜色近似臆造渐变。

无可见缺陷时保留现有 final。发现真实缺陷时写清对象与现象，创建最小 run-local intervention；apply 后必须再次查看新 candidate PNG 和 comparison。诊断告警是排查线索，不是发布门禁。
