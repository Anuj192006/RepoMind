#!/usr/bin/env python3
"""Run the retrieval eval over the pinned corpora and emit JSON + a markdown table.

    python eval/run_eval.py                          # all four standard configs
    python eval/run_eval.py --configs bm25_only hybrid
    python eval/run_eval.py --chunker legacy         # same configs, old chunker
    python eval/run_eval.py --ablation               # the full before/after matrix

An index is built once per (repo, chunker) pair and reused across configs, so adding a
config costs query time only. Embeddings are cached on disk by content hash, so a
second run over unchanged corpora does no model work.

Seeds are fixed and every ranking tie-breaks on chunk id, so repeated runs over the
same corpora produce identical rankings.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence

EVAL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EVAL_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT / "backend"))

import numpy as np  # noqa: E402

from embeddings import CachedEmbedder  # noqa: E402
from indexer import build_index  # noqa: E402
from search_index import CONFIGS, RetrievalConfig, SearchIndex, get_config  # noqa: E402

from metrics import (  # noqa: E402
    MetricSummary,
    QueryOutcome,
    first_relevant_rank,
    markdown_table,
    per_repo_markdown_table,
    summarize,
)

SEED = 1337
DEFAULT_CONFIGS = ["bm25_only", "vector_only", "hybrid", "hybrid_rerank"]
RESULTS_LIMIT = 10


def set_seeds() -> None:
    random.seed(SEED)
    np.random.seed(SEED)
    os.environ.setdefault("PYTHONHASHSEED", str(SEED))


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def git_sha(repo: Path) -> Optional[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    return result.stdout.strip() if result.returncode == 0 else None


class IndexCache:
    """Builds at most one index per (repo, chunker) and shares one embedder."""

    def __init__(self, corpora_dir: Path, embedding_provider: str = "auto") -> None:
        self.corpora_dir = corpora_dir
        self.embedder = CachedEmbedder(embedding_provider)
        self._indexes: Dict[tuple, SearchIndex] = {}
        self.build_times: Dict[tuple, float] = {}

    def get(self, repo: str, chunker: str, *, needs_vectors: bool) -> SearchIndex:
        key = (repo, chunker)
        if key not in self._indexes:
            repo_path = self.corpora_dir / repo
            started = time.perf_counter()
            index = build_index(repo_path, chunker=chunker, commit_sha=git_sha(repo_path))
            index.set_embedder(self.embedder)
            self.build_times[key] = (time.perf_counter() - started) * 1000.0
            self._indexes[key] = index
            print(
                f"  built index {repo}/{chunker}: {len(index)} chunks "
                f"in {self.build_times[key] / 1000:.1f}s"
            )
        index = self._indexes[key]
        if needs_vectors and not index.vectors_ready:
            started = time.perf_counter()
            index.ensure_vectors()
            print(
                f"  embedded {repo}/{chunker}: {len(index)} chunks "
                f"in {(time.perf_counter() - started):.1f}s (provider={self.embedder.name})"
            )
        return index


def run_config(
    config: RetrievalConfig,
    queries: Sequence[dict],
    cache: IndexCache,
    *,
    groq_api_key: Optional[str] = None,
    verbose: bool = False,
) -> tuple[MetricSummary, List[QueryOutcome]]:
    outcomes: List[QueryOutcome] = []

    # Warm every index this config touches before timing any query, so build and
    # embedding cost never lands inside a measured latency.
    for repo in sorted({query["repo"] for query in queries}):
        cache.get(repo, config.chunker, needs_vectors=config.use_vector)

    rerank_fn = None
    rerank_skipped = False
    if config.rerank:
        if not groq_api_key:
            # Reporting these as `hybrid_rerank` would be a lie: without the key this
            # measures plain hybrid. The caller relabels the row so it cannot be
            # mistaken for a real reranked result.
            print(f"  {config.name}: no GROQ_API_KEY → rerank stage skipped, row will be marked")
            rerank_skipped = True
        else:
            rerank_fn = _load_reranker()

    for query in queries:
        index = cache.get(query["repo"], config.chunker, needs_vectors=config.use_vector)

        started = time.perf_counter()
        results = index.retrieve(query["query"], config, limit=config.candidate_limit)
        if rerank_fn is not None:
            results = rerank_fn(query["query"], groq_api_key, results)
        latency_ms = (time.perf_counter() - started) * 1000.0

        top = results[:RESULTS_LIMIT]
        rank = first_relevant_rank(top, query)
        outcomes.append(
            QueryOutcome(
                query_id=query["id"],
                repo=query["repo"],
                query=query["query"],
                confidence=query.get("confidence", "high"),
                rank=rank,
                latency_ms=latency_ms,
                top_path=top[0]["path"] if top else None,
                top_symbol=top[0].get("symbol_name") if top else None,
                candidates=len(results),
            )
        )

        if verbose and rank is None:
            print(f"    MISS {query['id']}: {query['query']}")
            for result in top[:3]:
                print(f"         got {result['path']}::{result.get('symbol_name')}")

    name = config.name + (" (RERANK SKIPPED: no GROQ_API_KEY)" if rerank_skipped else "")
    return summarize(name, outcomes), outcomes


def _load_reranker():
    """Wrap the async Groq reranker from the backend in a sync call."""
    import asyncio

    from groq_client import rerank_with_groq
    from settings import Settings

    model = Settings().groq_model

    def rerank(query: str, api_key: str, candidates: List[dict]) -> List[dict]:
        try:
            outcome = asyncio.run(rerank_with_groq(query, api_key, candidates, model=model))
        except Exception as exc:
            print(f"    rerank failed ({exc}); falling back to fused order")
            return candidates
        if not outcome.results:
            if outcome.ai_error:
                print(f"    rerank error: {outcome.ai_error}")
            return candidates
        reordered: List[dict] = []
        by_id = {candidate["id"]: candidate for candidate in candidates}
        for result in outcome.results:
            candidate = by_id.get(result.id)
            reordered.append(
                candidate
                if candidate is not None
                else {"path": result.path, "symbol_name": result.symbol_name, "id": result.id}
            )
        seen = {item["id"] for item in reordered}
        reordered.extend(candidate for candidate in candidates if candidate["id"] not in seen)
        return reordered

    return rerank


def ablation_configs() -> List[RetrievalConfig]:
    """The matrix that isolates the AST chunker and the RRF change."""
    return [
        get_config("bm25_only", chunker="legacy"),
        get_config("bm25_only", chunker="ast"),
        get_config("vector_only", chunker="legacy"),
        get_config("vector_only", chunker="ast"),
        get_config("hybrid_weighted", chunker="legacy"),
        get_config("hybrid_weighted", chunker="ast"),
        get_config("hybrid", chunker="legacy"),
        get_config("hybrid", chunker="ast"),
    ]


def label(config: RetrievalConfig) -> str:
    return f"{config.name} [{config.chunker}]"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--configs", nargs="*", default=DEFAULT_CONFIGS, choices=sorted(CONFIGS))
    parser.add_argument("--chunker", default="ast", choices=["ast", "legacy"])
    parser.add_argument("--ablation", action="store_true", help="run the full chunker x fusion matrix")
    parser.add_argument("--corpora-dir", default=str(EVAL_DIR / "corpora"))
    parser.add_argument("--out-dir", default=str(EVAL_DIR / "results"))
    parser.add_argument("--repos", nargs="*", help="limit to these corpora")
    parser.add_argument("--limit", type=int, help="limit to the first N queries")
    parser.add_argument("--embedding-provider", default="auto", choices=["auto", "local", "hashing"])
    parser.add_argument("--verbose", action="store_true", help="print misses")
    args = parser.parse_args()

    set_seeds()

    corpora_dir = Path(args.corpora_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    queries = load_json(EVAL_DIR / "ground_truth.json")["queries"]
    if args.repos:
        queries = [query for query in queries if query["repo"] in set(args.repos)]
    if args.limit:
        queries = queries[: args.limit]

    missing = sorted({query["repo"] for query in queries} - {p.name for p in corpora_dir.glob("*") if p.is_dir()})
    if missing:
        print(f"missing corpora: {missing}. Run: python eval/fetch_corpora.py")
        return 1

    configs = (
        ablation_configs()
        if args.ablation
        else [get_config(name, chunker=args.chunker) for name in args.configs]
    )

    groq_api_key = os.getenv("GROQ_API_KEY", "").strip() or None
    cache = IndexCache(corpora_dir, embedding_provider=args.embedding_provider)

    print(f"{len(queries)} queries over {len({q['repo'] for q in queries})} corpora\n")

    summaries: List[MetricSummary] = []
    all_outcomes: Dict[str, List[dict]] = {}

    for config in configs:
        name = label(config)
        print(f"running {name}: {config.describe()}")
        summary, outcomes = run_config(
            config, queries, cache, groq_api_key=groq_api_key, verbose=args.verbose
        )
        # Keep any "rerank skipped" marker the runner added.
        summary.config = name if summary.config == config.name else f"{name} {summary.config.split(config.name, 1)[1].strip()}"
        summaries.append(summary)
        all_outcomes[name] = [asdict(outcome) for outcome in outcomes]
        print(
            f"  recall@5={summary.recall_at_5:.3f} recall@10={summary.recall_at_10:.3f} "
            f"mrr={summary.mrr:.3f} p50={summary.p50_latency_ms:.1f}ms p95={summary.p95_latency_ms:.1f}ms\n"
        )

    cache.embedder.flush()

    table = markdown_table(summaries)
    per_repo = per_repo_markdown_table(summaries)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "seed": SEED,
        "embedding_provider": cache.embedder.name,
        "groq_rerank_enabled": bool(groq_api_key),
        "query_count": len(queries),
        "corpora": {
            spec["name"]: {"sha": spec["sha"], "ref": spec["ref"]}
            for spec in load_json(EVAL_DIR / "corpora.json")["corpora"]
        },
        "index_build_ms": {f"{repo}/{chunker}": round(ms, 1) for (repo, chunker), ms in cache.build_times.items()},
        "chunk_counts": {
            f"{repo}/{chunker}": len(index)
            for (repo, chunker), index in cache._indexes.items()  # noqa: SLF001
        },
        "summaries": [summary.as_dict() for summary in summaries],
        "outcomes": all_outcomes,
    }

    suffix = "ablation" if args.ablation else "configs"
    json_path = out_dir / f"results_{suffix}.json"
    md_path = out_dir / f"results_{suffix}.md"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines = [
        f"# RepoMind retrieval eval ({suffix})",
        "",
        f"- {len(queries)} labelled queries over {len(payload['corpora'])} repos pinned by SHA",
        f"- embedding provider: `{cache.embedder.name}`",
        f"- Groq rerank: {'enabled' if groq_api_key else 'disabled (no GROQ_API_KEY)'}",
        f"- seed: {SEED}",
        "",
        "## Overall",
        "",
        table,
        "",
        "## Per repository",
        "",
        per_repo,
        "",
        "## Chunk counts",
        "",
        "| Index | Chunks | Build (s) |",
        "| --- | --- | --- |",
    ]
    for key, count in payload["chunk_counts"].items():
        build_ms = payload["index_build_ms"].get(key, 0.0)
        lines.append(f"| `{key}` | {count} | {build_ms / 1000:.1f} |")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(table)
    print(f"\nwrote {json_path}\nwrote {md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
