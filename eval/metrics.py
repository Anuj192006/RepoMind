"""Relevance judging and retrieval metrics.

Relevance rule for one retrieved chunk against one labelled query:

* the chunk's file path must be one of the labelled files, **and**
* if the query labels symbols, the chunk's symbol must match one of them.

Symbol matching compares both the full name and its last dotted segment, so a label of
``res.sendFile`` matches a chunk named ``res.sendFile``, and a label of ``save_session``
matches a Python method chunk named ``save_session`` regardless of its class. A chunk
whose file matches but whose symbol does not is *not* counted: file-level credit alone
would hide the chunker's job, which is to land on the right symbol.

Metrics reported:

``Recall@k``  fraction of queries with at least one relevant chunk in the top k.
              (With one relevant *answer* per query this is hit rate / success@k,
              which is the number that matters for "did the developer find it".)
``MRR``       mean of 1/rank of the first relevant chunk, 0 if none in the cutoff.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import mean
from typing import Dict, Iterable, List, Optional, Sequence

MRR_CUTOFF = 10


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _symbol_variants(symbol: Optional[str]) -> set[str]:
    if not symbol:
        return set()
    cleaned = symbol.strip()
    variants = {cleaned, cleaned.lower()}
    tail = cleaned.rsplit(".", 1)[-1]
    variants |= {tail, tail.lower()}
    # `Route.prototype.dispatch` → also match `dispatch`
    variants.add(cleaned.replace(".prototype.", ".").lower())
    return {variant for variant in variants if variant}


def is_relevant(result: Dict, query: Dict) -> bool:
    labelled_files = {_normalize_path(path) for path in query.get("files", [])}
    result_path = _normalize_path(str(result.get("path", "")))
    if result_path not in labelled_files:
        return False

    labelled_symbols = query.get("symbols") or []
    if not labelled_symbols:
        return True

    wanted: set[str] = set()
    for symbol in labelled_symbols:
        wanted |= _symbol_variants(symbol)

    return bool(_symbol_variants(result.get("symbol_name")) & wanted)


def first_relevant_rank(results: Sequence[Dict], query: Dict) -> Optional[int]:
    for position, result in enumerate(results, start=1):
        if is_relevant(result, query):
            return position
    return None


@dataclass
class QueryOutcome:
    query_id: str
    repo: str
    query: str
    confidence: str
    rank: Optional[int]
    latency_ms: float
    top_path: Optional[str] = None
    top_symbol: Optional[str] = None
    candidates: int = 0

    def hit_at(self, k: int) -> bool:
        return self.rank is not None and self.rank <= k


@dataclass
class MetricSummary:
    config: str
    queries: int
    recall_at_5: float
    recall_at_10: float
    mrr: float
    p50_latency_ms: float
    p95_latency_ms: float
    mean_latency_ms: float
    per_repo: Dict[str, Dict[str, float]] = field(default_factory=dict)

    def as_dict(self) -> Dict:
        return {
            "config": self.config,
            "queries": self.queries,
            "recall_at_5": round(self.recall_at_5, 4),
            "recall_at_10": round(self.recall_at_10, 4),
            "mrr": round(self.mrr, 4),
            "p50_latency_ms": round(self.p50_latency_ms, 2),
            "p95_latency_ms": round(self.p95_latency_ms, 2),
            "mean_latency_ms": round(self.mean_latency_ms, 2),
            "per_repo": self.per_repo,
        }


def percentile(values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile. Deterministic and dependency-free."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def summarize(config_name: str, outcomes: Sequence[QueryOutcome]) -> MetricSummary:
    if not outcomes:
        return MetricSummary(config_name, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    latencies = [outcome.latency_ms for outcome in outcomes]

    def recall(k: int, subset: Sequence[QueryOutcome]) -> float:
        return sum(1 for outcome in subset if outcome.hit_at(k)) / len(subset) if subset else 0.0

    def mrr(subset: Sequence[QueryOutcome]) -> float:
        if not subset:
            return 0.0
        return mean(
            1.0 / outcome.rank if outcome.rank is not None and outcome.rank <= MRR_CUTOFF else 0.0
            for outcome in subset
        )

    per_repo: Dict[str, Dict[str, float]] = {}
    for repo in sorted({outcome.repo for outcome in outcomes}):
        subset = [outcome for outcome in outcomes if outcome.repo == repo]
        per_repo[repo] = {
            "queries": len(subset),
            "recall_at_5": round(recall(5, subset), 4),
            "recall_at_10": round(recall(10, subset), 4),
            "mrr": round(mrr(subset), 4),
        }

    return MetricSummary(
        config=config_name,
        queries=len(outcomes),
        recall_at_5=recall(5, outcomes),
        recall_at_10=recall(10, outcomes),
        mrr=mrr(outcomes),
        p50_latency_ms=percentile(latencies, 0.50),
        p95_latency_ms=percentile(latencies, 0.95),
        mean_latency_ms=mean(latencies),
        per_repo=per_repo,
    )


def markdown_table(summaries: Iterable[MetricSummary]) -> str:
    header = (
        "| Config | Queries | Recall@5 | Recall@10 | MRR | p50 (ms) | p95 (ms) |\n"
        "| --- | --- | --- | --- | --- | --- | --- |"
    )
    rows = [
        f"| `{summary.config}` | {summary.queries} | {summary.recall_at_5:.3f} | "
        f"{summary.recall_at_10:.3f} | {summary.mrr:.3f} | {summary.p50_latency_ms:.1f} | "
        f"{summary.p95_latency_ms:.1f} |"
        for summary in summaries
    ]
    return "\n".join([header, *rows])


def per_repo_markdown_table(summaries: Iterable[MetricSummary]) -> str:
    header = "| Config | Repo | Queries | Recall@5 | Recall@10 | MRR |\n| --- | --- | --- | --- | --- | --- |"
    rows: List[str] = []
    for summary in summaries:
        for repo, values in summary.per_repo.items():
            rows.append(
                f"| `{summary.config}` | {repo} | {int(values['queries'])} | "
                f"{values['recall_at_5']:.3f} | {values['recall_at_10']:.3f} | {values['mrr']:.3f} |"
            )
    return "\n".join([header, *rows])
