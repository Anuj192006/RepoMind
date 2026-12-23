# RepoMind

Natural-language code search over any repository: ask "where is the session cookie signed" and get the function, not a list of files.

<!-- DEMO GIF GOES HERE.
     Record a ~15s capture — upload a zip, run two or three natural-language
     queries, click a result to open it in the editor pane — save it to
     docs/demo.gif, then replace this whole comment block with:
         ![RepoMind demo](docs/demo.gif)
-->

> **▶ Demo GIF pending** — drop a screen capture at `docs/demo.gif` and swap in the image tag at the top of this file.

---

## What it does

Point RepoMind at a repository — upload a `.zip` or index a local git checkout — and search it in plain English. It chunks code at function and class boundaries with tree-sitter, ranks chunks with BM25, can fuse that with a ranking from local embeddings using Reciprocal Rank Fusion, and can rerank the top candidates with an LLM on Groq.

**The live demo runs BM25 over tree-sitter chunks, without embeddings or the LLM reranker.** The sections below say which configuration produced each number and where it runs.

**Retrieval quality is measured, not asserted.** `eval/` holds 86 labelled queries over three real repositories pinned to exact commit SHAs, and every number below is reproducible with one command.

## Retrieval quality

86 natural-language queries over flask 3.0.3, requests v2.32.3 and express 4.19.2. Each query lists the files and symbols that answer it; 44 of the 86 accept more than one. A result counts as a hit only when **both its file and its symbol** are on that list, so landing in the correct file with the wrong function earns nothing. Hit@k is the fraction of queries with at least one hit in the top k results. The harness prints this column as `Recall@k`, but it measures whether any answer appears, not what fraction of the answers do.

| Configuration | Where it runs | Hit@5 | Hit@10 | MRR |
| --- | --- | --- | --- | --- |
| `bm25_only`, `ast` chunker | **Shipped default and live demo** (Render free tier, 512 MB) | 0.756 | 0.895 | 0.562 |
| `bm25_only`, `legacy` chunker | Opt-in fallback, `REPOMIND_CHUNKER=legacy` | 0.523 | 0.593 | 0.416 |
| `hybrid`, `ast` chunker, hashing vectors | Only with an explicit `REPOMIND_EMBEDDING_PROVIDER=hashing` | 0.721 | 0.802 | 0.528 |
| `hybrid`, `ast` chunker, MiniLM vectors | Local only, never deployed | 0.860 | 0.872 | 0.649 |
| `hybrid_rerank` | Needs a Groq API key | not measured | | |

Reproduce, after `python eval/fetch_corpora.py`:

```bash
python eval/run_eval.py --configs bm25_only hybrid --embedding-provider hashing   # rows 1 and 3
python eval/run_eval.py --configs bm25_only --chunker legacy      # row 2
python eval/run_eval.py --embedding-provider local                # row 4, needs requirements-embeddings.txt
```

