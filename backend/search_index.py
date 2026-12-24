"""The retrieval index and the configurable search pipeline.

``main.py`` keeps its role as the HTTP layer and holds one module-level
:class:`SearchIndex`. Retrieval lives here so the eval harness can build an index over
an arbitrary directory and run a named :class:`RetrievalConfig` against it without
touching FastAPI or global request state.

Pipelines, selected by config name:

===================  ===========================================================
``bm25_only``        Lexical only, using the original weighted scorer that ships
                     in production (BM25 + symbol/path overlap + fuzzy ratio).
``vector_only``      Embedding cosine similarity only.
``hybrid``           Reciprocal Rank Fusion of the lexical and vector rankings.
``hybrid_weighted``  Hybrid, but fused by weighted addition of normalised scores.
                     Kept so the RRF change stays measurable (and revertible).
``hybrid_rerank``    ``hybrid`` followed by the Groq LLM reranker.
===================  ===========================================================
"""

from __future__ import annotations

import heapq
import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
from documents import embed_text_of
from embeddings import CachedEmbedder
from fusion import DEFAULT_RRF_K, fuse_weighted, reciprocal_rank_fusion
from text_utils import normalize_identifier, tokenize

QUERY_EXPANSIONS = {
    "login": ["auth", "signin", "token", "credential", "session"],
    "authentication": ["auth", "login", "jwt", "token", "session", "credential"],
    "auth": ["authentication", "login", "jwt", "token", "session"],
    "api": ["endpoint", "request", "fetch", "axios", "http", "route"],
    "fetch": ["load", "query", "request", "api", "axios", "db"],
    "data": ["fetch", "load", "query", "db", "database", "select"],
    "payment": ["billing", "charge", "stripe", "checkout", "invoice", "transaction"],
    "dashboard": ["analytics", "stats", "summary", "overview"],
    "navbar": ["nav", "navigation", "header", "menu"],
    "component": ["react", "jsx", "tsx", "render", "ui"],
    "renders": ["render", "return", "component", "jsx"],
}

BM25_K1 = 1.5
BM25_B = 0.75

SYMBOL_OVERLAP_WEIGHT = 0.45
PATH_OVERLAP_WEIGHT = 0.22
FUZZY_WEIGHT = 0.75
# RRF reads the whole lexical ranking, not just the results. Ranks this deep add at most
# 1/(60+100) each, so below it the ranking without the fuzzy bonus is close enough.
FUSION_LEXICAL_DEPTH = 100


def build_query_terms(query: str) -> list[tuple[str, float]]:
    """Query tokens plus synonym expansions at a reduced weight."""
    weighted_terms: list[tuple[str, float]] = []
    seen = set()

    for term in tokenize(query):
        if term not in seen:
            weighted_terms.append((term, 1.0))
            seen.add(term)
        for expanded in QUERY_EXPANSIONS.get(term, []):
            if expanded not in seen:
                weighted_terms.append((expanded, 0.6))
                seen.add(expanded)

    return weighted_terms


@dataclass(frozen=True)
class RetrievalConfig:
    """One point in the retrieval design space."""

    name: str
    use_lexical: bool = True
    use_vector: bool = False
    fusion: str = "rrf"  # "rrf" | "weighted" | "none"
    rerank: bool = False
    chunker: str = "ast"  # "ast" | "legacy"
    rrf_k: int = DEFAULT_RRF_K
    lexical_weight: float = 1.0
    vector_weight: float = 1.0
    candidate_limit: int = 25
    embedding_provider: str = "auto"

    def describe(self) -> str:
        parts = []
        if self.use_lexical:
            parts.append("bm25")
        if self.use_vector:
            parts.append("vector")
        joined = "+".join(parts) or "none"
        if self.use_lexical and self.use_vector:
            joined += f" via {self.fusion}" + (f"(k={self.rrf_k})" if self.fusion == "rrf" else "")
        if self.rerank:
            joined += " + groq rerank"
        return f"{joined}, chunker={self.chunker}"


CONFIGS: dict[str, RetrievalConfig] = {
    "bm25_only": RetrievalConfig(name="bm25_only", use_lexical=True, use_vector=False, fusion="none"),
    "vector_only": RetrievalConfig(name="vector_only", use_lexical=False, use_vector=True, fusion="none"),
    "hybrid": RetrievalConfig(name="hybrid", use_lexical=True, use_vector=True, fusion="rrf"),
    "hybrid_weighted": RetrievalConfig(
        name="hybrid_weighted", use_lexical=True, use_vector=True, fusion="weighted"
    ),
    "hybrid_rerank": RetrievalConfig(
        name="hybrid_rerank", use_lexical=True, use_vector=True, fusion="rrf", rerank=True
    ),
}


