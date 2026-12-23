# ADR 0002: Ship the tree-sitter chunker behind a flag, with the regex chunker as fallback

- Status: accepted
- Date: 2026-12-24

## Context

RepoMind has two chunkers:

- `legacy` uses regexes and brace matching. It only recognises declarations that start
  a line. It misses `exports.compileETag = function(){}`, `res.status = function
  status(){}` and `Route.prototype.dispatch = ...`, so most of Express's public API
  was reachable only through a whole-file fallback chunk.
- `ast` uses tree-sitter grammars for Python, JavaScript and TypeScript. It chunks at
  function and class boundaries and prepends a context header (path, enclosing class,
  relevant imports). Files in other languages, and files the grammar cannot parse, fall
  through to `legacy` per file.

On the 86-query eval set (requests, flask, express), `ast` is worth +23 points of hit@5
with BM25 alone: 0.523 to 0.756, with MRR 0.416 to 0.562.

It cost memory. On a 512 MB instance, the deployment target (ADR 0001), the memory
cost was the difference between surviving a large upload and being OOM-killed. A
per-field measurement on django 5.1 (41k chunks) found that `ast` chunk dicts retained
about 76 MiB more than `legacy`:

| Field | `legacy` | `ast` | Cause |
| --- | --- | --- | --- |
| `embed_text` | 0 MiB (same object as `content`) | 54.1 MiB | header + body, a second copy of every body |
| `term_freqs` | 68.4 MiB | 78.2 MiB | full body term counts instead of 50 identifiers |
| `context_header` | 0 MiB | 8.8 MiB | the header itself |
| `path_terms` | 31.2 MiB | 31.8 MiB | a new set per chunk, identical for every chunk of a file |

Both chunkers also stored every term as a fresh string per chunk. The same token
(`self`, `request`, `django`) was held tens of thousands of times.

## Decision

1. The tree-sitter chunker stays behind `REPOMIND_CHUNKER`, and `legacy` remains
   available. If a grammar is missing or a parse fails, `ast` falls back to `legacy`
   per file. Unknown flag values fail at startup (ADR 0001).
2. Chunk dicts are slimmed without changing what retrieval sees:
   - `embed_text` is no longer stored. `documents.embed_text_of(chunk)` derives it from
     `context_header` and `content`. `content_hash` still addresses exactly that text,
     so incremental re-indexing and the on-disk vector cache keep working.
   - `path_terms` is a `frozenset` built once per file and shared by all its chunks. It
     comes from a bounded `lru_cache(256)`; chunks of a file are made back to back,
     and an unbounded cache would keep every path ever indexed alive.
   - Term strings in `term_freqs`, `path_terms` and `symbol_terms` are interned, so
     each distinct term is stored once per process.

Tests in `backend/tests/test_chunking.py::TestChunkMemory` pin this layout.

## Consequences

**Retrieval is unchanged.** All 1,032 per-query outcomes (rank, top path, top symbol,
candidate count) are identical before and after, across the configs run
(bm25_only/vector_only/hybrid with hashing vectors, bm25_only with `legacy`, and the full
8-row ablation with MiniLM).

**Memory.** Docker, `--memory=512m --memory-swap=512m`, cgroup v2 `memory.peak`, the
server receiving real zip uploads through `POST /api/upload-repo`:

| Configuration | Upload sequence | Before | After |
| --- | --- | --- | --- |
| `legacy` + `bm25_only` | django | 392, 413 MiB | 326 MiB |
| `legacy` + `bm25_only` | fastapi, then django | 443 MiB | 348 MiB |
| `ast` + `bm25_only` | django | 468, 469, 475 MiB; one earlier run OOM-killed | 328, 328, 329 MiB |
| `ast` + `bm25_only` | fastapi, then django | 512, 512 MiB, then OOM-killed | 367, 368, 368 MiB |
| `ast` + `bm25_only` | fastapi, then react | 361 MiB | 277 MiB |

Previous production (4a0e708) peaked at 389 MiB on django and 442 MiB on fastapi then
django.

The bare-process RSS on macOS, with no server, shows the same shift. For django,
`ast` went from 343 to 198 MiB and `legacy` from 271 to 200 MiB.

**Measurement caveats:**

- **arm64, not amd64.** These ran on arm64 (Apple Silicon Docker). Render runs amd64 through its native Python runtime, not this Dockerfile. Both are 64-bit CPython, so object sizes should match, but allocator and library builds differ. The margin (about 144 MiB under the limit on the worst measured sequence) is the claim, not the exact MiB.
- **Page cache is included.** `memory.peak` counts page cache from writing and extracting the upload. That is why a run near the limit can sit at 512 MiB without being killed, and why single runs near the limit are not reliable evidence.
- **Old and new index overlap.** The upload path still holds the previous index while the new one builds, which costs about 40 MiB on fastapi then django. It is not changed here, because the margin no longer needs it.

**Default flip.** ADR 0001's condition for making `ast` the shipped default was "a peak
at or below 442 MiB on fastapi then django". It is now met at 368 MiB. Flipping the
default is a separate change with its own record.
