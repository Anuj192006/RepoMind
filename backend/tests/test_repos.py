"""The memory budget: what a repository is charged, and who is unloaded for whom."""

from __future__ import annotations

import pytest

from conftest import SAMPLE_REPO
from demo_repo import load_demo_index
from documents import MAX_CHUNK_CHARS
from indexer import IndexTooLarge, chunk_file
from repos import TYPICAL_CHUNK_BYTES, ChunkMeter, Repo, RepoStore
from search_index import SearchIndex


def _repo(name: str, charge: int) -> Repo:
    return Repo(name=name, root=SAMPLE_REPO, index=SearchIndex(), charge=charge)


class TestChunkMeter:
    def test_ordinary_code_is_charged_per_chunk(self, tmp_path):
        flask = load_demo_index(tmp_path, chunker="ast").chunks
        assert ChunkMeter().add(flask) == len(flask) == 1624

    def test_a_large_file_is_charged_by_its_size(self):
        """One emoji makes Python store the whole text at four bytes per character."""
        plain, emoji = ChunkMeter(), ChunkMeter()
        text = "some words " * (MAX_CHUNK_CHARS // 11)
        plain.add(chunk_file("a.json", text))
        emoji.add(chunk_file("a.json", "\U0001f600" + text))
        assert plain.chunks == emoji.chunks == 1
        assert plain.charge == pytest.approx(MAX_CHUNK_CHARS / TYPICAL_CHUNK_BYTES, rel=0.2)
        assert emoji.charge == pytest.approx(4 * MAX_CHUNK_CHARS / TYPICAL_CHUNK_BYTES, rel=0.1)

    def test_chunks_full_of_unique_words_cost_more_than_one_each(self):
        body = ",".join(f"word{chr(97 + i % 26)}{chr(97 + i // 26)}x" for i in range(400))
        meter = ChunkMeter()
        meter.add(chunk_file("a.py", f"def f():\n    return [{body}]\n"))
        assert meter.charge > 5 * meter.chunks


class TestRepoStore:
    def test_unloads_least_recently_used_first_and_only_as_many_as_needed(self):
        store = RepoStore(budget=100, max_repos=10)
        a, b, c = (store.put(_repo(name, 30)) for name in "abc")
        store.get(a)
        assert store.make_room(10) == 0
        assert store.make_room(40) == 1
        assert store.get(b) is None
        assert store.get(a) and store.get(c)

    def test_the_repository_being_replaced_goes_first(self):
        store = RepoStore(budget=100, max_repos=10)
        a, b = store.put(_repo("a", 50)), store.put(_repo("b", 50))
        assert store.make_room(50, owner=b) == 1
        assert store.get(a) is not None and store.get(b) is None

    def test_more_than_the_whole_budget_is_refused_without_unloading_anyone(self):
        store = RepoStore(budget=100, max_repos=10)
        a = store.put(_repo("a", 90))
        with pytest.raises(IndexTooLarge, match="100"):
            store.make_room(101)
        assert store.get(a) is not None

    def test_number_of_repositories_is_capped_too(self):
        store = RepoStore(budget=100, max_repos=2)
        a, b, c = (store.put(_repo(name, 1)) for name in "abc")
        assert store.get(a) is None
        assert store.get(b) and store.get(c)
