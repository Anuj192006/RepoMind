# ADR 0007: Run the fuzzy pass only where it can change the results

- Status: accepted
- Date: 2026-12-24

## Context

A chunk's lexical score is BM25, plus symbol and path overlap, plus 0.75 times a fuzzy
ratio (`difflib.SequenceMatcher`) between the query and the chunk's path, name and
preview. The fuzzy ratio is a character-level diff in pure Python and ran on every
chunk. It took about 95% of the time of a search: 76 ms of median latency at 1,600
chunks and 2.8 s at 41,000.

The obvious fix is to score only the top N chunks by BM25. N is then a guess: too small
and a chunk that the fuzzy bonus would have lifted into the results is lost.

## Decision

Stop when no remaining chunk can reach the results, instead of after a fixed N.

- A ratio of two strings of length *q* and *t* cannot exceed `2·min(q, t) / (q + t)`.
  Queries are short and chunk texts are long, so this bound is usually far below 1.
- Each chunk's score without the bonus, plus 0.75 times that bound, is the most it can
  reach. Chunks are visited from the highest such maximum down.
- Once the next maximum is below the 25th best real score, the pass ends. Everything
  left would have scored lower.

The top 25 are exactly those of scoring every chunk, by construction, and a test compares
the two. Rank fusion reads the whole lexical ranking rather than the top 25, so for
hybrid configs the exact part is 100 deep, and lower ranks are ordered without the bonus.

## Consequences

86-query eval, laptop (Apple Silicon), three alternating runs each:

| | Hit@5 | Hit@10 | MRR | p50 | p95 |
|---|---|---|---|---|---|
| `bm25_only`, before | 0.756 | 0.895 | 0.562 | 73–79 ms | 112–137 ms |
| `bm25_only`, after | 0.756 | 0.895 | 0.562 | 2.7 ms | 3.6–3.9 ms |
| `hybrid` + MiniLM, before | 0.860 | 0.872 | 0.649 | | |
| `hybrid` + MiniLM, after | 0.860 | 0.872 | 0.649 | | |

No query changed rank in either configuration. The median query compares about 35 chunks.

- **The worst case is still every chunk.** If a query matches nothing, all scores are
  nearly equal and the bound cannot separate them.
- **BM25 itself is still a scan.** Cost grows linearly with chunk count, from a much
  lower base. An inverted index would fix that and is not needed at 50,000 chunks.
