# Pixel2Primitives

**Geometry-Aware Reconstruction of Editable Scientific Figures**

[Project website](https://yinlikestudy.github.io/Pixel2Primitives-Release/) · [Paper](https://arxiv.org/abs/2612.05044) · [PDF](https://arxiv.org/pdf/2612.05044) · [P2PBench](https://yinlikestudy.github.io/Pixel2Primitives-Release/benchmark.html) · [Dataset preview](https://yinlikestudy.github.io/Pixel2Primitives-Release/dataset.html) · [Figure palettes](https://yinlikestudy.github.io/Pixel2Primitives-Release/palettes.html)

Pixel2Primitives (P2P) turns a scientific figure into an editable PowerPoint slide. It reconstructs text, shapes, and connectors as native slide elements so you can revise a label, move a block, or adjust an arrow directly in PowerPoint.

| Input figure | Reconstructed PowerPoint slide |
| :---: | :---: |
| ![Original diagram from Tagging before Alignment](docs/assets/021358-source.webp) | ![Rendered PowerPoint reconstruction of the same diagram](docs/assets/021358-render.webp) |

*P2PBench example 021358 from “Tagging before Alignment: Integrating Multi-Modal Tags for Video-Text Retrieval”. [Explore more examples](https://yinlikestudy.github.io/Pixel2Primitives-Release/benchmark.html).*

## Release roadmap

We will release the code and data in stages. The website currently includes 36 training examples, selected benchmark comparisons across three difficulty levels, and an interactive palette editor. Full downloads are coming soon.

| Component | Planned release | Status |
| --- | --- | --- |
| **100K dataset** | 98,861 scientific figures with element annotations and editable PowerPoint reconstructions, hosted on Hugging Face | [Preview](https://yinlikestudy.github.io/Pixel2Primitives-Release/dataset.html) |
| **P2PBench** | Our benchmark of 150 figures with expert-verified PowerPoint references, split evenly into Easy, Mid, and Hard, hosted separately on Hugging Face | [Preview](https://yinlikestudy.github.io/Pixel2Primitives-Release/benchmark.html) |
| **pdf2ppt** | The skill and scripts we use to turn vector PDF figures into editable slides for dataset construction | Planned |
| **png2ppt** | The reconstruction agent and inference instructions for converting raster figures into editable slides | Planned |
| **Evaluation** | P2PBench scoring scripts, metric definitions, and instructions for evaluating visual fidelity and element-level editability | Planned |

We’ll add links here as each component becomes available. For questions or special dataset requests, contact [2195160861@qq.com](mailto:2195160861@qq.com).

## Citation

```bibtex
@article{yin2026pixel2primitives,
  title = {{Pixel2Primitives}: Geometry-Aware Reconstruction of Editable Scientific Figures},
  author = {Yin, Jinhui and Dong, Daozhu and Kou, Yiqun and Hu, Kehan and Du, Baoxiang and He, Xu and Yang, Danni and Cui, Erfei and Chen, Guanzhou and Li, Yuanqi and Guo, Yanwen and Zhong, Zhihang and Yang, Lei and Zhang, Hongjie and Zhang, Qi},
  journal = {arXiv preprint arXiv:2612.05044},
  year = {2026},
  url = {https://arxiv.org/abs/2612.05044}
}
```