**Why the live demo has no embeddings.** The defaults are the best measured configuration that fits a 512 MB instance, not the best overall. MiniLM needs torch, which with the model loaded peaked at 476 MB on its own (measured on macOS), before any index is in memory. The tree-sitter chunker fits: in a 512 MB container it peaks at 368 MiB on fastapi then django (40k chunks), see [DESIGN.md](docs/DESIGN.md#memory-on-the-512-mb-deployment-target). The decisions are [ADR 0001](docs/adr/0001-shipped-defaults-fit-512mb.md), [0002](docs/adr/0002-tree-sitter-chunker-behind-a-flag.md) and [0003](docs/adr/0003-ship-the-tree-sitter-chunker.md). For local work, opt in with `REPOMIND_RETRIEVAL_CONFIG=hybrid` and `REPOMIND_EMBEDDING_PROVIDER=local` in `.env`.

**Hybrid without MiniLM is worse than turning vectors off** (0.721 vs 0.756 Hit@5). The hashing provider is a bag-of-tokens projection, not a semantic model, and fusing its ranking with BM25's makes BM25's worse. So if `hybrid` is configured and `sentence-transformers` is not installed, the server serves `bm25_only` and `/api/health` reports `degraded` with a warning saying why ([ADR 0004](docs/adr/0004-auto-never-serves-hashing-vectors.md)). The hashing provider is used only when set explicitly, as the tests and eval harness do.

### What moved the numbers

The ablation below isolates the two changes that mattered. `legacy` is the original regex + brace-matching chunker; `ast` is the tree-sitter chunker with context headers. The `vector_only` and hybrid rows use MiniLM embeddings, run locally.

| Config | Chunker | Hit@5 | Hit@10 | MRR |
| --- | --- | --- | --- | --- |
| `bm25_only` | legacy | 0.523 | 0.593 | 0.416 |
| `bm25_only` | **ast** | **0.756** | **0.895** | **0.562** |
| `vector_only` | legacy | 0.581 | 0.674 | 0.422 |
| `vector_only` | **ast** | **0.709** | **0.837** | **0.585** |
| `hybrid_weighted` | legacy | 0.628 | 0.686 | 0.445 |
| `hybrid_weighted` | **ast** | **0.826** | 0.884 | 0.638 |
| `hybrid` (RRF) | legacy | 0.628 | 0.709 | 0.453 |
| `hybrid` (RRF) | **ast** | **0.860** | 0.872 | **0.649** |

Reproduce: `python eval/run_eval.py --ablation --embedding-provider local`

**AST chunking is worth ~+23 points of Hit@5** (0.523 → 0.756 on BM25 alone). The regex chunker only recognised declarations that start a line, so it never saw `exports.compileETag = function(){}`, `res.status = function status(){}` or `Route.prototype.dispatch = ...` — most of Express's public API was reachable only as a whole-file fallback chunk.

**With MiniLM vectors, RRF is worth ~+3 points of Hit@5 over weighted addition** (0.826 → 0.860) and a little MRR, at a small cost in Hit@10. The old scorer summed an unbounded BM25 score with a bounded cosine similarity, so whichever retriever happened to produce bigger numbers dominated. RRF fuses ranks, which is scale-free.

### Index timings

flask 3.0.3 (1624 chunks), one-file commit, MiniLM embeddings on a local machine, model load excluded:

| | Time | Detail |
| --- | --- | --- |
| Cold index | 8830 ms | 625 ms walk + chunk, 8205 ms embed 1624 chunks |
| Warm re-index | **171 ms** | 17 ms `git diff`, 154 ms apply — 1 chunk embedded, 1624 vectors reused |

**51.7x faster** than rebuilding. Chunks are content-addressed, so an untouched function inside a modified file is never re-embedded.

## Architecture

```mermaid
flowchart TB
    subgraph ingest["Ingest"]
        Z["ZIP upload"] --> W
        G["git checkout<br/>(+ commit SHA)"] --> W
        W["Walk repo<br/>skip vendor / binary / generated"]
    end

    W --> CH

    subgraph chunking["Chunking"]
        CH{"Language?"}
        CH -->|"py / js / ts"| TS["tree-sitter<br/>function + class boundaries"]
        CH -->|"go / rust / c / java"| RX["regex + brace matching"]
        CH -->|"unparseable"| FB["whole-file fallback"]
        TS --> HDR["Prepend context header<br/>path · class · signature · imports"]
        RX --> HDR
        FB --> HDR
        HDR --> SPL["Split oversized spans<br/>header repeated per part"]
    end

    SPL --> DOC["Chunk documents<br/>content_hash = sha256(header + body)"]

    DOC --> BM["BM25 index<br/>term freqs, doc lengths"]
    DOC --> EMB["Embeddings<br/>sentence-transformers or hashing<br/>disk cache keyed by content hash"]

    Q(["Natural-language query"]) --> LEX["BM25 + symbol/path overlap + fuzzy"]
    Q --> VEC["Cosine similarity"]
    BM --> LEX
    EMB --> VEC

    LEX --> RRF["Reciprocal Rank Fusion<br/>k = 60"]
    VEC --> RRF
    RRF --> RR["Groq LLM rerank<br/>(optional, needs API key)"]
    RR --> OUT(["Ranked results<br/>file · symbol · lines · code"])

    subgraph incr["Incremental update"]
        D["git diff -M old..new"] --> P["Changed paths only"]
        P --> RE["Re-chunk + re-embed<br/>only new content hashes"]
        RE --> DOC
    end
```

### Backend modules

| Module | Responsibility |
| --- | --- |
| `main.py` | FastAPI app, endpoints, Groq reranking, the one active index |
| `indexer.py` | Repo walking, file filtering, chunker dispatch |
| `chunking.py` | tree-sitter chunking + context headers + oversize splitting |
| `legacy_chunking.py` | Original regex extractors (other languages, and the eval baseline) |
| `documents.py` | Chunk-document construction, content addressing |
| `search_index.py` | BM25 + vector scoring, named retrieval configs, incremental deltas |
| `fusion.py` | Reciprocal Rank Fusion (and the legacy weighted sum, for comparison) |
| `embeddings.py` | Pluggable embedding providers + disk cache |
| `git_index.py` | `git diff` → changeset → path-scoped re-index |
| `jobs.py` | Async index queue: persisted, resumable, idempotent |

## Setup

Verified end to end from a clean clone on macOS (Python 3.11.17, Node 22.23).

### 1. Clone and create a virtualenv

```bash
git clone https://github.com/<you>/RepoMind.git
cd RepoMind
python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
```

### 2. Install dependencies

```bash
pip install -r backend/requirements.txt
npm install
```

That gives you lexical search plus the numpy-only hashing embedding provider — everything runs, no model download.

### 3. (Optional) Real semantic embeddings

```bash
pip install -r backend/requirements-embeddings.txt
```

This installs `sentence-transformers` (and torch, ~2.5 GB). It is deliberately **not** in `requirements.txt` so the Docker image and Vercel build stay small. Groq has no embeddings endpoint, so vectors are computed locally. Without it, RepoMind falls back to the hashing provider automatically — hybrid search still works, it just retrieves less well.

The model (`all-MiniLM-L6-v2`, ~90 MB) downloads on first use and takes ~13 s to load.

### 4. Run

```bash
npm run dev
```

Frontend on http://localhost:5173, backend on http://127.0.0.1:8000, with Vite proxying `/api` to the backend. The sample fixtures in `backend/fixtures/` are indexed at startup, so you can search immediately.

> **Note:** `npm run dev` invokes `python3`. Run it with the virtualenv activated, or set `REPOMIND_PYTHON=.venv/bin/python`.

### 5. Add a Groq API key (optional)

Paste a [Groq](https://console.groq.com/keys) key into the UI to enable LLM reranking. It is stored only in your browser's `localStorage`, never committed, and sent only with AI search requests. Without it you get fused local results and a message saying so.

## Tests

```bash
pip install -r backend/requirements-dev.txt
python -m pytest
```

132 tests covering the chunker (assignment forms, context headers, oversize splitting), RRF (formula, scale invariance, determinism), incremental re-index idempotency, the job queue, and the HTTP endpoints.

## Eval harness

```bash
python eval/fetch_corpora.py          # depth-1 clone of 3 repos at pinned SHAs
python eval/validate_labels.py        # fails if a labelled path/symbol is missing
python eval/run_eval.py               # the four standard configs
python eval/run_eval.py --ablation    # the chunker x fusion matrix
python eval/run_eval.py --repos flask --verbose   # one repo, print misses
```

Results land in `eval/results/` as JSON and markdown. Embeddings are cached on disk by content hash, so a second run does no model work. Seeds are fixed and every ranking tie-breaks on chunk id, so reruns are identical.

Ground truth lives in `eval/ground_truth.json`. Labels marked `"confidence": "low"` or `"medium"` are ones where several answers are defensible — review those before trusting a per-query result.

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /api/search` | `{query, groqApiKey?}` → ranked results |
| `POST /api/upload-repo` | Upload and index a `.zip` |
| `GET /api/tree` | File tree of the indexed repo |
| `GET /api/file-content?path=` | File contents (confined to the indexed root) |
| `GET /api/reset` | Reload the sample fixtures |
| `GET /api/health` | Index state, served retrieval config, chunker grammars, vector status, and `warnings` when the served config differs from the configured one |
| `POST /api/index-jobs` | `{repoPath?, targetSha?, baseSha?, mode?, force?}` → job id |
| `GET /api/index-jobs/{id}` | Poll job status and progress |
| `GET /api/index-jobs` | Recent jobs |

The three index-jobs routes return 404 unless `REPOMIND_ENABLE_INDEX_JOBS=1`. They let the caller choose which directory becomes the indexed root, which `file-content` then reads from, so they are for local use only.

Index jobs are idempotent: the job id is a hash of (repo, target SHA, base SHA, chunker), so a retried `POST` returns the existing job rather than applying an update twice.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `REPOMIND_RETRIEVAL_CONFIG` | `bm25_only` | `bm25_only`, `vector_only`, `hybrid`, `hybrid_weighted`, `hybrid_rerank` |
| `REPOMIND_CHUNKER` | `ast` | `ast` (tree-sitter) or `legacy` (regex); anything else fails at startup |
| `REPOMIND_EMBEDDING_PROVIDER` | `auto` | `auto` (MiniLM if installed, otherwise no vectors), `local`, `hashing` |
| `REPOMIND_EMBED_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Any sentence-transformers model |
| `REPOMIND_EMBED_CACHE` | `.cache/embeddings` | Vector cache location |
| `REPOMIND_STATE_DIR` | `.repomind_index` | Job records |
| `REPOMIND_ENABLE_INDEX_JOBS` | off | Enables `/api/index-jobs` (local use only) |
| `REPOMIND_ALLOWED_INDEX_ROOTS` | — | Extra directories `repoPath` may point at |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Groq model used for reranking |
| `CORS_ALLOW_ORIGINS` | `*` | Comma-separated origins |

The retrieval and chunker defaults are the configuration that fits in 512 MB, not the best-scoring one; see [ADR 0001](docs/adr/0001-shipped-defaults-fit-512mb.md).

## Docker

```bash
docker build -t repomind .
docker run -p 8000:8000 repomind
```

The image builds the frontend, installs the core backend requirements and serves both from port 8000. It does **not** include `sentence-transformers`, and with no `-e` flags it runs the shipped default, `bm25_only` with the `ast` chunker. Adding `requirements-embeddings.txt` to the image gives real embeddings, but torch will not fit in a 512 MB free-tier instance.

## Known limitations

- **Single in-memory index.** One repository at a time, held in process memory, lost on restart. Jobs persist; the index does not.
- **Uploads are bounded and held open.** A zip may be at most 30 MiB, 150 MiB extracted and 50,000 chunks, and indexing stops at 150 s (ADR 0006). Only one repository is indexed at a time; a second upload gets a 409. Indexing runs in a worker thread so other requests are served, but the upload request stays open until it finishes. On the live instance's 0.15 CPU, a django-sized repository may hit the 150 s limit.
- **Lexical scoring is O(chunks) per query in Python.** ~140 ms p50 on a 1600-chunk repo, and it grows linearly. The fuzzy `SequenceMatcher` pass is the bulk of it.
- **Renames cost a full re-embed** of the renamed file, because the file path is part of the embedded context header.
- **`hybrid_rerank` is unmeasured.** It needs a Groq API key; the eval harness marks the row rather than reporting hybrid's numbers under a reranked label.
- Startup/shutdown still use the deprecated `@app.on_event` hooks.

## Stack

React 19, Vite, Tailwind, Framer Motion, Monaco Editor · FastAPI, tree-sitter, numpy, sentence-transformers (optional) · Groq for LLM reranking.
