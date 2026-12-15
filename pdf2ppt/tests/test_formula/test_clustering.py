from __future__ import annotations

from pdf2pptx_harness.formula import (
    FormulaCluster,
    cluster_formula_boxes,
    cluster_formula_records,
    pad_and_merge_clusters,
)


def test_groups_same_line_and_stacked_math() -> None:
    # Migrated from experiments/pdf_pipeline_all/test_pipeline.py.
    boxes = [
        [0, 0, 2, 5],
        [4, 0, 7, 5],
        [2, 6, 5, 7],
        [30, 20, 35, 25],
    ]
    assert cluster_formula_boxes(
        boxes,
        horizontal_gap_pt=5,
        vertical_gap_pt=2,
    ) == [[0.0, 0.0, 7.0, 7.0], [30.0, 20.0, 35.0, 25.0]]


def test_spatial_index_does_not_scan_all_pairs() -> None:
    boxes = [[index * 20.0, 0.0, index * 20.0 + 1.0, 1.0] for index in range(500)]
    clusters, audit = cluster_formula_records(
        boxes,
        horizontal_gap_pt=1.0,
        vertical_gap_pt=1.0,
    )
    assert len(clusters) == 500
    assert audit["algorithm"] == "uniform_grid_union_find"
    assert audit["candidate_pair_count"] < audit["all_pair_count"] // 100


def test_same_line_and_stacked_rules_do_not_join_diagonal_noise() -> None:
    boxes = [[0, 0, 2, 2], [8, 4, 10, 6], [4, 0, 6, 2]]
    clusters, _ = cluster_formula_records(
        boxes,
        horizontal_gap_pt=2,
        vertical_gap_pt=2,
    )
    assert [cluster.source_indices for cluster in clusters] == [(0, 2), (1,)]


def test_padding_intersection_merges_transitively_without_duplicate_sources() -> None:
    clusters = [
        FormulaCluster((1.0, 1.0, 2.0, 2.0), (0,)),
        FormulaCluster((4.0, 1.0, 5.0, 2.0), (1,)),
        FormulaCluster((7.0, 1.0, 8.0, 2.0), (2,)),
    ]
    merged, audit = pad_and_merge_clusters(
        clusters,
        page_bbox=[0, 0, 10, 10],
        padding_pt=1.5,
    )
    assert len(merged) == 1
    assert merged[0].source_indices == (0, 1, 2)
    assert len(set(merged[0].source_indices)) == 3
    assert audit["union_count"] == 2


def test_padding_is_clipped_to_page() -> None:
    merged, _ = pad_and_merge_clusters(
        [FormulaCluster((0.1, 0.2, 3.0, 4.0), (0,))],
        page_bbox=[0, 0, 20, 10],
        padding_pt=1.0,
    )
    assert merged[0].bbox == (0.0, 0.0, 4.0, 5.0)
