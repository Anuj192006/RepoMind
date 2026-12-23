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

### Live amd64 memory: pending, and how it will be read

**Render's free plan records no memory or CPU metrics.** The dashboard's Memory and CPU
panels are empty placeholders behind an upgrade prompt. The only real graph is
bandwidth, at one point per hour. A dashboard reading of the 21:03:54 UTC flask upload
is therefore impossible, not merely invisible.

`/api/health` therefore reports memory itself (`backend/runtime_stats.py`), from two
sources:

- **Process:** resident set and peak resident set (`VmRSS`, `VmHWM`), always available
  on Linux.
- **cgroup v2:** `memory.current`, `memory.peak` and `memory.max`, if the host exposes
  them. These are the figures the Docker tests above measured, page cache included.

arm64 reference values, the shipped default in a 512 MB container (two runs each, and
the cgroup peak matches Docker's own counter to within 1 MiB):

| Moment | Process RSS / peak RSS | cgroup current / peak |
| --- | --- | --- |
| Idle after startup | 62.7 / 62.7 MiB | 44.4–44.6 MiB |
| After the flask reference upload (1,638 chunks) | 70.0–70.8 / 70.6–70.8 MiB | 54.3–55.3 / 54.8–55.3 MiB |

Process RSS reads higher than the cgroup figure at idle because it counts shared library
pages that the cgroup does not charge as anonymous memory. The first container started
from a freshly built image also showed about 30 MiB more cgroup memory (90 MiB idle),
from page cache charged while reading the Python files for the first time. Live
readings taken just after a deploy may include the same reclaimable cache.

**Decision rule.** Read live `/api/health` at idle, upload the flask reference zip,
read it again, and compare with the table above. Use peak RSS if the cgroup files are
hidden. If the amd64/arm64 ratio implies the worst measured sequence (367–370 MiB
cgroup peak on fastapi then django) is materially above 370 MiB, the `ast` default is
reconsidered (ADR 0003; rollback is `REPOMIND_CHUNKER=legacy`). Comparing a normal
upload directly against 370 MiB would not test this, because 370 MiB is the worst case,
not the normal one.

**CPU, not memory, may be the first limit on Render.** The instance has 0.15 CPU. The
reference upload took 6.3 s on Render against 0.3 s in local Docker, and a search
1.65 s against 0.08 s. The Render times include network transfer, so the slowdown is an
upper bound. If it held, a django-sized upload (about 10 s locally) would run past the
frontend's 180 s upload timeout. That has not been tested, deliberately: large uploads
are not run against production. The server enforces no timeout of its own
(`UPLOAD_TIMEOUT_SECONDS` in `main.py` is never used), and the synchronous upload blocks
the event loop for every user while it runs.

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
- **Old and new index overlap during a re-upload.** The previous index stays alive until
  the new one is built, about 40 MiB on fastapi then django. Dropping it first would
  lower re-upload peaks. It was not needed for the margin above, so it is not done.
