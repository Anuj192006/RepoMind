# ADR 0006: Upload and indexing limits; indexing off the event loop

- Status: accepted. The single shared index and the chunk cap are replaced by ADR 0008
- Date: 2026-12-24

## Context

Before this change, one request could hurt every visitor of the live instance (512 MB,
0.15 CPU, one uvicorn process, one index shared by all visitors):

- **Memory.** Nothing bounded the upload or what it expanded to. A 497 KB zip that
  expands to 500 MB was accepted and extracted. The memory worst case (DESIGN.md) was an
  extrapolation to "whatever the largest repository someone uploads", not a number.
- **Availability.** Upload, extraction and indexing ran on the event loop. During a
  django upload in local Docker, `/api/health` took 12.4 s to answer. Two uploads at
  once interleaved on the one shared index.
- **Time.** No timeout was enforced on the server. `UPLOAD_TIMEOUT_SECONDS` in
  `main.py` was defined and never used. The only limit was the frontend's 180 s, after
  which the browser gave up and the server kept working.
- **Stale results.** A re-upload deleted the previous upload's files first, but kept
  serving its index until the new one was built.

## Decision

Limits, in `backend/uploads.py` and `backend/main.py`:

| Limit | Value | Enforced | Answer |
|---|---|---|---|
| Request body | 30 MiB (+64 KiB multipart overhead) | ASGI middleware, before FastAPI parses the body | 413 |
| Zip entries | 20,000 | central directory, before extracting anything | 413 |
| Declared uncompressed total | 150 MiB (entries that would be extracted) | central directory, before extracting anything | 413 |
| Single file | 1.5 MB | skipped, not extracted (same cap the indexer already had) | — |
| Chunks | 50,000 | after each file while chunking | 413 |
| Indexing time | 150 s from the start of the upload | before each file while chunking | 504 |
| Concurrent indexing | one at a time | non-blocking lock | 409 |

Why these values:

- django 5.1, the largest repository measured, is a 15 MB zip with 10,049 entries,
  57 MB extracted and 41,284 chunks. Every limit admits it with room to spare.
- 150 s is below the frontend's 180 s, so the user gets the server's message rather
  than a browser timeout.
- The chunk cap is what bounds memory: index size grows with chunk count. With the cap,
  the worst case is a configured number instead of an extrapolation (see Consequences).

Behaviour around the limits:

- Upload handling runs in a worker thread (`run_in_threadpool`), and so does search,
  so the event loop keeps answering while a repository is indexed.
- The current index is dropped before the previous upload's files are deleted, and
  searches answer "A repository is being indexed" until the new index is swapped in.
  The swap is a single name rebind, so a concurrent search sees no index or the new
  one, never a partial one.
- Any failure removes the upload's files and reloads the sample repository, as before.
  Messages for unexpected errors stay generic; details go to the server log.
- The frontend shows a refused upload (any HTTP status) as "Upload rejected" with the
  server's message. Previously every upload error was shown as "Backend Offline".

## Consequences

Measured in local Docker (arm64, `--memory=512m --memory-swap=512m`), a fresh container
per sequence:

| Check | Before | After |
|---|---|---|
| `/api/health` latency during a django upload | 12.4 s | max 0.10 s, median 0.01 s (48 polls) |
| Peak, fastapi then django | 370 MiB | 310.5, 320.8 MiB |
| Peak, django then django | not measured | 313.5, 322.0 MiB |
| Peak, react, fastapi, django | not measured | 311.1 MiB |
| 168 MB-declared zip of 120 small entries (174 KB on disk) | extracted | 413 in 0.03 s, peak 52 MiB |
| zip with one 1 GiB entry | extracted | entry skipped, rest indexed |
| 40 MB body | accepted | 413 before the body is read |
| second upload during an upload | interleaved | 409 |

The peak drop comes from holding one index at a time instead of two.

**Configured worst case.** At the chunk cap, scaling the django growth over idle
(264–278 MiB at 41,284 chunks, idle 44.5–46.9 MiB) linearly to 50,000 chunks gives
364–381 MiB on arm64. Applying the amd64 idle (54.7 MiB) and growth ratio (1.04) from
DESIGN.md gives 387–404 MiB, 108–125 MiB under the limit. Two caveats:

- This assumes memory per chunk is like django's. Repositories with unusually long
  chunks would use more per chunk.
- Page cache from extracting up to 150 MiB counts in the cgroup figure. The kernel can
  reclaim it, so it does not by itself cause an OOM kill.

Limits of this design:

- **The deadline is cooperative.** It is checked between files, and threads cannot be
  cancelled, so one slow file can overrun it. The 1.5 MB file cap bounds that. Saving
  and extracting are not checked against the deadline, but both are bounded by the size
  limits.
- **Render may hit the timeout on large repositories.** Render's 0.15 CPU ran the
  reference upload about 20 times slower than local Docker (an upper bound, since it
  includes network time). At that ratio django, 10 s locally, would take about 200 s
  and get a 504. That is the intended failure: a clear message and the sample repo back,
  instead of a browser timeout with the server still working. It has not been tested
  on production, deliberately.
- **The lock is per process.** The server runs one uvicorn process (`run_backend.py`).
  More workers would each have their own lock and their own index; that would need a
  different design, not a bigger lock.
- **The index is still shared by all visitors.** An upload replaces what everyone
  sees. Per-visitor indexes are the next item.
