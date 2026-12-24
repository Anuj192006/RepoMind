"""The fuzzy pass was ~95% of search time. It now runs only on chunks that could still
reach the results, and must return exactly what scoring every chunk returned."""

from __future__ import annotations

from pathlib import Path

import pytest

from indexer import build_index
from search_index import SearchIndex, build_query_terms, get_config

BACKEND_DIR = Path(__file__).resolve().parent.parent
QUERIES = [
    "retry a failed request with backoff",
    "where is the tokenizer",
    "split oversized spans",
    "auth",
    "zzqx unmatched gibberish",
    "",
]


@pytest.fixture(scope="module")
def index():
    return build_index(BACKEND_DIR)


def score_every_chunk(index: SearchIndex, query: str) -> dict[str, float]:
    """The scorer as it was before pruning: the reference for exactness."""
    terms = build_query_terms(query)
    raw = {term for term, _ in terms}
    scores = {}
    for chunk in index.chunks:
        score = (
            index.bm25_score(terms, chunk)
            + 0.45 * len(raw & chunk["symbol_terms"])
            + 0.22 * len(raw & chunk["path_terms"])
            + 0.75 * index.fuzzy_score(query, chunk)
        )
        if score > 0:
            scores[chunk["id"]] = score
    return scores


@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("limit", [1, 5, 25])
def test_top_results_match_scoring_every_chunk(index, query, limit):
    expected = sorted(score_every_chunk(index, query).items(), key=lambda item: (-item[1], item[0]))[:limit]
    got = index.retrieve(query, get_config("bm25_only"), limit=limit)
    if not expected:
        assert len(got) == limit  # falls back to the first chunks
        return
    assert [chunk["id"] for chunk in got] == [chunk_id for chunk_id, _ in expected]
    assert [chunk["local_score"] for chunk in got] == pytest.approx([score for _, score in expected])


def test_fuzzy_runs_on_a_small_fraction_of_chunks(index, monkeypatch):
    calls = []
    real = SearchIndex.fuzzy_score

    def counting(query, chunk):
        calls.append(chunk["id"])
        return real(query, chunk)

    monkeypatch.setattr(SearchIndex, "fuzzy_score", staticmethod(counting))
    index.retrieve("retry a failed request with backoff", get_config("bm25_only"), limit=25)
    assert 25 <= len(calls) < len(index) / 3
