# ADR 0001: Shipped retrieval defaults are chosen for the 512 MB deployment, not for quality

- Status: accepted; chunker default superseded by ADR 0003
- Date: 2026-12-24

## Context

RepoMind is deployed on Render's free tier: one instance with 512 MB of memory, and no
paid tier will be used. The server reads two settings at startup:

- `REPOMIND_CHUNKER`: `ast` (tree-sitter) or `legacy` (regex and brace matching).
- `REPOMIND_RETRIEVAL_CONFIG`: `bm25_only`, `vector_only`, `hybrid`, `hybrid_weighted`
  or `hybrid_rerank`.

Until this ADR, the code defaulted to `ast` + `hybrid`, the best-scoring combination on
the eval set. Two measurements showed that default is wrong for the deployment target.

**Memory.** Docker container with `--memory=512m --memory-swap=512m`, built from the
exact commit. Peak is cgroup v2 `memory.peak`.

| Code | Settings | Upload sequence | Peak | Outcome |
| --- | --- | --- | --- | --- |
| Previous production (4a0e708) | n/a | django | 389 MiB | survived |
| Previous production (4a0e708) | n/a | fastapi, then django | 442 MiB | survived |
| This branch | `ast` + `hybrid` | fastapi | 217 MiB | survived |
| This branch | `ast` + `hybrid` | django | n/a | OOM-killed |
| This branch | `ast` + `hybrid` | fastapi, then django | n/a | OOM-killed |
| This branch | `ast` + `bm25_only` | django | n/a | OOM-killed |
| This branch | `legacy` + `bm25_only` | fastapi | 161 MiB | survived |
| This branch | `legacy` + `bm25_only` | django | 392 MiB | survived |

The tree-sitter chunker is what pushes the django-sized upload (about 40k chunks) past
512 MB; turning vectors off is not enough. These runs were on arm64 (Apple Silicon
Docker). Render runs amd64 through its native Python runtime, not this Dockerfile, so
the absolute numbers there will differ. The ranking of configurations is the claim this
ADR relies on, not the exact MiB.

**Quality.** Hit@5 and MRR over the 86-query eval set (requests, flask, express):

| Settings | Embeddings | Hit@5 | MRR |
| --- | --- | --- | --- |
| `legacy` + `bm25_only` | none | 0.523 | 0.416 |
| `ast` + `bm25_only` | none | 0.756 | 0.562 |
| `ast` + `hybrid` | hashing (numpy fallback) | 0.721 | 0.528 |
| `ast` + `hybrid` | MiniLM (sentence-transformers) | 0.860 | 0.649 |

The best row needs sentence-transformers, which brings in torch. Loading torch and the
model peaked at 476 MB on its own (macOS, measured), before any index is held, so it
cannot run in 512 MB. Without it, `hybrid` falls back to the hashing provider and
scores below `bm25_only`. The old default therefore shipped a configuration that was
measurably worse than switching vectors off, on top of being OOM-prone.

## Decision

The server's defaults are `REPOMIND_CHUNKER=legacy` and
`REPOMIND_RETRIEVAL_CONFIG=bm25_only`: the only measured configuration that survives a
django-sized upload in 512 MB. They live in `backend/main.py` as
`SHIPPED_CHUNKER` and `SHIPPED_RETRIEVAL_CONFIG`, and `retrieval_settings()` reads the
environment. Tests in `backend/tests/test_api.py::TestShippedRetrievalDefaults` pin
them.

Better configurations are opt-in through the environment. For local work with MiniLM:

```
REPOMIND_CHUNKER=ast
REPOMIND_RETRIEVAL_CONFIG=hybrid
REPOMIND_EMBEDDING_PROVIDER=local
```

Unknown values now fail at startup. Previously an unknown `REPOMIND_CHUNKER`, such as
`AST`, silently meant `legacy`.

The defaults live in code rather than in the hosting dashboard. A fresh deploy, a
`docker run` with no flags, or a new contributor then gets the safe configuration
without knowing about it. Nothing outside the repository has to stay in sync.

The library and the eval harness keep `ast` as their default. They select
configurations explicitly and are not constrained by the deployment.

## Consequences

- The live demo runs the lowest-quality measured configuration: hit@5 0.523 against
  0.756 for `ast` + `bm25_only` and 0.860 for MiniLM `hybrid`. The README's main table
  leads with that row so the number a reviewer can reproduce on the demo is the one they
  see first.
- The shipped default is no longer worse than its own lexical half, which fixes the
  hashing-hybrid defect for anyone who does not opt in. Opting in to `hybrid` without
  sentence-transformers still silently falls back to hashing. That remaining case is a
  separate decision.
- Revisit when the tree-sitter chunker survives a django-sized upload in 512 MB with
  headroom, meaning a peak at or below the previous production's 442 MiB on the
  fastapi-then-django sequence. Then `SHIPPED_CHUNKER` becomes `ast`, worth +23 points
  of hit@5 with no new dependency. That memory fix is the next piece of work.
- MiniLM `hybrid` will not be the deployed default while the target is a 512 MB
  instance with torch as the only embedding runtime.

## Update, 2026-12-24 (later the same day)

- **The `ast` + `bm25_only` django row above is a single run.** Three repeats on the
  same image survived at 468–475 MiB. That configuration was borderline, not
  reliably fatal. The fastapi-then-django sequence is the one that reliably reaches the
  limit: 512, 512 MiB, then OOM-killed in three runs.
- **The revisit condition is met.** After the chunk slimming in ADR 0002, `ast` +
  `bm25_only` peaks at 367–368 MiB on fastapi then django.
