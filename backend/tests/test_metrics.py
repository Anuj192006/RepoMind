"""Tests for the eval relevance rule and metric maths."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval"))

from metrics import (  # noqa: E402
    QueryOutcome,
    first_relevant_rank,
    is_relevant,
    markdown_table,
    percentile,
    summarize,
)

QUERY = {
    "id": "q1",
    "repo": "express",
    "query": "send a file",
    "files": ["lib/response.js"],
    "symbols": ["res.sendFile"],
    "confidence": "high",
}


def result(path, symbol):
    return {"path": path, "symbol_name": symbol}


class TestRelevance:
    def test_exact_file_and_symbol_match(self):
        assert is_relevant(result("lib/response.js", "res.sendFile"), QUERY)

    def test_right_file_wrong_symbol_is_not_relevant(self):
        assert not is_relevant(result("lib/response.js", "res.json"), QUERY)

    def test_right_symbol_wrong_file_is_not_relevant(self):
        assert not is_relevant(result("lib/request.js", "res.sendFile"), QUERY)

    def test_dotted_label_matches_bare_symbol(self):
        """A python method chunk is named `save_session`, the label may be dotted."""
        query = {"files": ["app.py"], "symbols": ["SessionInterface.save_session"]}
        assert is_relevant(result("app.py", "save_session"), query)

    def test_prototype_form_matches(self):
        query = {"files": ["lib/router/route.js"], "symbols": ["Route.prototype.dispatch"]}
        assert is_relevant(result("lib/router/route.js", "Route.prototype.dispatch"), query)
        assert is_relevant(result("lib/router/route.js", "dispatch"), query)

    def test_matching_is_case_insensitive(self):
        assert is_relevant(result("lib/response.js", "RES.SENDFILE"), QUERY)

    def test_no_symbols_labelled_means_file_match_suffices(self):
        query = {"files": ["lib/response.js"]}
        assert is_relevant(result("lib/response.js", "anything"), query)

    def test_path_separators_are_normalised(self):
        assert is_relevant(result("lib\\response.js", "res.sendFile"), QUERY)

    def test_missing_symbol_on_result_is_not_relevant(self):
        assert not is_relevant({"path": "lib/response.js", "symbol_name": None}, QUERY)


class TestFirstRelevantRank:
    def test_returns_one_indexed_rank(self):
        results = [
            result("lib/request.js", "req.is"),
            result("lib/response.js", "res.sendFile"),
        ]
        assert first_relevant_rank(results, QUERY) == 2

    def test_returns_none_when_absent(self):
        assert first_relevant_rank([result("a.js", "b")], QUERY) is None

    def test_empty_results(self):
        assert first_relevant_rank([], QUERY) is None


class TestPercentile:
    def test_p50_of_odd_sample(self):
        assert percentile([1, 2, 3, 4, 5], 0.50) == 3

    def test_p95_picks_the_top_of_a_small_sample(self):
        assert percentile([1, 2, 3, 4, 5], 0.95) == 5

    def test_single_value(self):
        assert percentile([42], 0.95) == 42

    def test_empty(self):
        assert percentile([], 0.5) == 0.0

    def test_is_order_independent(self):
        assert percentile([5, 1, 3, 2, 4], 0.50) == percentile([1, 2, 3, 4, 5], 0.50)


def outcome(rank, latency=10.0, repo="express", confidence="high"):
    return QueryOutcome(
        query_id="q",
        repo=repo,
        query="q",
        confidence=confidence,
        rank=rank,
        latency_ms=latency,
    )


class TestSummarize:
    def test_recall_at_k_counts_hits_within_cutoff(self):
        summary = summarize("c", [outcome(1), outcome(6), outcome(None)])
        assert summary.recall_at_5 == pytest.approx(1 / 3)
        assert summary.recall_at_10 == pytest.approx(2 / 3)

    def test_mrr_uses_reciprocal_of_first_hit(self):
        summary = summarize("c", [outcome(1), outcome(2), outcome(None)])
        assert summary.mrr == pytest.approx((1.0 + 0.5 + 0.0) / 3)

    def test_rank_beyond_cutoff_scores_zero_mrr(self):
        assert summarize("c", [outcome(11)]).mrr == 0.0

    def test_perfect_and_empty_cases(self):
        assert summarize("c", [outcome(1), outcome(1)]).recall_at_5 == 1.0
        assert summarize("c", []).queries == 0

    def test_latency_percentiles_are_reported(self):
        outcomes = [outcome(1, latency=float(value)) for value in range(1, 21)]
        summary = summarize("c", outcomes)
        assert summary.p50_latency_ms == pytest.approx(10.0, abs=1.0)
        assert summary.p95_latency_ms == pytest.approx(20.0, abs=1.0)

    def test_per_repo_breakdown(self):
        summary = summarize("c", [outcome(1, repo="flask"), outcome(None, repo="express")])
        assert summary.per_repo["flask"]["recall_at_5"] == 1.0
        assert summary.per_repo["express"]["recall_at_5"] == 0.0

    def test_as_dict_is_json_friendly(self):
        payload = summarize("c", [outcome(1)]).as_dict()
        assert payload["config"] == "c"
        assert isinstance(payload["recall_at_5"], float)


class TestMarkdown:
    def test_table_has_a_row_per_config(self):
        table = markdown_table([summarize("a", [outcome(1)]), summarize("b", [outcome(2)])])
        assert "`a`" in table and "`b`" in table
        assert table.count("\n") == 3  # header, separator, two rows
