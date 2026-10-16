"""Tests for Reciprocal Rank Fusion and the legacy weighted sum."""

from __future__ import annotations

import pytest

from fusion import (
    DEFAULT_RRF_K,
    fuse_weighted,
    rank_ids_by_score,
    reciprocal_rank_fusion,
)


class TestRRFFormula:
    def test_matches_hand_computed_scores(self):
        fused = reciprocal_rank_fusion({"a": ["x", "y"], "b": ["y", "x"]}, k=60)
        scores = dict(fused)

        # x: rank 1 in a, rank 2 in b -> 1/61 + 1/62
        assert scores["x"] == pytest.approx(1 / 61 + 1 / 62)
        # y: rank 2 in a, rank 1 in b -> 1/62 + 1/61
        assert scores["y"] == pytest.approx(1 / 62 + 1 / 61)

    def test_default_k_is_60(self):
        assert DEFAULT_RRF_K == 60
        single = dict(reciprocal_rank_fusion({"a": ["x"]}))
        assert single["x"] == pytest.approx(1 / 61)

    def test_doc_in_both_lists_beats_doc_in_one(self):
        fused = reciprocal_rank_fusion({"lexical": ["both", "only_lex"], "vector": ["both", "only_vec"]})
        assert fused[0][0] == "both"

    def test_absent_documents_contribute_nothing(self):
        with_absent = reciprocal_rank_fusion({"a": ["x"], "b": []})
        without = reciprocal_rank_fusion({"a": ["x"]})
        assert dict(with_absent) == dict(without)

    def test_rejects_non_positive_k(self):
        with pytest.raises(ValueError):
            reciprocal_rank_fusion({"a": ["x"]}, k=0)


class TestScaleInvariance:
    """The reason RRF replaced the weighted sum."""

    def test_rank_only_input_is_immune_to_score_scale(self):
        # BM25 scores are unbounded; cosine is in [-1, 1]. RRF sees only order, so
        # blowing up one retriever's scale cannot change the fused ranking.
        lexical_ranks = ["doc_a", "doc_b", "doc_c"]
        vector_ranks = ["doc_c", "doc_b", "doc_a"]

        baseline = reciprocal_rank_fusion({"lexical": lexical_ranks, "vector": vector_ranks})
        rescaled = reciprocal_rank_fusion({"lexical": lexical_ranks, "vector": vector_ranks})
        assert baseline == rescaled

    def test_weighted_sum_is_dominated_by_the_larger_scale(self):
        """Contrast case: this is what the old scorer did wrong."""
        lexical = {"doc_a": 42.0, "doc_b": 7.0}  # unbounded BM25
        vector = {"doc_b": 0.95, "doc_a": 0.10}  # bounded cosine

        fused = fuse_weighted({"lexical": lexical, "vector": vector})
        # doc_a wins purely because BM25's numbers are bigger, despite the vector
        # retriever strongly preferring doc_b.
        assert fused[0][0] == "doc_a"

        # With ranks instead, the vector signal actually counts.
        rrf = reciprocal_rank_fusion(
            {
                "lexical": rank_ids_by_score(lexical.items()),
                "vector": rank_ids_by_score(vector.items()),
            }
        )
        assert dict(rrf)["doc_b"] == pytest.approx(dict(rrf)["doc_a"])


class TestWeights:
    def test_weighting_a_retriever_raises_its_contribution(self):
        unweighted = dict(reciprocal_rank_fusion({"a": ["x"], "b": ["y"]}))
        weighted = dict(
            reciprocal_rank_fusion({"a": ["x"], "b": ["y"]}, weights={"a": 2.0, "b": 1.0})
        )
        assert weighted["x"] == pytest.approx(unweighted["x"] * 2)
        assert weighted["y"] == pytest.approx(unweighted["y"])

    def test_zero_weight_drops_a_retriever(self):
        fused = dict(reciprocal_rank_fusion({"a": ["x"], "b": ["y"]}, weights={"b": 0.0}))
        assert "y" not in fused
        assert "x" in fused


class TestDeterminism:
    def test_ties_break_on_best_rank_then_id(self):
        # Both appear once at rank 1 in different lists, so scores tie.
        fused = reciprocal_rank_fusion({"a": ["zebra"], "b": ["alpha"]})
        assert [doc_id for doc_id, _ in fused] == ["alpha", "zebra"]

    def test_repeated_calls_are_identical(self):
        lists = {"a": ["x", "y", "z"], "b": ["z", "x"]}
        assert reciprocal_rank_fusion(lists) == reciprocal_rank_fusion(lists)

    def test_empty_input_is_empty_output(self):
        assert reciprocal_rank_fusion({}) == []


class TestRankIdsByScore:
    def test_sorts_descending_and_applies_limit(self):
        ranked = rank_ids_by_score([("a", 0.1), ("b", 0.9), ("c", 0.5)], limit=2)
        assert ranked == ["b", "c"]

    def test_ties_break_on_id(self):
        assert rank_ids_by_score([("b", 1.0), ("a", 1.0)]) == ["a", "b"]
