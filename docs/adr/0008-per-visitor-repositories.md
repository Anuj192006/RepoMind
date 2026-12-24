# ADR 0008: One repository per visitor, within a fixed memory budget

- Status: accepted. Replaces the shared index of ADR 0006; its limits still apply
- Date: 2026-12-24

## Context

The server held one index. An upload replaced what every visitor saw, `GET /api/reset`
let anyone discard it, and a visitor who uploaded private code showed it to everyone. A
first-time visitor saw seven toy files and had to upload something to learn anything.

## Decision

**A shared demo.** Flask 3.0.3 (1,624 chunks) is searchable on first load. It is
read-only and never unloaded. Its index is built ahead of time and shipped as a 459 KB
gzip file: at 0.15 CPU, loading it takes 0.29 s and building it takes 6.7 s. A test
rebuilds it and compares, so it cannot go stale unnoticed.

**A token per upload.** An upload returns a random 256-bit token. The browser keeps it and
sends it as `X-RepoMind-Session`.

- No header: the demo.
- A token the server knows: that visitor's repository.
- Any other token: 410. Answering with the demo would show results from a repository the
  visitor did not ask about. The page then loads the demo and says why.
- A token chosen by the client is never adopted, so nobody can plant one on someone else.

There are no accounts. Whoever holds the token has access, and losing it loses only a
temporary upload.

**A memory budget.** All uploads together may hold 50,000 units, and at most 20
repositories. When an upload needs room, the least recently used repositories are
unloaded, the uploader's own previous one first. A repository is charged the larger of:

- its number of chunks;
- its estimated size divided by 3.5 KiB. flask, react and django average 3.1 to 3.3 KiB
  per chunk, so they are charged by count. fastapi, mostly long Markdown files, averages
  5.8 KiB, so its 6,391 chunks cost 10,461.

Counting chunks alone, as ADR 0006 did, is not enough. Python stores text containing an
emoji at four bytes per character, so 20 JSON files made 20 chunks and 108 MiB.

**Bounded chunks.** Stored chunk text stops at 32,000 characters. Search reads at most the
first 400 terms and the preview reads the file. In django, 141 functions on one minified
line each stored a copy of that 142,155-character line. No eval result changed.

**`/api/reset` is gone.** A visitor can only unload their own upload (`DELETE /api/repo`).

## Two memory faults found while testing this

A 512 MB container was given uploads built to use as much memory as possible.

1. **A refused upload stayed in memory.** The exception's traceback referred to the
   partial index, up to a full budget of it, until Python's garbage collector ran. The
   third refused upload in a row got the server OOM-killed. The build's frames are now
   cleared when it fails. A test covers it.
2. **Freed memory did not go back to the system.** glibc gives each worker thread its own
   heap. The same archive uploaded repeatedly moved the process between 270 and 375 MiB
   while the store held a constant amount. The server now uses one heap with fixed
   thresholds and trims it after dropping a repository, which takes 3 to 7 ms
   (`backend/allocator.py`).

## Consequences

Measured with `benchmarks/memory_512mb.py` (arm64 Docker, 512 MB, no swap). RSS excludes
page cache. The container's own peak includes it, and touches 512 MiB without harm because
the kernel reclaims cache first.

| Scenario | Peak RSS | Peak, with page cache | Killed |
|---|---|---|---|
| Idle, demo loaded | 72.4 MiB | 58.8 MiB | no |
| django | 219.5 MiB | 254.7 MiB | no |
| 11 uploads that keep the budget full | 271.6 MiB | 423.7 MiB | no |
| Archives built to use memory, mixed with real ones | 412.8 MiB | 512.0 MiB | no |
| Refused uploads back to back, then more | 396.5 MiB | 512.0 MiB | no |

- **A large upload evicts others.** django takes 41,284 of 50,000, so it unloads most other
  visitors. They get a 410 and can upload again. On 512 MB the choice is that or refusing
  django.
- **One build at a time**, as in ADR 0006. A second concurrent upload gets a 409.
- **A restart loses uploads.** They live in memory and on an ephemeral disk. Render stops
  an idle free instance, so this is normal operation, not an edge case.
- **The first visit after idle still waits.** Starting a stopped free instance can take up
  to a minute. The prebuilt demo removes the indexing part of that wait, not the platform's
  part. The landing page calls `/api/health` as it opens, so the wait starts earlier.
- **One process only.** The store is in that process's memory. A second worker or instance
  would not know the first one's tokens. DESIGN.md covers what would change.
