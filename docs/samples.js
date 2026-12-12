const samples = [
  {
    "id": "001124",
    "title": "SHaRPose: Sparse High-Resolution Representation for Human Pose Estimation",
    "venue": "AAAI",
    "year": 2024,
    "url": "https://ojs.aaai.org/index.php/AAAI/article/view/27826",
    "counts": {
      "line": 34,
      "shape": 36,
      "image": 3,
      "text": 23
    }
  },
  {
    "id": "002235",
    "title": "Non-Autoregressive Neural Machine Translation",
    "venue": "ICLR",
    "year": 2018,
    "url": "https://openreview.net/forum?id=B1l8BtlCb",
    "counts": {
      "line": 64,
      "shape": 44,
      "text": 63
    }
  },
  {
    "id": "003324",
    "title": "Self-Attention Based Text Knowledge Mining for Text Detection",
    "venue": "CVPR",
    "year": 2021,
    "url": "https://openaccess.thecvf.com/content/CVPR2021/html/Wan_Self-Attention_Based_Text_Knowledge_Mining_for_Text_Detection_CVPR_2021_paper.html",
    "counts": {
      "line": 22,
      "shape": 68,
      "image": 3,
      "text": 34
    }
  },
  {
    "id": "004865",
    "title": "Iterative Denoiser and Noise Estimator for Self-Supervised Image Denoising",
    "venue": "ICCV",
    "year": 2023,
    "url": "https://openaccess.thecvf.com/content/ICCV2023/html/Zou_Iterative_Denoiser_and_Noise_Estimator_for_Self-Supervised_Image_Denoising_ICCV_2023_paper.html",
    "counts": {
      "image": 7,
      "shape": 10,
      "line": 14,
      "text": 28
    }
  },
  {
    "id": "004188",
    "title": "LLMEmbed: Rethinking Lightweight LLM\u2019s Genuine Function in Text Classification",
    "venue": "ACL",
    "year": 2024,
    "url": "https://aclanthology.org/2024.acl-long.433/",
    "counts": {
      "shape": 81,
      "image": 4,
      "line": 7,
      "text": 126
    }
  },
  {
    "id": "003112",
    "title": "Adaptive Localization of Knowledge Negation for Continual LLM Unlearning",
    "venue": "ICML",
    "year": 2025,
    "url": "https://openreview.net/forum?id=tcK4PV3VN4",
    "counts": {
      "line": 15,
      "shape": 27,
      "text": 52
    }
  },
  {
    "id": "000333",
    "title": "Visual Question Answering With Memory-Augmented Networks",
    "venue": "CVPR",
    "year": 2018,
    "url": "https://openaccess.thecvf.com/content_cvpr_2018/html/Ma_Visual_Question_Answering_CVPR_2018_paper.html",
    "counts": {
      "shape": 28,
      "line": 10,
      "text": 21
    }
  },
  {
    "id": "000042",
    "title": "MonoIndoor: Towards Good Practice of Self-Supervised Monocular Depth Estimation for Indoor Environments",
    "venue": "ICCV",
    "year": 2021,
    "url": "https://openaccess.thecvf.com/content/ICCV2021/html/Ji_MonoIndoor_Towards_Good_Practice_of_Self-Supervised_Monocular_Depth_Estimation_for_ICCV_2021_paper.html",
    "counts": {
      "line": 35,
      "shape": 33,
      "image": 7,
      "text": 42
    }
  },
  {
    "id": "005560",
    "title": "Evaluation and Improvement of Interpretability for Self-Explainable Part-Prototype Networks",
    "venue": "ICCV",
    "year": 2023,
    "url": "https://openaccess.thecvf.com/content/ICCV2023/html/Huang_Evaluation_and_Improvement_of_Interpretability_for_Self-Explainable_Part-Prototype_Networks_ICCV_2023_paper.html",
    "counts": {
      "shape": 35,
      "line": 32,
      "text": 68,
      "image": 15
    }
  },
  {
    "id": "001490",
    "title": "Multimodal Industrial Anomaly Detection via Hybrid Fusion",
    "venue": "CVPR",
    "year": 2023,
    "url": "https://cvpr.thecvf.com/virtual/2023/poster/22140",
    "counts": {
      "line": 8,
      "shape": 50,
      "image": 26,
      "text": 20
    }
  },
  {
    "id": "001066",
    "title": "Improving robustness to corruptions with multiplicative weight perturbations",
    "venue": "NeurIPS",
    "year": 2024,
    "url": "https://openreview.net/forum?id=M8dy0ZuSb1",
    "counts": {
      "line": 15,
      "shape": 22,
      "text": 105,
      "image": 3
    }
  },
  {
    "id": "003633",
    "title": "Co-Separating Sounds of Visual Objects",
    "venue": "ICCV",
    "year": 2019,
    "url": "https://openaccess.thecvf.com/content_ICCV_2019/html/Gao_Co-Separating_Sounds_of_Visual_Objects_ICCV_2019_paper.html",
    "counts": {
      "line": 28,
      "image": 8,
      "text": 20,
      "shape": 27
    }
  },
  {
    "id": "000900",
    "title": "Adapt or Perish: Adaptive Sparse Transformer with Attentive Feature Refinement for Image Restoration",
    "venue": "CVPR",
    "year": 2024,
    "url": "https://openreview.net/login?redirect=/forum?id%3DjBOumQLvT4",
    "counts": {
      "line": 66,
      "shape": 53,
      "image": 2,
      "text": 108
    }
  },
  {
    "id": "004232",
    "title": "Next POI Recommendation with Dynamic Graph and Explicit Dependency",
    "venue": "AAAI",
    "year": 2023,
    "url": "https://ojs.aaai.org/index.php/AAAI/article/view/25608",
    "counts": {
      "line": 12,
      "shape": 28,
      "image": 5,
      "text": 25
    }
  },
  {
    "id": "000637",
    "title": "FlexAttention for Efficient High-Resolution Vision-Language Models",
    "venue": "ECCV",
    "year": 2024,
    "url": "https://eccv2024.ecva.net//virtual/2024/poster/371",
    "counts": {
      "line": 4,
      "shape": 44,
      "text": 19
    }
  },
  {
    "id": "001769",
    "title": "Panoptic-PHNet: Towards Real-Time and High-Precision LiDAR Panoptic Segmentation via Clustering Pseudo Heatmap",
    "venue": "CVPR",
    "year": 2022,
    "url": "https://openaccess.thecvf.com/content/CVPR2022/html/Li_Panoptic-PHNet_Towards_Real-Time_and_High-Precision_LiDAR_Panoptic_Segmentation_via_Clustering_CVPR_2022_paper.html",
    "counts": {
      "line": 11,
      "shape": 15,
      "text": 21
    }
  },
  {
    "id": "003513",
    "title": "DR-KFS: A Differentiable Visual Similarity Metric for 3D Shape Reconstruction",
    "venue": "ECCV",
    "year": 2020,
    "url": "https://www.ecva.net/papers/eccv_2020/papers_ECCV/html/3719_ECCV_2020_paper.php",
    "counts": {
      "line": 53,
      "shape": 26,
      "image": 7,
      "text": 50
    }
  },
  {
    "id": "000180",
    "title": "PreDet: Large-Scale Weakly Supervised Pre-Training for Detection",
    "venue": "ICCV",
    "year": 2021,
    "url": "https://openaccess.thecvf.com/content/ICCV2021/html/Ramanathan_PreDet_Large-Scale_Weakly_Supervised_Pre-Training_for_Detection_ICCV_2021_paper.html",
    "counts": {
      "line": 22,
      "shape": 22,
      "image": 3,
      "text": 54
    }
  },
  {
    "id": "001453",
    "title": "Open-vocabulary Object Segmentation with Diffusion Models",
    "venue": "ICCV",
    "year": 2023,
    "url": "https://openaccess.thecvf.com/content/ICCV2023/html/Li_Open-vocabulary_Object_Segmentation_with_Diffusion_Models_ICCV_2023_paper.html",
    "counts": {
      "shape": 19,
      "line": 19,
      "text": 42
    }
  },
  {
    "id": "000205",
    "title": "Temporal Residual Guided Diffusion Framework for Event-Driven Video Reconstruction",
    "venue": "ECCV",
    "year": 2024,
    "url": "https://eccv2024.ecva.net//virtual/2024/poster/1241",
    "counts": {
      "line": 54,
      "shape": 28,
      "image": 26,
      "text": 23
    }
  },
  {
    "id": "000269",
    "title": "Lipschitz Continuity Retained Binary Neural Network",
    "venue": "ECCV",
    "year": 2022,
    "url": "https://www.ecva.net/papers/eccv_2022/papers_ECCV/html/6210_ECCV_2022_paper.php",
    "counts": {
      "line": 31,
      "shape": 23,
      "text": 49
    }
  },
  {
    "id": "000525",
    "title": "Fine-Grained Visual Classification via Progressive Multi-Granularity Training of Jigsaw Patches",
    "venue": "ECCV",
    "year": 2020,
    "url": "https://www.ecva.net/papers/eccv_2020/papers_ECCV/html/3399_ECCV_2020_paper.php",
    "counts": {
      "line": 49,
      "shape": 48,
      "image": 24,
      "text": 69
    }
  },
  {
    "id": "000030",
    "title": "Point Cloud Part Editing: Segmentation, Generation, Assembly, and Selection",
    "venue": "AAAI",
    "year": 2024,
    "url": "https://ojs.aaai.org/index.php/AAAI/article/view/28547",
    "counts": {
      "line": 39,
      "image": 12,
      "shape": 36,
      "text": 31
    }
  },
  {
    "id": "001090",
    "title": "Text-Guided Fine-grained Counterfactual Inference for Short Video Fake News Detection",
    "venue": "AAAI",
    "year": 2025,
    "url": "https://ojs.aaai.org/index.php/AAAI/article/view/32112",
    "counts": {
      "shape": 56,
      "line": 25,
      "text": 46
    }
  },
  {
    "id": "002858",
    "title": "Delving into Deep Imbalanced Regression",
    "venue": "ICML",
    "year": 2021,
    "url": "https://icml.cc/virtual/2021/poster/9493",
    "counts": {
      "image": 1,
      "line": 22,
      "shape": 52,
      "text": 86
    }
  },
  {
    "id": "003311",
    "title": "Cross-Modal Deep Variational Hand Pose Estimation",
    "venue": "CVPR",
    "year": 2018,
    "url": "https://openaccess.thecvf.com/content_cvpr_2018/html/Spurr_Cross-Modal_Deep_Variational_CVPR_2018_paper.html",
    "counts": {
      "line": 13,
      "shape": 49,
      "image": 5,
      "text": 8
    }
  },
  {
    "id": "002985",
    "title": "Graph Stacked Hourglass Networks for 3D Human Pose Estimation",
    "venue": "CVPR",
    "year": 2021,
    "url": "https://openaccess.thecvf.com/content/CVPR2021/html/Xu_Graph_Stacked_Hourglass_Networks_for_3D_Human_Pose_Estimation_CVPR_2021_paper.html",
    "counts": {
      "line": 35,
      "shape": 29,
      "text": 2
    }
  },
  {
    "id": "004176",
    "title": "Anytime Dense Prediction with Confidence Adaptivity",
    "venue": "ICLR",
    "year": 2022,
    "url": "https://openreview.net/forum?id=kNKFOXleuC",
    "counts": {
      "line": 12,
      "shape": 53,
      "image": 4,
      "text": 19
    }
  },
  {
    "id": "003887",
    "title": "Image as a Foreign Language: BEiT Pretraining for Vision and Vision-Language Tasks",
    "venue": "CVPR",
    "year": 2023,
    "url": "https://cvpr.thecvf.com/virtual/2023/poster/21115",
    "counts": {
      "line": 39,
      "shape": 45,
      "image": 4,
      "text": 89
    }
  },
  {
    "id": "002375",
    "title": "GCE-Pose: Global Context Enhancement for Category-level Object Pose Estimation",
    "venue": "CVPR",
    "year": 2025,
    "url": "https://cvpr.thecvf.com/virtual/2025/poster/35180",
    "counts": {
      "text": 108,
      "shape": 27,
      "line": 24,
      "image": 21
    }
  },
  {
    "id": "002725",
    "title": "Grounding Counterfactual Explanation of Image Classifiers to Textual Concept Space",
    "venue": "CVPR",
    "year": 2023,
    "url": "https://cvpr.thecvf.com/virtual/2023/poster/21868",
    "counts": {
      "line": 12,
      "shape": 24,
      "text": 19,
      "image": 1
    }
  },
  {
    "id": "001229",
    "title": "VISAGE: Video Instance Segmentation with Appearance-Guided Enhancement",
    "venue": "ECCV",
    "year": 2024,
    "url": "https://eccv2024.ecva.net//virtual/2024/poster/1826",
    "counts": {
      "line": 28,
      "shape": 82,
      "image": 34,
      "text": 35
    }
  },
  {
    "id": "004889",
    "title": "Deep Transfer Learning for Multiple Class Novelty Detection",
    "venue": "CVPR",
    "year": 2019,
    "url": "https://openaccess.thecvf.com/content_CVPR_2019/html/Perera_Deep_Transfer_Learning_for_Multiple_Class_Novelty_Detection_CVPR_2019_paper.html",
    "counts": {
      "shape": 22,
      "line": 13,
      "text": 23
    }
  },
  {
    "id": "005346",
    "title": "Regularized Conditional Diffusion Model for Multi-Task Preference Alignment",
    "venue": "NeurIPS",
    "year": 2024,
    "url": "https://openreview.net/forum?id=YCS0xGFrb4",
    "counts": {
      "line": 19,
      "image": 45,
      "shape": 44,
      "text": 60
    }
  },
  {
    "id": "005403",
    "title": "PlayVirtual: Augmenting Cycle-Consistent Virtual Trajectories for Reinforcement Learning",
    "venue": "NeurIPS",
    "year": 2021,
    "url": "https://openreview.net/forum?id=GSHFVNejxs7",
    "counts": {
      "shape": 50,
      "line": 39,
      "image": 4,
      "text": 71
    }
  },
  {
    "id": "005426",
    "title": "Fast Video Object Segmentation by Reference-Guided Mask Propagation",
    "venue": "CVPR",
    "year": 2018,
    "url": "https://openaccess.thecvf.com/content_cvpr_2018/html/Oh_Fast_Video_Object_CVPR_2018_paper.html",
    "counts": {
      "line": 29,
      "shape": 36,
      "image": 5,
      "text": 87
    }
  }
];
