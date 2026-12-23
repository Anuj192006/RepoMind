# ADR 0004: `auto` never serves hashing vectors; hybrid degrades to bm25_only

- Status: accepted
- Date: 2026-12-24

## Context

`REPOMIND_EMBEDDING_PROVIDER=auto`, the default, picked sentence-transformers
(MiniLM) when it was installed. Otherwise it fell back, silently, to the hashing
provider: a numpy bag-of-tokens projection, not a semantic model. On the 86-query
eval set:

| Config (ast chunker) | Vectors | Hit@5 | MRR |
| --- | --- | --- | --- |
| `bm25_only` | none | 0.756 | 0.562 |
| `hybrid` | hashing | 0.721 | 0.528 |
| `hybrid` | MiniLM | 0.860 | 0.649 |

Hybrid over hashing vectors is worse than turning vectors off. sentence-transformers is
deliberately not in `requirements.txt`, because torch alone outweighs the 512 MB
instance. So every deployment that asked for `hybrid` got the worst-scoring
configuration. ADR 0001 removed this from the shipped default, but opting in to
`hybrid` still reached it.

## Decision

On the server, `auto` without sentence-transformers means no vectors.
`vectors_unavailable_reason()` in `backend/main.py` detects the case. Indexing then
skips embedding entirely, search serves `bm25_only`, and `/api/health` reports:

- `status: "degraded"`;
- a `warnings` entry naming the configured and the served config, with the reason and
  the install command;
- `retrieval_config: "bm25_only"`, the config actually served.

An explicit `REPOMIND_EMBEDDING_PROVIDER=hashing` is still honoured. The tests and the
eval harness use it to exercise the vector and fusion code without torch, and anyone
who sets it has chosen it on purpose.

The hashing provider is kept, not deleted. It is the only way to test the
hybrid/RRF path deterministically without a 90 MB model download, and the eval
harness reports it under its own name (`hashing-512`), so its numbers cannot be
mistaken for MiniLM's.

## Consequences

- A configuration request is never silently turned into something measurably worse
  than its own lexical half. The degradation is visible from outside, which is the
  only view of a Render instance available.
- `/api/health` now reports `degraded` for a misconfiguration, as well as for a failed
  index. Its HTTP status stays 200, so a platform health check that looks only at the
  status code still passes. That is intended: the server is serving correct
  `bm25_only` results.
- The eval harness's own `--embedding-provider auto` still falls back to hashing. It
  labels results with the provider used, so this is visible, and the README's
  reproduce commands name the provider explicitly.
- If a semantic provider that fits in 512 MB is ever added, `auto` should prefer it.
  This rule only forbids the hashing fallback.
