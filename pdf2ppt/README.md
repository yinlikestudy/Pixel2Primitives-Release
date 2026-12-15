# FigureSlide

[Pixel2Primitives](../README.md) · If you already have the repository, run `cd pdf2ppt` from the repository root and skip the clone step.

[中文说明](README.zh-CN.md) · [Contributing](CONTRIBUTING.md) · [Deployment notes](SECURITY.md)

Turn a figure in a paper into an editable PowerPoint slide. Open a PDF, select a page and drag a rectangle around the figure. FigureSlide reads the underlying PDF objects, builds a one-slide PPTX, and renders the slide for a side-by-side check.

![FigureSlide showing a selected transformer diagram in a three-page sample PDF](docs/workspace.png)

The default workflow runs on CPU. No GPU, model weights, API key, browser extension or JavaScript build step is required. A three-page example is generated locally so you can try the tool before uploading your own paper.

## Quick start

Use **Linux with Python 3.11** and **LibreOffice Impress**. The instructions below target Ubuntu 24.04. Other operating systems have not been tested. Windows users can run the Linux version in WSL2.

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

Open [localhost:8765](http://127.0.0.1:8765/) if your browser did not start. To run on a remote machine, omit `--open` and use an SSH tunnel or the workspace's authenticated port preview.

1. Try **Convert to PPTX** on the built-in selection, or open a PDF with **Open PDF** or drag and drop.
2. Click a thumbnail or enter a page number. Drag in any direction to draw a selection. Move it, use the eight handles to resize, or choose **Full page**. Click the selection and use arrow keys for 1 pt steps or Shift + arrows for 5 pt. Esc clears it.
3. Convert and click the preview to compare the original selection with LibreOffice's rendering. Download the file before replacing the result. Open it in PowerPoint to edit the objects.

## What stays editable?

| PDF content | Typical result |
| --- | --- |
| Native text | Editable text boxes, subject to font availability |
| Vector paths | Native shapes or editable freeforms, sometimes split into multiple objects |
| Outlined letters and formulas | Vector artwork with limited text editing |
| Embedded images and scans | Pictures, with no OCR |

A selection produces **one slide**. The app preserves the crop's aspect ratio within PowerPoint's size limits. It cannot recover the original author's exact object groups or infer equations from outlines. Complex clipping, gradients, typefaces, transparency and rotated text can render differently. Leave a little space around arrowheads and text. PDF comments and annotations are omitted.

## Rendering and privacy

- The recommended renderer is **LibreOffice 25.8**, tested with 25.8.7.3. A system install is sufficient to start. To install the preferred build alongside the system version on Debian/Ubuntu x86-64, install `curl` and run `bash scripts/install_render_runtime.sh`. The script verifies the archive checksum and extracts it to `.local/libreoffice`. It also accepts the path to the matching tarball as its first argument.
- An explicit `PDF2PPTX_LIBREOFFICE` path takes precedence, followed by the private install, the standard 25.8 location and the system executable. Set it to the **soffice executable**, not a folder. Install appropriate fonts on the conversion host. PowerPoint may use different fonts when opening the result.
- The browser sends the full file to the host running FigureSlide. Uploaded files and the latest export are stored under `runs/web/`. Use × to delete the current document. Idle files expire after 24 hours by default while the service is running. Reloading opens a new example. Download your result first.
- Upload limits are 50 MB and 500 pages. Choose an unencrypted PDF. Each selection must be at least 6 pt in each dimension, at most 2,400 pt per side, at most 2 million square points and no more than 55:1 in aspect ratio.
- Run `bash start.sh --help` for options including `--port`, `--workers`, `--jobs-root` and `--ttl-hours`. Use one dedicated jobs directory per instance. Start with one worker for memory-intensive figures.

**Use trusted PDFs on a local machine.** The included Flask server is for local use. A crop should not be relied on to remove confidential data. See [deployment notes](SECURITY.md) before operating a shared service.

## Command line

For an already cropped, one-page PDF use a new run directory for each input.

```bash
python tools/pdf2pptx.py init --input /absolute/path/figure.pdf --run runs/figure-01
python tools/pdf2pptx.py status --run runs/figure-01
python tools/pdf2pptx.py reconstruct --run runs/figure-01
```

The CLI retains `final.pptx`, `final.png`, `final.pdf`, the scene and diagnostics. The browser runs the same reconstruction and discards the intermediate working directory. The optional CLI review and intervention tools are separate. The web workflow never executes a user-provided repair script.

| Directory | Purpose |
| --- | --- |
| `web_app/` | Local server, example, selection, background queue and static UI |
| `src/pdf2pptx_harness/` | Extraction, geometry, text recovery, PPTX writing and rendering |
| `tools/`, `configs/`, `schemas/` | CLI entry point, defaults and validation contracts |
| `tests/`, `scripts/` | Regression tests, synthetic PDF generator and renderer installer |

## License

Original project materials, including code and documentation, are offered under [CC BY 4.0](LICENSE). Credit FigureSlide and its contributors, link to the project and [license](https://creativecommons.org/licenses/by/4.0/), and indicate modifications.

Third-party software, fonts and the documents you supply retain their own terms. [PyMuPDF](https://pymupdf.io/) is offered under the AGPL or a commercial license. The project license does not replace dependency licenses. Check the applicable terms before distribution or hosted use.
