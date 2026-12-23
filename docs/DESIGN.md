# RepoMind design

Status: in progress. This file grows one section at a time as each piece of work
lands. Sections not yet written are absent rather than stubbed. Decisions are recorded
in [`docs/adr/`](adr/).

## Memory on the 512 MB deployment target

RepoMind serves one in-memory index from a single Render free-tier instance with
512 MB of RAM. Every chunk of the indexed repository is held in process memory, so the
largest upload the instance survives is set by bytes per chunk. The shipped defaults
are chosen to fit this target (ADR 0001).

### Measured peaks

Method: Docker with `--memory=512m --memory-swap=512m`, image built from the exact
tree under test. Zips are uploaded through `POST /api/upload-repo`, one search follows,
and the peak is read from cgroup v2 `memory.peak`. Where a configuration was close to
the limit it was run three times. Corpora: fastapi 0.115.0 (about 6.4k chunks), django
5.1 (about 41k), react v19.0.0.

| Code | Chunker + config | Uploads | Peak | Outcome |
| --- | --- | --- | --- | --- |
| Previous production, 4a0e708 | n/a | django | 389 MiB | survived |
| Previous production, 4a0e708 | n/a | fastapi, then django | 442 MiB | survived |
| Before chunk slimming | `ast` + `hybrid` (hashing) | fastapi | 217 MiB | survived |
| Before chunk slimming | `ast` + `hybrid` (hashing) | django | n/a | OOM-killed |
| Before chunk slimming | `ast` + `bm25_only` | django | 468–475 MiB (3 runs) | survived 3 of 3; one earlier run OOM-killed |
| Before chunk slimming | `ast` + `bm25_only` | fastapi, then django | 512, 512 MiB, OOM | OOM-killed 1 of 3 |
| Before chunk slimming | `legacy` + `bm25_only` | django | 392, 413 MiB | survived |
| Before chunk slimming | `legacy` + `bm25_only` | fastapi, then django | 443 MiB | survived |
| **After chunk slimming** | `ast` + `bm25_only` | django | **328–329 MiB** (3 runs) | survived |
| **After chunk slimming** | `ast` + `bm25_only` | fastapi, then django | **367–368 MiB** (3 runs) | survived |
| **After chunk slimming** | `ast` + `bm25_only` | fastapi, then react | **277 MiB** | survived |
| **After chunk slimming** | `legacy` + `bm25_only` | django | **326 MiB** | survived |
| **After chunk slimming** | `legacy` + `bm25_only` | fastapi, then django | **348 MiB** | survived |

Idle, the server sits at 43–46 MiB. Chunk slimming is described in ADR 0002: the
stored `embed_text` copy was removed, per-file `path_terms` are shared, and term
strings are interned. It changed none of the 1,032 per-query eval outcomes.

### Live amd64 reading: pending

Every figure in this section is from arm64 Docker. The amd64 figures from the live
Render instance are pending a reading from its memory graph.

The reference upload is flask 3.1.0 (787 KB zip, 1,638 chunks), sent to the live
instance at 21:03:54 UTC on 2026-12-24. Live returned 1,638 chunks, the same count as
locally, so tree-sitter was doing the chunking on amd64. On arm64 the same upload
peaks at 55 MiB, against an idle 43–44 MiB.

**Decision rule.** Compare Render's peak for the reference upload with 55 MiB. If the
ratio implies the worst measured sequence (367–370 MiB on fastapi then django) is
materially above 370 MiB on amd64, the `ast` default is reconsidered (ADR 0003;
rollback is `REPOMIND_CHUNKER=legacy`). Comparing a normal upload directly against
370 MiB would not test this, because 370 MiB is the worst case, not the normal one.

**CPU, not memory, may be the first limit on Render.** The reference upload took
6.3 s on Render against 0.3 s in local Docker, and a search 1.65 s against 0.08 s.
The Render times include network transfer from the client, so the slowdown is an upper
bound, not a measurement. If the slowdown held, a django-sized upload (about 10 s
locally) would run past the frontend's 180 s upload timeout. The server enforces no
timeout: `UPLOAD_TIMEOUT_SECONDS` in `main.py` is defined but never used. The
synchronous upload blocks the event loop for every user while it runs. That has not been tested,
deliberately: large uploads are not run against production.

### What these numbers do and do not show

- **arm64, not amd64.** All runs were on arm64 (Apple Silicon Docker). Render runs amd64
  through its native Python runtime, not this Dockerfile. Both are 64-bit CPython, so
  per-object sizes match, but allocator behaviour and native libraries differ. The
  claim is the margin, about 144 MiB under the limit on the worst sequence measured,
  not the exact MiB. Render's dashboard memory graph is the check on the real target.
- **Page cache is included.** `memory.peak` includes page cache from writing and
  extracting the zip. The kernel can reclaim it, which is why a run can sit at
  512 MiB and survive. A single run near the limit is therefore not evidence either
  way; the borderline rows were repeated.
- **django is the largest repo measured.** The ceiling for a larger repository is an
  extrapolation from these points, not a measurement.
- **Old and new index overlap during a re-upload.** The previous index stays alive until
  the new one is built, about 40 MiB on fastapi then django. Dropping it first would
  lower re-upload peaks. It was not needed for the margin above, so it is not done.
