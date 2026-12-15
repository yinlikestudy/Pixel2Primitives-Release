# FigureSlide

[Pixel2Primitives](../README.md) · 已克隆仓库时，可以在仓库根目录运行 `cd pdf2ppt`，跳过下方的克隆步骤。

[English](README.md) · [参与开发](CONTRIBUTING.md) · [部署说明](SECURITY.md)

上传整篇 PDF，选中目标页，像截图一样拖出一个矩形，就可以把论文插图转换成一页 PowerPoint。网页用截图式交互确定范围，转换时读取 PDF 底层的文字、矢量路径和嵌入图片。

![框选论文中的模型结构图](docs/workspace.png)

## 启动

推荐 Linux、Python 3.11 和 LibreOffice 25.8。下面以 Ubuntu 24.04 为例。只需要 CPU，无需模型、API 密钥、浏览器插件或前端编译环境。其他系统尚未实测，Windows 用户可在 WSL2 的 Linux 环境运行。

```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip git fontconfig fonts-liberation fonts-crosextra-carlito librsvg2-2 libreoffice-impress

git clone https://github.com/yinlikestudy/Pixel2Primitives-Release.git
cd Pixel2Primitives-Release/pdf2ppt
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
bash start.sh --open
```

浏览器访问 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。在远程开发机上运行时，省略 `--open`，通过开发工具的端口预览或 SSH 转发访问。

## 使用

1. 网页会在本地生成三页示例，第一张已框选。可直接点「转换为 PPTX」，也可以点击「上传 PDF」或拖入自己的论文。
2. 左侧选择页面，或在工具栏输入页码。在原图上拖动框选，之后可移动选区或拖动八个控制点调整。选中框后用方向键微调 1 pt，按住 Shift 每次移动 5 pt。Esc 清空选区。
3. 确认右侧预览后，点「转换为 PPTX」。程序将自动裁剪、提取元素、重建并通过 LibreOffice 回渲。点击预览可查看原图与重建图的对比。
4. 下载 PPTX 并用 PowerPoint 打开。换图、刷新或再次转换前请先下载。点击工具栏的 × 可以删除当前文档和转换结果。

## 转换边界

- 每次选区生成一页。支持未加密的 PDF，最多 50 MB、500 页。选区每边为 6 至 2400 pt，长宽比不超过 55 倍，面积不超过 200 万平方点。
- 原生文字尽量保留为文本框，矢量路径转为形状或自由曲线。转曲文字、公式轮廓通常仍是图形。扫描件保留为图片，当前没有 OCR。无法保证恢复原作者的对象分组。
- 请给文字笔画、箭头尖端留少量边缘。复杂裁切、渐变、透明度和字体替换可能影响结果。页面上的批注不会导出。
- 推荐 25.8，实测为 25.8.7.3。系统自带的 LibreOffice 也可启动。如需单独安装推荐版本，在 Debian/Ubuntu x86-64 上安装 curl 后运行 `bash scripts/install_render_runtime.sh`。脚本校验安装包后解压到 `.local/libreoffice`，也可在命令末尾传入匹配的离线压缩包路径。指定 `PDF2PPTX_LIBREOFFICE` 时，请填 soffice 可执行文件的完整路径。系统需安装相应字体。
- 原 PDF 会上传至运行服务的机器，默认保存在 `runs/web/`。服务运行期间每 10 分钟清理一次超过 24 小时未访问的任务。转换中间目录在任务结束后清理。每个文档保留最近一次结果和运行日志。重启后会话失效。
- `bash start.sh --help` 可查看端口、并发数、存储目录与过期时间。建议先使用默认单并发。内置服务适用于本地可信文档，公开部署前请阅读[部署说明](SECURITY.md)。裁剪不具备保密脱敏功能。

## 命令行

对已经裁好的单页 PDF，可在项目根目录运行下面三条命令。每次使用新的运行目录。

```bash
python tools/pdf2pptx.py init --input /absolute/path/figure.pdf --run runs/figure-01
python tools/pdf2pptx.py status --run runs/figure-01
python tools/pdf2pptx.py reconstruct --run runs/figure-01
```

命令行会保留 `final.pptx`、`final.png`、`final.pdf` 和诊断文件。网页使用相同的规则重建逻辑。命令行中另外提供的复核和修复工具不会由网页调用。

## 授权

项目自有代码和文档采用 [CC BY 4.0](LICENSE)，请注明 FigureSlide 及其贡献者、项目来源、[许可证](https://creativecommons.org/licenses/by/4.0/)及所做修改。第三方软件、字体和输入论文沿用各自授权。[PyMuPDF](https://pymupdf.io/) 提供 AGPL 和商业许可，分发或提供在线服务时需单独核对相关条款。
