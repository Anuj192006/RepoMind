"""Tests for git-diff driven incremental re-indexing.

The properties that matter: applying an update twice must not corrupt or duplicate the
index, and unchanged code must not be re-embedded.
"""

from __future__ import annotations

import pytest

from git_index import (
    ChangeSet,
    IncrementalIndexer,
    diff_changeset,
    full_index,
    is_git_repo,
    resolve_sha,
)
from indexer import build_index
from search_index import SearchIndex, get_config

MODULE_A = '''\
def alpha(value):
    """First function."""
    return value + 1


def beta(value):
    """Second function."""
    return value + 2
'''

MODULE_A_EDITED = '''\
def alpha(value):
    """First function."""
    return value + 1


def beta(value):
    """Second function, now different."""
    return value * 99


def gamma(value):
    """Brand new function."""
    return value - 1
'''

MODULE_B = '''\
def untouched(value):
    """Lives in a file the commit never touches."""
    return value
'''


@pytest.fixture
def seeded_repo(git_repo):
    git_repo.write("src/module_a.py", MODULE_A)
    git_repo.write("src/module_b.py", MODULE_B)
    git_repo.write("README.md", "# demo\n")
    base = git_repo.commit("base")
    return git_repo, base


def build(repo_path, embedder) -> SearchIndex:
    index = SearchIndex()
    index.set_embedder(embedder)
    build_index(repo_path, chunker="ast", index=index, commit_sha=resolve_sha(repo_path))
    index.ensure_vectors()
    return index