def get_config(name: str, **overrides) -> RetrievalConfig:
    if name not in CONFIGS:
        raise KeyError(f"Unknown retrieval config '{name}'. Known: {sorted(CONFIGS)}")
    config = CONFIGS[name]
    return replace(config, **overrides) if overrides else config


class SearchIndex:
    """Holds chunk documents plus the lexical and vector structures over them."""

    def __init__(self, *, embedder: CachedEmbedder | None = None) -> None:
        self.chunks: list[dict] = []
        self.doc_frequencies: Counter = Counter()
        self.average_document_length: float = 0.0
        self.repo_path: Path | None = None
        self.commit_sha: str | None = None
        self._embedder = embedder
        self._vectors: np.ndarray | None = None
        self._vector_ids: list[str] = []
        self._by_id: dict[str, dict] = {}

    # ---------------------------------------------------------------- build
    def set_chunks(
        self, chunks: Sequence[dict], *, repo_path: Path | None = None, commit_sha: str | None = None
    ) -> None:
        self.chunks = list(chunks)
        self._by_id = {chunk["id"]: chunk for chunk in self.chunks}
        self.doc_frequencies, self.average_document_length = self._prepare_lexical(self.chunks)
        self.repo_path = repo_path if repo_path is not None else self.repo_path
        self.commit_sha = commit_sha
        self._vectors = None
        self._vector_ids = []

    def apply_delta(
        self,
        *,
        removed_ids: Iterable[str] = (),
        added_chunks: Sequence[dict] = (),
        commit_sha: str | None = None,
    ) -> dict[str, int]:
        """Apply an incremental change without rebuilding the whole index.

        Vectors for surviving chunks are carried over, so only genuinely new chunks
        are embedded. Returns counts for the caller to report.
        """
        removed = set(removed_ids)
        added_by_id = {chunk["id"]: chunk for chunk in added_chunks}

        # An id present in both is a replacement; keep the new document.
        surviving = [
            chunk for chunk in self.chunks if chunk["id"] not in removed and chunk["id"] not in added_by_id
        ]

        had_vectors = self.vectors_ready
        # Vectors are reused by *content hash*, never by chunk id. A chunk id is
        # path:lines:symbol, which is unchanged when a function body is edited in
        # place — keying on it would hand the edited chunk its stale embedding.
        old_rows: dict[str, np.ndarray] = {}
        if had_vectors and self._vectors is not None:
            by_id = {chunk["id"]: chunk for chunk in self.chunks}
            for position, chunk_id in enumerate(self._vector_ids):
                previous = by_id.get(chunk_id)
                if previous is not None:
                    old_rows[previous["content_hash"]] = self._vectors[position]

        new_chunks = surviving + list(added_by_id.values())
        self.set_chunks(new_chunks, repo_path=self.repo_path, commit_sha=commit_sha or self.commit_sha)

        embedded = 0
        if had_vectors:
            missing = [chunk for chunk in new_chunks if chunk["content_hash"] not in old_rows]
            # Two chunks can share a content hash (identical text), so embed uniques.
            unique_missing: dict[str, dict] = {}
            for chunk in missing:
                unique_missing.setdefault(chunk["content_hash"], chunk)
            embedded = len(unique_missing)

            dim = next(iter(old_rows.values())).shape[0] if old_rows else (self.embedder.dim or 384)
            fresh_rows: dict[str, np.ndarray] = {}
            if unique_missing:
                hashes = list(unique_missing)
                encoded = self.embedder.encode(
                    [self.embed_text_for(unique_missing[digest]) for digest in hashes]
                )
                fresh_rows = {digest: encoded[position] for position, digest in enumerate(hashes)}
                dim = encoded.shape[1]

            matrix = np.zeros((len(new_chunks), dim), dtype=np.float32)
            for position, chunk in enumerate(new_chunks):
                digest = chunk["content_hash"]
                row = old_rows.get(digest)
                if row is None:
                    row = fresh_rows[digest]
                matrix[position] = row

            self._vectors = matrix
            self._vector_ids = [chunk["id"] for chunk in new_chunks]
            self.embedder.flush()

        return {
            "chunks_removed": len(removed),
            "chunks_added": len(added_by_id),
            "chunks_total": len(new_chunks),
            "chunks_embedded": embedded,
            "chunks_vector_reused": (len(new_chunks) - embedded) if had_vectors else 0,
        }

    @staticmethod
    def _prepare_lexical(chunks: Sequence[dict]) -> tuple[Counter, float]:
        if not chunks:
            return Counter(), 0.0
        df_counter: Counter = Counter()
        total_length = 0
        for chunk in chunks:
            total_length += chunk["document_length"]
            for term in chunk["term_freqs"]:
                df_counter[term] += 1
        return df_counter, total_length / len(chunks)

    @property
    def embedder(self) -> CachedEmbedder:
        if self._embedder is None:
            self._embedder = CachedEmbedder("auto")
        return self._embedder

    def set_embedder(self, embedder: CachedEmbedder) -> None:
        self._embedder = embedder
        self._vectors = None
        self._vector_ids = []

    def embed_text_for(self, chunk: dict) -> str:
        """Text handed to the embedding model: context header + code body."""
        return embed_text_of(chunk)

    def ensure_vectors(self, *, flush: bool = True) -> None:
        """Embed every chunk that is not already embedded. Cached on disk."""
        if self._vectors is not None and len(self._vector_ids) == len(self.chunks):
            return
        if not self.chunks:
            self._vectors = np.zeros((0, self.embedder.dim or 384), dtype=np.float32)
            self._vector_ids = []
            return

        texts = [self.embed_text_for(chunk) for chunk in self.chunks]
        self._vectors = self.embedder.encode(texts)
        self._vector_ids = [chunk["id"] for chunk in self.chunks]
        if flush:
            self.embedder.flush()

    @property
    def vectors_ready(self) -> bool:
        return self._vectors is not None and len(self._vector_ids) == len(self.chunks)

    # ------------------------------------------------------------- scoring
    def bm25_score(self, weighted_terms: Sequence[tuple[str, float]], chunk: dict) -> float:
        if not self.chunks:
            return 0.0

        score = 0.0
        total_docs = max(1, len(self.chunks))
        avgdl = self.average_document_length or 1.0
        doc_length = chunk["document_length"] or 1

        for term, weight in weighted_terms:
            freq = chunk["term_freqs"].get(term, 0)
            if freq <= 0:
                continue
            doc_freq = self.doc_frequencies.get(term, 0)
            idf = math.log(1 + (total_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            denominator = freq + BM25_K1 * (1 - BM25_B + BM25_B * (doc_length / avgdl))
            score += weight * idf * ((freq * (BM25_K1 + 1)) / denominator)

        return score

    @staticmethod
    def fuzzy_score(query: str, chunk: dict) -> float:
        normalized_query = normalize_identifier(query)
        if not normalized_query:
            return 0.0
        return SequenceMatcher(None, normalized_query, chunk["search_text"]).ratio()

    def lexical_scores(self, query: str, *, exact_top: int | None = None) -> dict[str, float]:
        """The production lexical scorer: BM25 plus overlap and fuzzy bonuses.

        The fuzzy bonus is a character-level diff and dominates the cost of a search, so
        with ``exact_top`` it is computed only where it can matter. Each chunk's bonus
        has a cheap upper bound. Chunks are visited from the highest possible score
        down, and the pass stops once the next one cannot reach the ``exact_top``-th best
        score. The top ``exact_top`` are exactly what scoring every chunk would give; the
        rest keep their score without the bonus.
        """
        weighted_terms = build_query_terms(query)
        raw_terms = {term for term, _ in weighted_terms}
        fuzzy_query_length = len(normalize_identifier(query))
        scores: dict[str, float] = {}
        bounded: list[tuple[float, int, float]] = []

        for position, chunk in enumerate(self.chunks):
            base = (
                self.bm25_score(weighted_terms, chunk)
                + len(raw_terms & chunk["symbol_terms"]) * SYMBOL_OVERLAP_WEIGHT
                + len(raw_terms & chunk["path_terms"]) * PATH_OVERLAP_WEIGHT
            )
            if base > 0:
                scores[chunk["id"]] = base
            bound = _fuzzy_ratio_bound(fuzzy_query_length, len(chunk["search_text"]))
            bounded.append((-(base + bound * FUZZY_WEIGHT), position, base))

        bounded.sort()
        best: list[float] = []  # min-heap of the exact_top best final scores so far
        for negative_bound, position, base in bounded:
            if exact_top is not None and len(best) >= exact_top and -negative_bound < best[0]:
                break
            chunk = self.chunks[position]
            score = base + self.fuzzy_score(query, chunk) * FUZZY_WEIGHT
            if score > 0:
                scores[chunk["id"]] = score
            if exact_top is not None:
                heapq.heappush(best, score)
                if len(best) > exact_top:
                    heapq.heappop(best)

        return scores

    def vector_scores(self, query: str) -> dict[str, float]:
        self.ensure_vectors()
        if self._vectors is None or self._vectors.size == 0:
            return {}
        query_vector = self.embedder.encode_query(query)
        norm = float(np.linalg.norm(query_vector))
        if norm > 0:
            query_vector = query_vector / norm
        similarities = self._vectors @ query_vector
        return {chunk_id: float(score) for chunk_id, score in zip(self._vector_ids, similarities, strict=True)}

    # -------------------------------------------------------------- search
    def retrieve(self, query: str, config: RetrievalConfig, *, limit: int | None = None) -> list[dict]:
        """Rank chunks for a query. Returns chunk dicts with a ``local_score`` added.

        The LLM rerank step is *not* applied here; it is async and lives in the HTTP
        layer. ``config.rerank`` only signals that a caller should apply it.
        """
        limit = limit or config.candidate_limit
        if not self.chunks:
            return []

        lexical_depth = max(limit, FUSION_LEXICAL_DEPTH) if config.use_vector else limit
        lexical = self.lexical_scores(query, exact_top=lexical_depth) if config.use_lexical else {}
        vector = self.vector_scores(query) if config.use_vector else {}

        if config.use_lexical and config.use_vector:
            if config.fusion == "weighted":
                ordered = fuse_weighted(
                    {"lexical": _min_max_normalize(lexical), "vector": _min_max_normalize(vector)},
                    weights={"lexical": config.lexical_weight, "vector": config.vector_weight},
                )
            else:
                ordered = reciprocal_rank_fusion(
                    {
                        "lexical": _ids_by_score(lexical),
                        "vector": _ids_by_score(vector),
                    },
                    k=config.rrf_k,
                    weights={"lexical": config.lexical_weight, "vector": config.vector_weight},
                )
        elif config.use_vector:
            ordered = sorted(vector.items(), key=lambda item: (-item[1], item[0]))
        else:
            ordered = sorted(lexical.items(), key=lambda item: (-item[1], item[0]))

        results: list[dict] = []
        for chunk_id, score in ordered[:limit]:
            chunk = self._by_id.get(chunk_id)
            if chunk is None:
                continue
            enriched = dict(chunk)
            enriched["local_score"] = float(score)
            enriched["lexical_score"] = float(lexical.get(chunk_id, 0.0))
            enriched["vector_score"] = float(vector.get(chunk_id, 0.0))
            results.append(enriched)

        if not results:
            # Preserve the original behaviour of returning *something* indexable.
            no_scores = {"local_score": 0.0, "lexical_score": 0.0, "vector_score": 0.0}
            return [{**chunk, **no_scores} for chunk in self.chunks[:limit]]

        return results

    def get(self, chunk_id: str) -> dict | None:
        return self._by_id.get(chunk_id)

    def vector_for(self, chunk_id: str) -> np.ndarray | None:
        """The stored embedding for a chunk, or None. Used by tests and diagnostics."""
        if self._vectors is None or chunk_id not in self._vector_ids:
            return None
        return self._vectors[self._vector_ids.index(chunk_id)]

    def __len__(self) -> int:
        return len(self.chunks)


def _fuzzy_ratio_bound(query_length: int, text_length: int) -> float:
    """Most SequenceMatcher.ratio() can be: every character of the shorter text matched."""
    total = query_length + text_length
    return 2.0 * min(query_length, text_length) / total if total else 0.0


def _ids_by_score(scores: dict[str, float]) -> list[str]:
    return [chunk_id for chunk_id, _ in sorted(scores.items(), key=lambda item: (-item[1], item[0]))]


def _min_max_normalize(scores: dict[str, float]) -> dict[str, float]:
    """Scale scores to [0, 1]. Needed before any weighted addition is meaningful."""
    if not scores:
        return {}
    values = list(scores.values())
    low, high = min(values), max(values)
    if high - low < 1e-12:
        return {key: 1.0 for key in scores}
    span = high - low
    return {key: (value - low) / span for key, value in scores.items()}
