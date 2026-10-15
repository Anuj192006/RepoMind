"""Rank fusion for hybrid retrieval.

The original scorer summed an unbounded BM25 score with a bounded ``SequenceMatcher``
ratio and bounded overlap bonuses:

    score = bm25 + symbol_overlap * 0.45 + path_overlap * 0.22 + fuzzy * 0.75

Those terms live on different scales, so the sum is dominated by whichever BM25 value
happens to be large for a given corpus, and the weights mean nothing across repos.
Reciprocal Rank Fusion combines the *ranks* instead, which is scale-free:

    RRF(d) = sum_i  weight_i / (k + rank_i(d))

``k=60`` is the value from Cormack et al. (2009) and is the default here. The legacy
weighted-sum path is kept as ``fuse_weighted`` so it can be selected by config and
compared against, per the project's requirement that a regression be revertible.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

DEFAULT_RRF_K = 60


def reciprocal_rank_fusion(
    ranked_lists: Mapping[str, Sequence[str]],
    *,
    k: int = DEFAULT_RRF_K,
    weights: Optional[Mapping[str, float]] = None,
) -> List[Tuple[str, float]]:
    """Fuse named ranked lists of document ids into one ranking.

    ``ranked_lists`` maps a retriever name to its ids in descending relevance. Ids
    absent from a list simply contribute nothing for that retriever. Returns
    ``(doc_id, score)`` sorted by score descending, ties broken by best single rank
    then by id so the output is deterministic.
    """
    if k <= 0:
        raise ValueError("RRF k must be positive")

    weights = weights or {}
    scores: Dict[str, float] = {}
    best_rank: Dict[str, int] = {}

    for retriever, doc_ids in ranked_lists.items():
        weight = float(weights.get(retriever, 1.0))
        if weight == 0.0:
            continue
        for position, doc_id in enumerate(doc_ids):
            rank = position + 1
            scores[doc_id] = scores.get(doc_id, 0.0) + weight / (k + rank)
            if doc_id not in best_rank or rank < best_rank[doc_id]:
                best_rank[doc_id] = rank

    return sorted(
        scores.items(),
        key=lambda item: (-item[1], best_rank.get(item[0], 10**9), item[0]),
    )


def fuse_weighted(
    score_lists: Mapping[str, Mapping[str, float]],
    *,
    weights: Optional[Mapping[str, float]] = None,
) -> List[Tuple[str, float]]:
    """Legacy weighted addition of raw scores, retained for comparison only."""
    weights = weights or {}
    scores: Dict[str, float] = {}

    for retriever, doc_scores in score_lists.items():
        weight = float(weights.get(retriever, 1.0))
        for doc_id, value in doc_scores.items():
            scores[doc_id] = scores.get(doc_id, 0.0) + weight * float(value)

    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def rank_ids_by_score(scored: Iterable[Tuple[str, float]], *, limit: Optional[int] = None) -> List[str]:
    """Sort ``(id, score)`` pairs descending and return just the ids."""
    ordered = sorted(scored, key=lambda item: (-item[1], item[0]))
    ids = [doc_id for doc_id, _ in ordered]
    return ids[:limit] if limit is not None else ids
