from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf2pptx_harness.extraction import case_data as data
from pdf2pptx_harness.extraction import pdf_core as core
from pdf2pptx_harness.orchestration.runs import adopt_case, load_manifest
from pdf2pptx_harness.utils import read_json, sha256_file, write_json
from pdf2pptx_harness.validation.preflight import preflight_case


def _raw_nested_q_pdf(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=100, height=80)
    xref = document.get_new_xref()
    document.update_object(xref, "<<>>")
    document.update_stream(
        xref,
        (
            b"q\n"
            b"5 5 m 25 5 l 25 25 l 5 25 l h\nq\n1 0 0 rg f\nQ\n"
            b"40 40 m 60 40 l 60 60 l 40 60 l h\nq\n0 0 0 rg f\nQ\n"
            b"Q\n"
        ),
    )
    page.set_contents(xref)
    document.save(path)
    document.close()


def _completed_case(root: Path) -> Path:
    source = root / "source.pdf"
    case = root / "case"
    _raw_nested_q_pdf(source)
    data.initialize_case(source, case)
    elements = [
        item
        for item in data.elements_index(case).values()
        if item["target"]
    ]
    elements.sort(key=lambda item: item["path_id"])
    assert len(elements) == 2
    state = data.read_json(case / "selection_state.json")
    state.update(
        {
            "shape_ids": [elements[0]["element_id"]],
            "formula_confirmed_ids": [elements[1]["element_id"]],
            "unreviewed_ids": [],
            "unresolved": [],
            "clean_review_streak": 2,
            "status": "complete",
        }
    )
    data.write_json(case / "selection_state.json", state)
    validation = data.validate_case(case)
    assert validation["valid"], validation
    return case


def _damage_derived_q(case: Path, filename: str = "formula_only.pdf") -> None:
    path = case / filename
    temporary = case / f".{filename}.damaged"
    document = fitz.open(path)
    try:
        xref = document[0].get_contents()[0]
        stream = bytearray(document.xref_stream(xref))
        token = next(
            token
            for token in core.iter_tokens(bytes(stream))
            if token.kind == "word" and token.value == b"q"
        )
        stream[token.start : token.end] = b" "
        document.update_stream(xref, bytes(stream), compress=True)
        document.save(temporary, garbage=4, deflate=True)
    finally:
        document.close()
    temporary.replace(path)
    build = read_json(case / "build_manifest.json")
    key = "shape_only" if filename == "shape_only.pdf" else "formula_only"
    build["outputs"][key]["sha256"] = sha256_file(path)
    write_json(case / "build_manifest.json", build)


def test_preflight_names_unbalanced_derived_graphics_state(tmp_path: Path) -> None:
    case = _completed_case(tmp_path)
    _damage_derived_q(case)
    audit = preflight_case(case)
    assert not audit["ok"]
    assert {item["code"] for item in audit["errors"]} == {
        "derived_graphics_state_unbalanced"
    }
    issue = audit["errors"][0]
    assert issue["filename"] == "formula_only.pdf"
    assert issue["audit"]["invalid_streams"]


def test_adopt_ignores_legacy_partition_and_builds_all_vector_case(tmp_path: Path) -> None:
    case = _completed_case(tmp_path)
    _damage_derived_q(case)
    source_hashes = {
        name: sha256_file(case / name)
        for name in (
            "input.pdf",
            "shape_only.pdf",
            "formula_only.pdf",
            "build_manifest.json",
            "validation.json",
        )
    }
    run = tmp_path / "run"
    manifest = adopt_case(case, run)

    assert manifest["status"] == "ready_for_reconstruction"
    assert manifest["stages"]["preparation"]["formula_partition"] == "disabled"
    assert preflight_case(run / "extraction")["ok"]
    report = read_json(run / "reports" / "input_preflight.json")
    assert report["mode"] == "all_vector_rule_reconstruction"
    state = read_json(run / "extraction" / "selection_state.json")
    assert not state["formula_confirmed_ids"]
    assert len(state["shape_ids"]) == report["facts"]["target_element_count"]
    assert not (run / "extraction" / "formula_only.pdf").exists()
    assert load_manifest(run)["status"] == "ready_for_reconstruction"
    assert {
        name: sha256_file(case / name)
        for name in source_hashes
    } == source_hashes


def test_adopt_uses_only_legacy_input_pdf(tmp_path: Path) -> None:
    case = _completed_case(tmp_path)
    _damage_derived_q(case)
    state = read_json(case / "selection_state.json")
    state["status"] = "active"
    write_json(case / "selection_state.json", state)
    run = tmp_path / "run"
    manifest = adopt_case(case, run)
    assert manifest["status"] == "ready_for_reconstruction"
    assert preflight_case(run / "extraction")["ok"]
