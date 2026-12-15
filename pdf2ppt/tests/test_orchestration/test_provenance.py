from __future__ import annotations

from pdf2pptx_harness.provenance import (
    repository_provenance,
    repository_root,
    tracked_worktree_fingerprint,
)


def test_repository_provenance_is_stable_and_uses_full_digests() -> None:
    first = repository_provenance()
    second = repository_provenance()

    assert first["format"] == "pdf2pptx-source-provenance-v2"
    assert first["mode"] in {"git", "standalone"}
    assert len(first["tracked_worktree_sha256"]) == 64
    assert first["tracked_worktree_sha256"] == second["tracked_worktree_sha256"]
    assert first["tracked_worktree_sha256"] == tracked_worktree_fingerprint()
    assert (repository_root() / "pyproject.toml").is_file()
