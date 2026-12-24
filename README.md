# RepoMind

[![CI](https://github.com/Anuj192006/RepoMind/actions/workflows/ci.yml/badge.svg)](https://github.com/Anuj192006/RepoMind/actions/workflows/ci.yml)

Search a codebase by describing what the code does. Ask "where is the session cookie signed"
and get the function, its file and its lines.

**Try it: [repo-mind-alpha.vercel.app](https://repo-mind-alpha.vercel.app).** Flask's source
is already loaded, so there is nothing to upload. The backend runs on a free server that
stops when idle, so the first visit can take up to a minute.

You can also upload a zip of your own repository. Only your browser can search it, and it is
deleted when the server restarts or needs the memory.

## How well it works

Measured on 86 questions about flask 3.0.3, requests 2.32.3 and express 4.19.2. A result
counts only if it is an accepted function in the right file.

| Configuration | Right answer in the top 5 (Hit@5) | In the top 10 (Hit@10) | MRR |
| --- | --- | --- | --- |
| **Live demo:** BM25 over tree-sitter chunks | **0.756** | **0.895** | **0.562** |
| Same, with the original regex chunker | 0.523 | 0.593 | 0.416 |
| Local only: BM25 + MiniLM embeddings | 0.860 | 0.872 | 0.649 |

The best configuration is not the live one. MiniLM needs torch, which used 476 MB by itself,
and the free server has 512 MB in total.

| | Measured | On |
| --- | --- | --- |
| Search, median | 211 ms, was 1,084 ms | Live server, flask, 24 searches, network included |
| Search, median | 2.7 ms, was 73–79 ms | Laptop, the 86 questions, search only |
| Indexing django 5.1 (41,284 chunks) | 8.4–8.8 s | Laptop |
| Uploading and indexing flask 3.0.3 (1,624 chunks) | 5.4–5.8 s | Live server |
| Peak memory with the upload budget kept full | 272 MiB | 512 MB container |
| Peak memory under archives built to waste it | 413 MiB | 512 MB container |

## How it works

```mermaid
flowchart LR
    Z["Zip upload"] --> C["Check limits,<br/>unpack"]
    C --> T["Cut into functions<br/>and classes<br/>(tree-sitter)"]
    T --> S["Visitor's index<br/>behind a token"]
    F["Flask 3.0.3<br/>prebuilt index"] --> D["Shared demo"]
    Q(["Question"]) --> R["BM25<br/>+ name, path and fuzzy match"]
    S --> R
    D --> R
    R --> O(["Functions,<br/>files, lines"])
    R -.-> E["MiniLM + rank fusion<br/>(local option)"] -.-> O
    R -.-> G["Groq reranking<br/>(your own key)"] -.-> O
```

- **Chunking.** Python, JavaScript and TypeScript are parsed, so a result is a whole
  function or class. This was worth 23 points of Hit@5 over regular expressions.
- **Ranking.** BM25 over code terms, with bonuses for matching names and paths. The costly
  fuzzy comparison runs only on chunks that could still reach the results.
- **Isolation.** An upload returns a random token, and only that token reaches it. Uploads
  share a fixed memory budget, and the least recently used ones are dropped first.
- **Limits.** Uploads are bounded in size, file count, memory and time, and checked before
  anything is unpacked.

The backend is one FastAPI process, the frontend is React on Vercel, and there is no
database. [docs/DESIGN.md](docs/DESIGN.md) has the capacity arithmetic, failure modes,
rejected alternatives and what would change at 10x and 100x.
[docs/adr](docs/adr) records each decision.

## Limitations

- **The live demo has no semantic search.** It matches words, not meaning, so a question that
  shares no words with the code will miss.
- **About one question in four has no accepted answer in the top five** on the live
  configuration. The test set is small, was written for this project, and covers only Python
  and JavaScript.
- **Uploads are temporary**, and one large upload can push out other visitors' uploads.
- **One upload is indexed at a time.** A second one is told to try again.
- **Large repositories may time out on the live server.** It has 0.15 CPU and stops at
  150 seconds. django fits in memory but has only been tried locally.
- **LLM reranking is unmeasured.** It works only with your own Groq key and is not part of
  the demo.
- **Go, Rust, Java and C** use regular expressions, which find fewer functions.

## Run it locally

Needs Python 3.11 and Node 22.

```bash
git clone https://github.com/Anuj192006/RepoMind.git
cd RepoMind
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
npm ci
npm run dev
```

Open http://localhost:5173. The backend is on port 8000, and no configuration is needed.

For the better local configuration, install the embeddings (about 2.5 GB, with torch):

```bash
pip install -r backend/requirements-embeddings.txt
REPOMIND_RETRIEVAL_CONFIG=hybrid REPOMIND_EMBEDDING_PROVIDER=local npm run dev
```

Or run the deployed configuration in one container, on http://localhost:8000:

```bash
docker build -t repomind .
docker run -p 8000:8000 repomind
```

Every setting is listed in [.env.example](.env.example).

## Tests and measurements

```bash
pip install -r backend/requirements-dev.txt
pytest                                    # 276 backend tests
ruff check .
npm test                                  # 9 frontend tests
npm run lint
```

CI runs all of these on every push, with both chunkers.

```bash
python eval/fetch_corpora.py                                     # once: the three repositories
python eval/run_eval.py --configs bm25_only                      # live configuration
python eval/run_eval.py --configs bm25_only --chunker legacy     # regex chunker
python eval/run_eval.py --configs hybrid --embedding-provider local
python benchmarks/memory_512mb.py                                # needs Docker
```

The eval prints Hit@k under the older name `Recall@k`.

## API

Routes are served with and without the `/api` prefix. Send the token from an upload as
`X-RepoMind-Session`. Without it, requests go to the demo.

| Route | Does |
| --- | --- |
| `POST /api/search` | `{"query": "...", "groqApiKey": "optional"}` returns ranked results |
| `POST /api/upload-repo` | Indexes a zip and returns its token |
| `GET /api/repo` | Describes the repository in use |
| `DELETE /api/repo` | Deletes your upload |
| `GET /api/tree`, `GET /api/file-content?path=` | Files of the repository in use |
| `GET /api/health` | Status, retrieval in use, memory |

Incremental indexing of a local git checkout (`/api/index-jobs`) is off unless
`REPOMIND_ENABLE_INDEX_JOBS=1`, because it lets the caller choose which directory is read.