class TestChangeSetParsing:
    def test_detects_modified_file(self, seeded_repo):
        repo, base = seeded_repo
        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")

        changes = diff_changeset(repo.path, base, head)
        assert changes.modified == ["src/module_a.py"]
        assert changes.added == []
        assert changes.deleted == []

    def test_detects_added_and_deleted(self, seeded_repo):
        repo, base = seeded_repo
        repo.write("src/module_c.py", "def added(): return 1\n")
        repo.remove("src/module_b.py")
        head = repo.commit("add c, drop b")

        changes = diff_changeset(repo.path, base, head)
        assert "src/module_c.py" in changes.added
        assert "src/module_b.py" in changes.deleted

    def test_detects_rename(self, seeded_repo):
        repo, base = seeded_repo
        repo.move("src/module_b.py", "src/renamed_b.py")
        head = repo.commit("rename b")

        changes = diff_changeset(repo.path, base, head)
        assert changes.renamed == [("src/module_b.py", "src/renamed_b.py")]
        assert changes.paths_to_chunk == ["src/renamed_b.py"]
        assert "src/module_b.py" in changes.paths_to_drop

    def test_skips_binary_and_generated_paths(self, seeded_repo):
        repo, base = seeded_repo
        (repo.path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n fake")
        repo.write("dist/app.min.js", "var a=1;\n")
        head = repo.commit("add binary and generated")

        changes = diff_changeset(repo.path, base, head)
        assert changes.added == []
        assert len(changes.skipped) == 2

    def test_empty_diff(self, seeded_repo):
        repo, base = seeded_repo
        changes = diff_changeset(repo.path, base, base)
        assert changes.is_empty


class TestIncrementalApply:
    def test_only_changed_chunks_are_embedded(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)
        chunks_before = len(index)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")

        changes = diff_changeset(repo.path, base, head)
        stats = IncrementalIndexer(index, chunker="ast").apply(repo.path, changes)

        # `alpha` is byte-identical, so its chunk must be reused, not re-embedded.
        assert stats["chunks_content_unchanged"] >= 1
        # `beta` changed and `gamma` is new.
        assert stats["chunks_embedded"] >= 2
        # Far more vectors were carried over than recomputed.
        assert stats["chunks_vector_reused"] > stats["chunks_embedded"]
        assert len(index) > chunks_before

    def test_untouched_file_keeps_its_exact_chunk_ids(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)
        before = {c["id"]: c["content_hash"] for c in index.chunks if c["path"] == "src/module_b.py"}

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")
        IncrementalIndexer(index, chunker="ast").apply(repo.path, diff_changeset(repo.path, base, head))

        after = {c["id"]: c["content_hash"] for c in index.chunks if c["path"] == "src/module_b.py"}
        assert before == after

    def test_new_symbol_is_searchable_after_update(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")
        IncrementalIndexer(index, chunker="ast").apply(repo.path, diff_changeset(repo.path, base, head))

        results = index.retrieve("gamma brand new function", get_config("bm25_only"), limit=5)
        assert any(result["symbol_name"] == "gamma" for result in results)

    def test_deleted_file_chunks_are_removed(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)
        assert any(chunk["path"] == "src/module_b.py" for chunk in index.chunks)

        repo.remove("src/module_b.py")
        head = repo.commit("drop b")

        changes = diff_changeset(repo.path, base, head)
        indexer = IncrementalIndexer(index, chunker="ast")
        removed_ids = indexer.chunk_ids_for_paths(changes.paths_to_drop)
        index.apply_delta(removed_ids=removed_ids, commit_sha=head)

        assert not any(chunk["path"] == "src/module_b.py" for chunk in index.chunks)

    def test_commit_sha_is_recorded(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)
        assert index.commit_sha == base

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit")
        IncrementalIndexer(index, chunker="ast").apply(repo.path, diff_changeset(repo.path, base, head))
        assert index.commit_sha == head


class TestIdempotency:
    """Applying the same update twice must change nothing the second time."""

    def test_reapplying_a_changeset_does_not_duplicate_chunks(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")
        changes = diff_changeset(repo.path, base, head)
        indexer = IncrementalIndexer(index, chunker="ast")

        indexer.apply(repo.path, changes)
        first_ids = sorted(chunk["id"] for chunk in index.chunks)
        first_hashes = sorted(chunk["content_hash"] for chunk in index.chunks)

        second = indexer.apply(repo.path, changes)
        second_ids = sorted(chunk["id"] for chunk in index.chunks)

        assert second_ids == first_ids
        assert sorted(chunk["content_hash"] for chunk in index.chunks) == first_hashes
        assert len(second_ids) == len(set(second_ids)), "duplicate chunk ids after re-apply"
        # Nothing new to embed the second time around.
        assert second["chunks_embedded"] == 0

    def test_applying_three_times_is_stable(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit module_a")
        changes = diff_changeset(repo.path, base, head)
        indexer = IncrementalIndexer(index, chunker="ast")

        snapshots = []
        for _ in range(3):
            indexer.apply(repo.path, changes)
            snapshots.append(sorted(chunk["id"] for chunk in index.chunks))

        assert snapshots[0] == snapshots[1] == snapshots[2]

    def test_incremental_result_matches_a_cold_index(self, seeded_repo, hashing_embedder):
        """The strongest check: incremental must converge on what a full rebuild gives."""
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        repo.write("src/module_c.py", "def fresh(): return 3\n")
        repo.remove("src/module_b.py")
        head = repo.commit("mixed change")

        changes = diff_changeset(repo.path, base, head)
        indexer = IncrementalIndexer(index, chunker="ast")
        # Deletions are applied by the job runner; do the same here.
        dropped = [p for p in changes.paths_to_drop if p not in set(changes.paths_to_chunk)]
        index.apply_delta(removed_ids=indexer.chunk_ids_for_paths(dropped), commit_sha=head)
        indexer.apply(repo.path, changes)

        cold = SearchIndex()
        cold.set_embedder(hashing_embedder)
        build_index(repo.path, chunker="ast", index=cold, commit_sha=head)

        assert sorted(c["id"] for c in index.chunks) == sorted(c["id"] for c in cold.chunks)
        assert sorted(c["content_hash"] for c in index.chunks) == sorted(
            c["content_hash"] for c in cold.chunks
        )

    def test_edit_in_place_gets_a_fresh_vector(self, seeded_repo, hashing_embedder):
        """Regression: a body edited without moving keeps its chunk id.

        Reusing vectors keyed by chunk id handed such a chunk its stale embedding.
        Reuse is keyed by content hash instead.
        """
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        target = next(c for c in index.chunks if c["symbol_name"] == "beta")
        old_id, old_vector = target["id"], index.vector_for(target["id"]).copy()

        # Same line range, different body.
        edited = MODULE_A.replace("return value + 2", "return value * 99")
        repo.write("src/module_a.py", edited)
        head = repo.commit("edit beta in place")
        IncrementalIndexer(index, chunker="ast").apply(repo.path, diff_changeset(repo.path, base, head))

        updated = next(c for c in index.chunks if c["symbol_name"] == "beta")
        assert updated["id"] == old_id, "precondition: the chunk id did not change"
        assert updated["content_hash"] != target["content_hash"]
        assert not (index.vector_for(old_id) == old_vector).all(), "stale vector was reused"

    def test_vectors_stay_aligned_with_chunks(self, seeded_repo, hashing_embedder):
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        head = repo.commit("edit")
        IncrementalIndexer(index, chunker="ast").apply(repo.path, diff_changeset(repo.path, base, head))

        assert index.vectors_ready
        results = index.retrieve("alpha first function", get_config("hybrid"), limit=3)
        assert results


class TestPartialResume:
    def test_paths_override_processes_only_the_given_paths(self, seeded_repo, hashing_embedder):
        """What a resumed job relies on: apply a subset of the changeset."""
        repo, base = seeded_repo
        index = build(repo.path, hashing_embedder)

        repo.write("src/module_a.py", MODULE_A_EDITED)
        repo.write("src/module_c.py", "def fresh(): return 3\n")
        head = repo.commit("two files")

        changes = diff_changeset(repo.path, base, head)
        indexer = IncrementalIndexer(index, chunker="ast")

        indexer.apply(repo.path, changes, paths_override=["src/module_c.py"])
        assert any(chunk["symbol_name"] == "fresh" for chunk in index.chunks)
        assert not any(chunk["symbol_name"] == "gamma" for chunk in index.chunks)

        indexer.apply(repo.path, changes, paths_override=["src/module_a.py"])
        assert any(chunk["symbol_name"] == "gamma" for chunk in index.chunks)

        cold = SearchIndex()
        cold.set_embedder(hashing_embedder)
        build_index(repo.path, chunker="ast", index=cold, commit_sha=head)
        assert sorted(c["id"] for c in index.chunks) == sorted(c["id"] for c in cold.chunks)


class TestFullIndex:
    def test_records_sha_for_a_git_repo(self, seeded_repo):
        repo, base = seeded_repo
        assert is_git_repo(repo.path)
        index, stats = full_index(repo.path, chunker="ast", embed=False)
        assert stats["commit_sha"] == base
        assert index.commit_sha == base

    def test_non_git_directory_has_no_sha(self, tmp_path):
        (tmp_path / "a.py").write_text("def f(): return 1\n", encoding="utf-8")
        _index, stats = full_index(tmp_path, chunker="ast", embed=False)
        assert stats["commit_sha"] is None
