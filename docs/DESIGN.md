# RepoMind design

How RepoMind works, what it was measured to do, and where it stops working. Decisions
and their alternatives are in [`docs/adr/`](adr/). Every number here was measured on
2026-12-24 unless it is marked as an estimate.

1. [Problem and scope](#1-problem-and-scope)
2. [Requirements](#2-requirements)
3. [Capacity](#3-capacity)
4. [Architecture](#4-architecture)
5. [Request lifecycles](#5-request-lifecycles)
6. [Data model](#6-data-model)
7. [Concurrency and tenancy](#7-concurrency-and-tenancy)
8. [Failure modes](#8-failure-modes)
9. [Retrieval quality and the limits of the eval](#9-retrieval-quality-and-the-limits-of-the-eval)
10. [LLM reranking is opt-in](#10-llm-reranking-is-opt-in)
11. [Memory on the 512 MB deployment target](#11-memory-on-the-512-mb-deployment-target)
12. [Rejected alternatives](#12-rejected-alternatives)
13. [Scaling to 10x and 100x](#13-scaling-to-10x-and-100x)

## 1. Problem and scope

Someone new to a codebase knows what they are looking for but not what it is called.
`grep` needs the name. RepoMind takes "where is the session cookie signed" and returns the
function, with its file and lines.

**In scope:** one repository at a time per visitor, uploaded as a zip; ranked functions,
classes and files; a public demo at no cost.

**Out of scope:** answering questions in prose, searching across repositories, accounts,
keeping uploads, and editing code.

**The constraint that shapes the design** is that the project may never cost anything. The
backend is one Render free instance: 512 MB of memory, 0.15 CPU, no disk that survives a
restart, stopped when idle. No paid API or database, and no GPU.

## 2. Requirements

| Requirement | Target | Measured |
| --- | --- | --- |
| The answer is in the first five results | Hit@5 ≥ 0.75 on the live configuration | 0.756 |
| A first-time visitor can search without uploading | Yes | Flask 3.0.3 is loaded at startup |
| Search feels instant once the server is awake | < 300 ms, network included | 211 ms median, 562 ms worst of 24, from India to Singapore |
| Largest repository accepted | django 5.1: 41,284 chunks | Fits in 512 MB. Not tried on the live instance |
| Memory stays under the limit whatever is uploaded | < 512 MB | 413 MiB peak RSS under hostile uploads |
| Visitors cannot see each other's code | Always | Tested in CI and with two clients on the live server |
| Other requests are served while a repository is indexed | Health check < 1 s | ≤ 0.10 s in Docker, ≤ 0.8 s live |
| Cost | 0 | 0 |

**Not met: the first visit after idle.** Render stops the instance, and starting it took
63 s when measured. No code here can remove that.

## 3. Capacity

**Memory, which sets how much can be loaded.** A chunk takes 3.1 to 3.3 KiB of Python heap
on flask, react and django.

```
idle server with the demo loaded                      72 MiB RSS (measured)
budget for visitors          50,000 × 3.5 KiB   =    171 MiB (the most it can hold)
freed memory Python keeps for reuse, and one build  ~ 30–170 MiB (measured peaks minus the above)
                                                     --------
peak RSS, budget kept full of real repositories      272 MiB (measured)
peak RSS, archives built to waste memory             413 MiB (measured)
limit                                                512 MiB
```

50,000 units is one django, or about 30 flasks. The cap of 20 repositories bites first for
small ones. It is there for the disk, where each may hold up to 150 MiB of files.

**CPU, which sets how fast.** Search scores every chunk, so time grows with repository size.

| | flask, 1,624 chunks | django, 41,284 chunks |
| --- | --- | --- |
| Search, laptop, median | 2.3–2.9 ms | 45–51 ms |
| Search, live, above the health-check round trip | 18–27 ms | not measured |
| Index, laptop | 0.26–0.28 s | 8.4–8.8 s |
| Index, 512 MB Docker | 0.4 s | 12 s |
| Upload and index, live | 5.4–5.8 s | not measured |

- **Searches per second.** At about 25 ms each, one instance can serve roughly 40 flask
  searches a second (estimate). That is far more than a demo gets.
- **Indexing is the bottleneck.** Flask takes the live server about 20 times longer than the
  laptop, network included. At that ratio django would need about 170 s and hit the 150 s limit
  (estimate). Uploads that size are deliberately not tried on production.

## 4. Architecture

```mermaid
flowchart LR
    B["Browser<br/>React, on Vercel"] -->|"HTTPS + X-RepoMind-Session"| MW

    subgraph S["FastAPI, one process on Render"]
        MW["Middleware<br/>request ID, CORS, 30 MiB body limit"] --> R["Routes"]
        R --> RS["RepoService<br/>one build at a time"]
        RS --> D["Demo repository<br/>flask 3.0.3, read-only"]
        RS --> ST["RepoStore<br/>token → repository<br/>LRU, 50,000-unit budget"]
        RS --> IX["Indexer<br/>unpack → tree-sitter → chunks"]
        IX --> ST
        R --> SE["SearchIndex<br/>BM25 + symbol, path, fuzzy"]
        D --> SE
        ST --> SE
        SE -.->|"only if configured, local"| V["MiniLM vectors<br/>+ rank fusion"]
        R -.->|"only with the visitor's key"| G["Groq"]
    end
```

One service and no database. The pieces that would normally be separate are modules:

| Module | Job |
| --- | --- |
| `main.py` | Builds the app and serves the frontend in Docker |
| `routes.py`, `schemas.py` | HTTP: validation, status codes, response shapes |
| `repo_service.py` | Loads the demo, runs builds, decides which retrieval is served |
| `repos.py` | Who has which repository; the memory budget |
| `uploads.py`, `safe_paths.py` | Upload limits, safe unpacking, path confinement |
| `indexer.py`, `chunking.py`, `legacy_chunking.py`, `documents.py` | Files to chunks |
| `search_index.py`, `fusion.py`, `embeddings.py` | Ranking |
| `groq_client.py` | Optional reranking |
| `request_log.py`, `runtime_stats.py`, `allocator.py` | Logs, memory readings, heap settings |
| `index_jobs.py`, `jobs.py`, `git_index.py` | Incremental indexing of a local checkout; off by default |

## 5. Request lifecycles

**First visit.** The page loads from Vercel and calls `/health`, which wakes the backend.
The workspace asks for `/repo` and `/tree` without a token and gets the demo.

**Search.**

1. The token picks the repository: none means the demo, an unknown one means 410.
2. In a worker thread, every chunk gets a BM25 score plus bonuses for matching words in the
   symbol name and path.
3. A fuzzy comparison runs only on chunks that could still reach the top 25. Its largest
   possible bonus is known from string lengths, so the rest can be skipped without changing
   the result ([ADR 0007](adr/0007-bound-the-fuzzy-pass.md)). The median query compares
   about 35 chunks instead of all of them.
4. If the visitor supplied a Groq key, the model reorders the candidates. If that fails, the
   results stay as they were and the response says why.

**Upload.**

1. Middleware refuses a body over 30 MiB before it is parsed.
2. If another build is running, the answer is 409.
3. The zip's directory is checked (entries, total size, paths) before anything is extracted.
4. Files are chunked one at a time. After each, the repository's cost is updated and least
   recently used repositories are unloaded if it needs the room.
5. The finished repository is stored under a token, and the token is returned. If any step
   fails, the files are deleted, the partial index is released, and the visitor's earlier
   upload is kept unless its room was already needed.

**Logs.** Each request writes one JSON line with its ID, status, duration and the time spent
in each stage. The ID is also in the `X-Request-ID` response header. Queries, tokens and
keys are never logged.

## 6. Data model

There is no database. Everything below lives in the process.

| Object | Contents | Lifetime |
| --- | --- | --- |
| Chunk | Path, symbol, line range, text (≤ 32,000 characters), term counts, content hash | Its repository's |
| `SearchIndex` | Chunks, document frequencies, average length, optional vectors | Its repository's |
| `Repo` | Name, extracted files on disk, `SearchIndex`, budget charge | Until unloaded or restart |
| `RepoStore` | Token → `Repo`, in order of last use | The process's |

- **A chunk is a function or class**, cut by tree-sitter for Python, JavaScript and
  TypeScript and by regular expressions for other languages. Files with neither become one
  chunk. Each carries a header naming its file, class and signature.
- **A chunk's ID** is its path, lines and symbol. Ties in ranking break on it, so results
  are the same on every run.
- **The content hash** covers header and text. It is the key for cached embeddings, so an
  unchanged function in a changed file is not embedded again.

## 7. Concurrency and tenancy

- **One process, one event loop.** Searches and uploads run in worker threads, so slow work
  does not block other requests. Python runs one of them at a time.
- **One build at a time**, guarded by a lock that refuses instead of queueing. Two builds
  would add their memory together and halve an already small CPU share.
- **A repository is never modified once stored.** It is built aside, then added in one step.
  A search holds a reference to the repository it started with, so unloading it midway is
  safe.
- **Tenancy is the token.** It is 256 random bits, issued by the server only. No route lists
  tokens, and `/health` reports only counts.

What this does not protect against: someone who has a visitor's token, and the operator. The
page tells visitors that only their browser can search the upload. It is not a place for
secrets.

## 8. Failure modes

| What happens | What the visitor sees | How it is contained |
| --- | --- | --- |
| Instance was idle and stopped | A wait of up to about a minute | Not avoidable on the free plan. The landing page starts the wake-up |
| Restart or deploy | 410, then the demo with an explanation | Uploads are temporary by design |
| Upload unloaded for someone else | The same | Least recently used goes first |
| Zip too big, a zip bomb, or paths outside the root | 413 or 400 with the reason | Checked before extraction |
| Repository over the memory budget | 413 | Stops at the file that crosses it and releases the partial index |
| Indexing takes over 150 s | 504 | Checked between files, so one slow file can overrun it |
| Two uploads at once | 409, "try again in a moment" | Build lock |
| Groq is slow, refuses, or returns nonsense | Local results and a note | 45 s timeout; answers are matched to real candidates |
| MiniLM configured but not installed | Lexical results; `/health` says `degraded` | [ADR 0004](adr/0004-auto-never-serves-hashing-vectors.md) |
| Demo index fails to load | 503 until something is uploaded | Logged, and shown in `/health` |
| Unexpected error | 500 with a request ID, no internals | Details go to the log |
| Out of memory | All uploads lost, restart | The budget exists to prevent this |

## 9. Retrieval quality and the limits of the eval

86 questions about flask 3.0.3 (28), requests 2.32.3 (30) and express 4.19.2 (28), at pinned
commits. A result counts only if both its file and its symbol are on the question's list of
accepted answers.

| Configuration | Hit@5 | Hit@10 | MRR |
| --- | --- | --- | --- |
| **BM25, tree-sitter chunks (live)** | **0.756** | **0.895** | **0.562** |
| BM25, regex chunks | 0.523 | 0.593 | 0.416 |
| BM25 + hashing vectors | 0.721 | 0.802 | 0.528 |
| BM25 + MiniLM vectors (local only) | 0.860 | 0.872 | 0.649 |

- **Chunking mattered most.** Cutting at real function boundaries gave +23 points of Hit@5,
  because the regex chunker missed most of express's API.
- **Better embeddings help the top of the list, not its reach.** MiniLM adds 10 points at 5
  and loses 2 at 10. It needs torch, which used 476 MB by itself, so it cannot be deployed
  here.

How far to trust these numbers:

- **It is small.** With 86 questions, one question is 1.2 points. Differences of two or
  three points are not evidence.
- **The questions were written for this project, with the code in view.** Real visitors
  phrase things less helpfully.
- **The answer lists are incomplete.** 44 of 86 questions accept several answers, but nobody
  checked every result, so a correct result can be scored as a miss. A separately labelled
  multi-answer subset was considered and **not done**.
- **Hit@k asks whether any answer appears**, not how many do. The harness's column is called
  `Recall@k` for historical reasons and means the same thing.
- **There is no held-out set.** The chunker was developed against these repositories.
- **Python and JavaScript only.** Nothing here measures Go, Rust, Java or C.

## 10. LLM reranking is opt-in

**Conclusion: reranking is off unless a visitor pastes their own Groq key, and it is not part
of the demo.** Three reasons:

1. **The free quota cannot serve a public page.** Groq's free tier allows 8,000 tokens a
   minute for `openai/gpt-oss-20b`. The original prompt sent 25 candidates at up to 1,800
   characters each, about 15,700 tokens on fastapi, so a free key would be refused every
   time. The prompt is now capped at 16,000 characters, about 4,000 to 5,000 tokens. That
   allows roughly one rerank a minute, for all visitors together if they shared a key.
2. **Its benefit has not been measured.** The harness supports `hybrid_rerank`, but it has
   not been run, so there is no number to justify it. Nor has the effect of the shorter
   prompt been measured.
3. **It sends the visitor's code to a third party.** That should be their choice.

The key stays in the browser, is sent only with that visitor's searches, and is never stored
or logged by the server. To change this conclusion: run the harness on a 20 to 25 question
subset, which fits the free daily quota, and compare Hit@5 and MRR on the same questions.

## 11. Memory on the 512 MB deployment target

### Peaks in a 512 MB container

`python benchmarks/memory_512mb.py` reproduces the current rows: Docker with 512 MB and no
swap, repositories uploaded through the API. "Container" is cgroup `memory.peak`, which
includes page cache that the kernel can reclaim. It can touch 512 without harm. RSS is what
gets a process killed.

| Version | Uploads | Container | RSS |
| --- | --- | --- | --- |
| Old production, 4a0e708 | fastapi, then django | 442 MiB | |
| Tree-sitter chunks, before slimming | fastapi, then django | 512, 512 MiB, **killed** | |
| After slimming ([ADR 0002](adr/0002-tree-sitter-chunker-behind-a-flag.md)) | fastapi, then django | 367–370 MiB | |
| One index at a time ([ADR 0006](adr/0006-upload-and-indexing-limits.md)) | fastapi, then django | 310–321 MiB | |
| **Now** ([ADR 0008](adr/0008-per-visitor-repositories.md)) | none | 58.8 MiB | 72.4 MiB |
| **Now** | django | 254.7 MiB | 219.5 MiB |
| **Now** | 11 uploads, budget kept full | 423.7 MiB | 271.6 MiB |
| **Now** | hostile archives and real ones | 512.0 MiB | 412.8 MiB |
| **Now** | refused uploads back to back, then more | 512.0 MiB | 396.5 MiB |

The "now" rows hold several visitors' repositories. Earlier versions held one.

What moved the numbers:

- **Slimming:** stopped storing a second copy of every chunk's text, shared path terms
  between chunks of a file, interned term strings.
- **Dropping the old index before building the new one.** Under ADR 0008 the budget does the
  same job.
- **Capping a chunk's text.** 141 django functions sat on one minified line and each stored
  the whole line.
- **Releasing a refused upload's partial index.** It used to survive until garbage
  collection, and three refusals in a row got the server killed.
- **One heap instead of one per thread,** trimmed after a repository is dropped.

### On the live instance

Render's free plan has no memory graph, so `/api/health` reports the process's and the
container's memory ([ADR 0005](adr/0005-the-app-measures-its-own-memory.md)).

| | Container | RSS |
| --- | --- | --- |
| Live, demo loaded, after three flask uploads | 81.1 MiB, peak 82.8 | 82.0 MiB |
| Docker on arm64, idle | 58.8 MiB peak | 72.4 MiB peak |

An earlier comparison uploaded the same repository to both. The index grew by the same
amount (ratio 1.04), and the live server had a fixed 10 MiB on top. Applying that to the
worst case above gives about 430 to 440 MiB. That is an estimate from a small upload, not a
measurement: large uploads are deliberately not tried on production.

### Live configuration

| Setting | Value |
| --- | --- |
| Plan | Free, Singapore: 512 MB, 0.15 CPU |
| Runtime | Python 3.11.9, native (not the Dockerfile) |
| Root directory | `backend`. Commits that do not touch it do not deploy |
| Build, start | `pip install -r requirements.txt`, `python3 run_backend.py` |
| Health check | `/api/health` |

All settings that affect behaviour have their defaults in code, so nothing in a dashboard
has to match the repository. Dependencies are pinned, transitive ones included.

## 12. Rejected alternatives

| Alternative | Why not |
| --- | --- |
| A vector database | 50,000 chunks fit in memory, and brute force over them takes milliseconds. It would add a service and solve nothing |
| MiniLM on the live server | torch alone uses 476 MB |
| Hashing vectors on the live server | Measured worse than no vectors: 0.721 against 0.756 |
| Fuzzy matching on a fixed top N of BM25 | N is a guess that can drop a correct result. The bound gives the same speed with identical results |
| An inverted index | Search takes 2.7 ms on flask and about 50 on django. Worth it at larger sizes, see below |
| Queueing uploads | A visitor would wait behind strangers without knowing. A 409 is honest, and a queue needs a progress UI |
| Refusing uploads when memory is full | The first visitors of the day would block everyone after them |
| Accounts | Nothing is kept, so there is nothing to log in to |
| SQLite for uploads | Render's free disk is wiped on restart, so it would persist nothing |
| Indexing the demo at startup | 6.7 s at 0.15 CPU, against 0.29 s to load a prebuilt index |
| Several worker processes | Each needs its own memory and would not know the others' tokens |

## 13. Scaling to 10x and 100x

Everything in this section is an estimate. Take 1x as a handful of simultaneous visitors with
repositories up to django's size.

**10x: about 50 simultaneous visitors.** Search CPU is still fine. Two things break:

- *Memory.* The budget holds one large repository, so visitors keep unloading each other.
  First fix: a 2 GB instance and a larger budget, a settings change. Second: hold chunk
  text on disk, since search needs only the terms.
- *Builds.* One at a time at 0.15 CPU means frequent 409s. Move builds to a separate worker
  process with a real queue and a progress endpoint. This is when "one service" stops being
  the simple choice.

**100x: hundreds of visitors, or repositories of a million chunks.** The in-process design
is replaced:

- *State leaves the process.* Built indexes go to object storage keyed by content hash, and
  the token-to-index mapping to Postgres or Redis. Any instance can then serve any visitor,
  and the same public repository is built once instead of per visitor.
- *Search stops scanning.* A full scan of a million chunks would take over a second. An
  inverted index reads only the chunks that contain a query term. tantivy or Postgres
  full-text search would replace the hand-written BM25.
- *Embeddings become affordable.* A small model on its own worker would bring the measured
  +10 points of Hit@5. A vector index is worth adding only then.

**What carries over:** the chunker, the content hashes, the eval harness, and the API, where
the token already hides which repository is meant and where it lives.
