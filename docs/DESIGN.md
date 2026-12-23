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
| **One index at a time** (ADR 0006) | `ast` + `bm25_only` | fastapi, then django | **310.5, 320.8 MiB** | survived |
| **One index at a time** (ADR 0006) | `ast` + `bm25_only` | django, then django | **313.5, 322.0 MiB** | survived |
| **One index at a time** (ADR 0006) | `ast` + `bm25_only` | react, fastapi, then django | **311.1 MiB** | survived |

Idle, the server sits at 43–46 MiB. Chunk slimming is described in ADR 0002: the
stored `embed_text` copy was removed, per-file `path_terms` are shared, and term
strings are interned. It changed none of the 1,032 per-query eval outcomes.

### The live instance (Render), as configured

Read from the Render dashboard on 2026-12-24:

| Setting | Value |
| --- | --- |
| Plan | Free: 512 MB memory, 0.15 CPU, spins down when idle |
| Runtime | Native Python 3.11.9 (from `.python-version`), not Docker |
| Region | Singapore |
| Root directory | `backend`. Commits that touch nothing under `backend/` do not deploy |
| Build command | `pip install -r requirements.txt` |
| Start command | `python3 run_backend.py` (uvicorn, `WEB_CONCURRENCY=1`, port 10000) |
| Health check path | `/api/health`, polled about every 5 s in the logs |
| Auto-deploy | On commit to `main` |

**Builds.** The build logs for 09cd0d8 (47.2 s) and 2d530be (23.9 s) contain no
"Building wheel" lines:

- numpy 2.4.6, tree_sitter 0.27.0 and the three grammars installed from manylinux x86_64
  wheels;
- the second build used pip's cache throughout.

The only warnings were pip's upgrade notice and uvicorn's "will not reload".
uvicorn's warning comes from `run_backend.py` passing `reload_dirs` with reload off.

**Unpinned dependencies.** `requirements.txt` is unpinned, so each uncached build takes
the newest releases. 09cd0d8 installed fastapi 0.168.4 and starlette 1.11.2.

### Decision: the app measures its own memory

Render's free plan records no memory or CPU metrics. The dashboard's Memory and CPU
panels are empty placeholders behind an upgrade prompt; the only real graph is
bandwidth, at one point per hour. So `/api/health` reports memory itself
(`backend/runtime_stats.py`, ADR 0005), from two sources:

- **Process:** resident set and peak resident set (`VmRSS`, `VmHWM`).
- **cgroup v2:** `memory.current`, `memory.peak` and `memory.max`. Render exposes these.
  They are the figures the Docker tests above measured, page cache included, so live and
  local readings compare directly.

This is a decision, not a stopgap. A platform graph samples on its own schedule and can
miss a short peak. `memory.peak` cannot miss it, the readings work on any host, and the
same numbers are visible from outside without dashboard access.

### Live amd64 memory, measured

Method: live `/api/health` read five times over a minute at idle, starting about one
minute after the 01042e3 deploy went live; then the flask reference zip uploaded at
21:54:02 UTC on 2026-12-24, with health read three times over the next 30 s. The arm64
figures are the same sequence in a 512 MB container, two runs. Live returned 1,638
chunks, the same as locally.

| Moment | Live amd64, cgroup | arm64, cgroup | Live amd64, RSS | arm64, RSS |
| --- | --- | --- | --- | --- |
| Idle | 54.4–54.9 MiB | 44.4–44.6 MiB | 65.0–65.3 MiB | 62.7 MiB |
| After the flask upload | 65.4–65.9 (peak 65.9) | 54.3–55.3 (peak 54.8–55.3) | 73.1–73.3 | 70.0–70.8 |
| Growth from the upload | +11.0 | +10.4 to +10.9 | +7.8 | +7.3 to +8.1 |

The index grows by the same amount on both architectures (ratio 1.04 on cgroup
figures). amd64 carries a fixed offset of about 10 MiB at idle. Part of that may be
reclaimable file cache from the deploy: the first reading after a deploy can include
it, as a fresh container did on arm64 (90 MiB, then 44 MiB). The idle figures held
steady for a minute, so they are not a transient spike. Peak RSS read 65.3 and then
65.0 MiB, which one process cannot do; a second instance was probably answering briefly
during the deploy switchover.

**Verdict on the 370 MiB worst case.** It does not hold exactly on amd64, but it holds
within the decision rule.

- **Projected worst case.** Taking fastapi then django (370 MiB on arm64, 326 MiB of it
  growth over idle) and applying the measured offset and growth ratio gives 380–394 MiB.
  That leaves 118–132 MiB under the 512 MiB limit, against 142 MiB on arm64.
- **Pessimistic bound.** Scaling every arm64 figure by the whole-figure ratio
  (65.9 / 55.05 = 1.20) gives 443 MiB, 69 MiB under the limit. That is level with the
  442 MiB bar ADR 0001 set for shipping `ast`.
- **Decision.** The `ast` default stays (ADR 0003). The headroom to quote for amd64 is
  about 120 MiB, not 144 MiB.

Two limits on this verdict:

- It extrapolates from an 11 MiB delta at 1.6k chunks to about 330 MiB at 41k chunks.
  The growth ratio is known to within a few percent, not exactly.
- Running the django sequence on the live instance would settle it. That was not done,
  deliberately: large uploads are not run against production.

**Update, upload limits (ADR 0006).** Two changes since this verdict move it in the
safe direction. The index is now dropped before a new one is built, which brought the
fastapi-then-django peak from 367–370 MiB to 310–321 MiB on arm64. A 50,000-chunk cap
makes the worst case a configured number: 364–381 MiB on arm64 and 387–404 MiB projected
for amd64, by scaling django's growth linearly to the cap. That is still an
extrapolation from django to the cap, but no longer to an unbounded upload.

**CPU, not memory, may be the first limit on Render.** The instance has 0.15 CPU. The
reference upload took 5.4–6.3 s on Render against 0.3 s in local Docker, and a search
1.36–1.65 s against 0.08 s. The Render times include network transfer, so the slowdown is an
upper bound. If it held, a django-sized upload (about 10 s locally) would run past the
frontend's 180 s upload timeout. That has not been tested, deliberately: large uploads
are not run against production. Since ADR 0006 the server stops at 150 s with a 504 and
reloads the sample repository, and indexing runs in a worker thread: during a django
upload in local Docker, `/api/health` answered in at most 0.10 s, down from 12.4 s.

### What these numbers do and do not show

- **arm64, not amd64.** All runs were on arm64 (Apple Silicon Docker). Render runs amd64
  through its native Python runtime, not this Dockerfile. Both are 64-bit CPython, so
  per-object sizes match, but allocator behaviour and native libraries differ. The
  claim is the margin, about 144 MiB under the limit on the worst sequence measured,
  not the exact MiB. The live figures on `/api/health` are the check on the real target; the free plan has no memory graph.
- **Page cache is included.** `memory.peak` includes page cache from writing and
  extracting the zip. The kernel can reclaim it, which is why a run can sit at
  512 MiB and survive. A single run near the limit is therefore not evidence either
  way; the borderline rows were repeated.
- **django is the largest repo measured.** The ceiling for a larger repository is an
  extrapolation from these points, not a measurement.
- **Old and new index no longer overlap.** Until ADR 0006 the previous index stayed
  alive until the new one was built. It is now dropped first, so the rows above that
  ADR include a second index during a re-upload and the rows after it do not.
