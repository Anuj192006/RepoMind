"""RepoMind backend: HTTP layer.

Retrieval itself lives in the modules beside this one:

``indexer``       walks a repo and produces chunk documents
``chunking``      tree-sitter chunking (python/js/ts) with context headers
``search_index``  BM25 + vector scoring and the named retrieval configs
``fusion``        Reciprocal Rank Fusion
``git_index``     incremental, content-addressed re-indexing against a commit SHA
``jobs``          the async index queue behind /api/index-jobs

This module owns the FastAPI app, the Groq reranking call, and the single active
:class:`SearchIndex` that serves requests.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import httpx
from fastapi import Depends, FastAPI, HTTPException, UploadFile, File as FastAPIFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from git_index import (
    ChangeSet,
    GitError,
    IncrementalIndexer,
    commit_exists,
    diff_changeset,
    full_index,
    is_git_repo,
    resolve_sha,
)
from chunking import grammar_status
from embeddings import sentence_transformers_available
from indexer import (
    MAX_FILE_SIZE_BYTES,
    IndexingTimedOut,
    IndexTooLarge,
    build_index,
    is_ignored_directory,
    should_index_file,
)
from jobs import JOB_STATE_DIR_NAME, IndexJob, IndexJobQueue, make_job_id
from runtime_stats import memory_snapshot
from safe_paths import PathEscapesRoot, is_regular_file, resolve_inside
from uploads import (
    ArchiveRejected,
    ArchiveTooLarge,
    UploadBodyLimit,
    UploadLimits,
    UploadTooLarge,
    extract_zip,
    save_upload,
)
from search_index import SearchIndex, get_config
from text_utils import get_language

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

if load_dotenv is not None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")


class SearchQuery(BaseModel):
    query: str
    groqApiKey: Optional[str] = None


class SearchResult(BaseModel):
    id: str
    file_name: str
    path: str
    symbol_name: Optional[str] = None
    symbol_kind: str
    start_line: int
    end_line: int
    score: float
    # Model-reported, for AI results only. None for local results: a BM25 score is
    # not a probability, and the old relative mapping pinned the top result at 0.72.
    confidence: Optional[float] = None
    local_score: float
    explanation: str
    preview: str
    code: str
    language: str
    source: str


class SearchResponse(BaseModel):
    results: List[SearchResult]
    message: Optional[str] = None
    top_score: float = 0.0
    used_ai: bool = False
    ai_error: Optional[str] = None


def coerce_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_allowed_origins() -> List[str]:
    raw_value = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
    if not raw_value:
        return ["*"]
    return [origin.strip() for origin in raw_value.split(",") if origin.strip()]




app = FastAPI(title="RepoMind Backend")
allow_origins = parse_allowed_origins()
# Registered before CORS so CORS stays the outermost layer. The early 413 for a declared
# Content-Length is sent by this middleware itself; outside CORS it would carry no CORS
# headers and the cross-origin frontend would see a network error instead.
app.add_middleware(
    UploadBodyLimit,
    paths={"/api/upload-repo", "/upload-repo"},
    max_bytes=lambda: UPLOAD_LIMITS.max_zip_bytes,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
DEFAULT_FIXTURES_PATH = BACKEND_DIR / "fixtures"
FRONTEND_DIST_DIR = PROJECT_ROOT / "dist"
GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
# Groq shut llama-3.1-8b-instant down for free and developer tiers on 2026-08-16 and
# names openai/gpt-oss-20b as its replacement.
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
GROQ_MODEL = os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL)
LOCAL_CANDIDATE_LIMIT = 25
FINAL_RESULT_LIMIT = 8
# Upload and indexing limits (docs/adr/0006-upload-and-indexing-limits.md).
UPLOAD_LIMITS = UploadLimits()
# django (41k chunks) peaks at 310-322 MiB in 512 MB Docker; scaled to 50k chunks that
# is 387-404 MiB projected on Render. The cap makes the worst case a configured number.
MAX_INDEX_CHUNKS = 50_000
# Below the frontend's 180 s upload timeout, so the server answers before the client
# gives up. Checked between files while chunking.
INDEX_TIMEOUT_SECONDS = 150
# One indexing job at a time: the index is shared, and two concurrent builds would
# double peak memory on a 512 MB instance.
INDEX_LOCK = threading.Lock()
logger = logging.getLogger("repomind")
GROQ_TIMEOUT_SECONDS = 45
MAX_GROQ_CHUNK_CHARS = 1800

# The shipped defaults are the best configuration that fits the deployment target,
# Render's 512 MB free tier (docs/adr/0001, 0002, 0003):
# - ast fits since chunk slimming: ~368 MiB peak on fastapi then django in 512 MB;
# - vectors stay off: without sentence-transformers, "hybrid" fuses hashing vectors
#   and scores below bm25_only (hit@5 0.721 vs 0.756), and torch does not fit.
# Local work opts in: REPOMIND_RETRIEVAL_CONFIG=hybrid, REPOMIND_EMBEDDING_PROVIDER=local.
SHIPPED_RETRIEVAL_CONFIG = "bm25_only"
SHIPPED_CHUNKER = "ast"
CHUNKERS = ("ast", "legacy")


def retrieval_settings(env: Mapping[str, str] = os.environ) -> tuple[str, str]:
    """(retrieval config name, chunker) from the environment; unknown values fail."""
    config_name = env.get("REPOMIND_RETRIEVAL_CONFIG", "").strip() or SHIPPED_RETRIEVAL_CONFIG
    chunker = env.get("REPOMIND_CHUNKER", "").strip() or SHIPPED_CHUNKER
    if chunker not in CHUNKERS:
        raise ValueError(f"REPOMIND_CHUNKER must be one of {CHUNKERS}, got {chunker!r}")
    get_config(config_name)  # raises KeyError naming the known configs
    return config_name, chunker


RETRIEVAL_CONFIG_NAME, CHUNKER = retrieval_settings()
EMBEDDING_PROVIDER = os.getenv("REPOMIND_EMBEDDING_PROVIDER", "auto")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# The one index that serves requests, plus the state the UI polls.
ACTIVE_INDEX = SearchIndex()
active_temp_dir: Optional[Path] = None
retrieval_config = get_config(RETRIEVAL_CONFIG_NAME, chunker=CHUNKER)
vector_status = {"enabled": retrieval_config.use_vector, "provider": None, "error": None}

index_state = {
    "status": "idle",
    "message": "Waiting to index a repository.",
    "repo_path": str(DEFAULT_FIXTURES_PATH),
    "commit_sha": None,
    "started_at": None,
    "completed_at": None,
    "chunk_count": 0,
}


def active_repo_path() -> Path:
    return ACTIVE_INDEX.repo_path or DEFAULT_FIXTURES_PATH


def update_index_state(
    status: str,
    *,
    message: Optional[str] = None,
    repo_path: Optional[Path] = None,
    chunk_count: Optional[int] = None,
    commit_sha: Optional[str] = None,
) -> None:
    index_state["status"] = status
    if message is not None:
        index_state["message"] = message
    if repo_path is not None:
        index_state["repo_path"] = str(repo_path)
    if chunk_count is not None:
        index_state["chunk_count"] = chunk_count
    if commit_sha is not None:
        index_state["commit_sha"] = commit_sha

    if status == "indexing":
        index_state["started_at"] = utc_now_iso()
        index_state["completed_at"] = None
    elif status in {"ready", "error"}:
        index_state["completed_at"] = utc_now_iso()


def cleanup_temp_repo() -> None:
    global active_temp_dir

    if active_temp_dir and active_temp_dir.exists():
        shutil.rmtree(active_temp_dir, ignore_errors=True)
    active_temp_dir = None


def vectors_unavailable_reason(provider_kind: str) -> Optional[str]:
    """Why vector retrieval must not be served with this provider setting, or None.

    `auto` used to fall back to the hashing provider when sentence-transformers was
    missing. Hybrid over hashing vectors scores below bm25_only (hit@5 0.721 vs 0.756),
    so serving it would be worse than turning vectors off. An explicit `hashing` is
    still allowed: whoever sets it has chosen it (tests and the eval harness do).
    """
    if provider_kind == "auto" and not sentence_transformers_available():
        return (
            "sentence-transformers is not installed; the hashing fallback scores below "
            "bm25_only, so vectors are off (pip install -r backend/requirements-embeddings.txt)"
        )
    return None


def prepare_vectors(index: SearchIndex) -> None:
    """Embed the index up front so the first query is not the one that pays for it.

    A failure here is never fatal: the search path degrades to lexical-only and the
    reason is surfaced on /api/health.
    """
    if not retrieval_config.use_vector:
        return
    reason = vectors_unavailable_reason(EMBEDDING_PROVIDER)
    if reason is not None:
        vector_status.update({"enabled": False, "provider": None, "error": reason})
        print(f"Vector retrieval off, serving {effective_config().name}: {reason}")
        return
    try:
        from embeddings import CachedEmbedder

        index.set_embedder(CachedEmbedder(EMBEDDING_PROVIDER))
        started = time.perf_counter()
        index.ensure_vectors()
        vector_status.update(
            {
                "enabled": True,
                "provider": index.embedder.name,
                "error": None,
                "embed_seconds": round(time.perf_counter() - started, 2),
            }
        )
    except Exception as exc:  # pragma: no cover - depends on optional deps
        vector_status.update({"enabled": False, "provider": None, "error": str(exc)})
        print(f"Vector retrieval unavailable, falling back to lexical only: {exc}")


def effective_config():
    """The retrieval config actually usable right now."""
    if retrieval_config.use_vector and not vector_status.get("enabled"):
        return get_config("bm25_only", chunker=retrieval_config.chunker)
    return retrieval_config


def unload_active_index(message: str, *, repo_path: Optional[Path] = None) -> None:
    """Stop serving the current index; searches get an "indexing" message meanwhile.

    Called before an upload deletes the previous upload's files, so no search returns
    results that can no longer be opened, and again before a build. Holding the old
    index until the new one was ready also cost about 40 MiB at peak on fastapi then
    django.
    """
    global ACTIVE_INDEX

    update_index_state("indexing", message=message, repo_path=repo_path, chunk_count=0)
    ACTIVE_INDEX = SearchIndex()


def index_repository(
    path: Path,
    *,
    reason: str = "manual",
    commit_sha: Optional[str] = None,
    max_chunks: Optional[int] = None,
    deadline: Optional[float] = None,
) -> None:
    """Build a fresh index for ``path`` and make it the active one.

    The previous index is dropped first rather than kept until the new one is ready
    (see ``unload_active_index``). The new index is swapped in by rebinding one name,
    so a search running in another thread sees either no index or the new one, never
    a half-built one.
    """
    global ACTIVE_INDEX

    path = Path(path)
    unload_active_index(f"Parsing and indexing {path.name}...", repo_path=path)

    try:
        new_index = build_index(
            path, chunker=CHUNKER, commit_sha=commit_sha, max_chunks=max_chunks, deadline=deadline
        )
        prepare_vectors(new_index)
    except (IndexTooLarge, IndexingTimedOut) as exc:
        update_index_state("error", message=str(exc), repo_path=path)
        raise
    except Exception:
        # Exception text can carry server paths; /api/health is public.
        update_index_state("error", message="Failed to index repository.", repo_path=path)
        raise

    ACTIVE_INDEX = new_index
    update_index_state(
        "ready",
        message=f"Indexed {len(new_index)} chunks.",
        repo_path=path,
        chunk_count=len(new_index),
        commit_sha=commit_sha,
    )

    print(
        f"Indexed {len(ACTIVE_INDEX)} chunks from {path} "
        f"using {effective_config().describe()} ({reason})"
    )


def get_local_candidates(query: str, limit: int = LOCAL_CANDIDATE_LIMIT) -> List[Dict]:
    return ACTIVE_INDEX.retrieve(query, effective_config(), limit=limit)


def local_reason(query: str, chunk: Dict) -> str:
    from search_index import build_query_terms

    query_terms = {term for term, _ in build_query_terms(query)}
    symbol_overlap = query_terms & chunk["symbol_terms"]
    path_overlap = query_terms & chunk["path_terms"]

    if symbol_overlap:
        return f"Local match from symbol overlap: {', '.join(sorted(symbol_overlap))}."
    if path_overlap:
        return f"Local match from file path overlap: {', '.join(sorted(path_overlap))}."
    if chunk.get("vector_score", 0.0) > 0:
        return f"Semantic match (cosine {chunk['vector_score']:.2f}) before AI reranking."
    return "Closest local code match before AI reranking."


def build_repo_tree(path: Path, base_path: Path) -> List[dict]:
    tree = []

    try:
        items = sorted(path.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
        for item in items:
            if item.is_dir() and is_ignored_directory(item.name):
                continue
            if item.is_file() and not should_index_file(item):
                continue

            rel_path = item.relative_to(base_path).as_posix()

            if item.is_dir():
                children = build_repo_tree(item, base_path)
                if children:
                    tree.append(
                        {
                            "id": rel_path,
                            "name": item.name,
                            "type": "folder",
                            "children": children,
                        }
                    )
            else:
                tree.append({"id": rel_path, "name": item.name, "type": "file"})
    except Exception as exc:
        print(f"Error building tree for {path}: {exc}")

    return tree


def build_candidate_payload(candidates: List[Dict]) -> List[Dict]:
    payload = []
    for chunk in candidates:
        payload.append(
            {
                "filePath": chunk["path"],
                "symbolName": chunk.get("symbol_name") or "",
                "symbolKind": chunk["symbol_kind"],
                "startLine": chunk["start_line"],
                "endLine": chunk["end_line"],
                "language": chunk["language"],
                "preview": chunk["preview"],
                "code": chunk["content"][:MAX_GROQ_CHUNK_CHARS],
                "localScore": round(chunk["local_score"], 4),
            }
        )
    return payload


@dataclass
class GroqRankResult:
    results: List[SearchResult]
    ai_error: Optional[str] = None


def clamp_confidence(value: object) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        numeric = 0.0
    return max(0.0, min(1.0, numeric))


def find_candidate_match(ai_item: Dict, candidates: List[Dict]) -> Optional[Dict]:
    file_path = str(ai_item.get("filePath", "")).strip()
    symbol_name = str(ai_item.get("symbolName", "")).strip()
    start_line = coerce_int(ai_item.get("startLine", 0))
    end_line = coerce_int(ai_item.get("endLine", 0))

    exact_matches = [
        chunk
        for chunk in candidates
        if chunk["path"] == file_path
        and chunk["start_line"] == start_line
        and chunk["end_line"] == end_line
        and (chunk.get("symbol_name") or "") == symbol_name
    ]
    if exact_matches:
        return exact_matches[0]

    relaxed_matches = [
        chunk
        for chunk in candidates
        if chunk["path"] == file_path
        and chunk["start_line"] == start_line
        and chunk["end_line"] == end_line
    ]
    if relaxed_matches:
        return relaxed_matches[0]

    if file_path and symbol_name:
        for chunk in candidates:
            if chunk["path"] == file_path and (chunk.get("symbol_name") or "") == symbol_name:
                return chunk

    return None


def parse_groq_json_content(content: object) -> Optional[Dict]:
    if not isinstance(content, str):
        return None

    normalized = content.strip()
    if normalized.startswith("```"):
        normalized = re.sub(r"^```(?:json)?\s*", "", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\s*```$", "", normalized)

    for candidate in (normalized, normalized[normalized.find("{") : normalized.rfind("}") + 1]):
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed

    return None


async def rerank_with_groq(query: str, groq_api_key: str, candidates: List[Dict]) -> GroqRankResult:
    system_prompt = (
        "You are an AI code search reranker. "
        "Pick only from the provided candidate code chunks. "
        "Return strict JSON only, no markdown, no prose. "
        "Use this exact schema: "
        "{\"results\":[{\"filePath\":\"\",\"symbolName\":\"\",\"startLine\":0,\"endLine\":0,\"confidence\":0,\"reason\":\"\"}]}. "
        "Each result must copy exact filePath, symbolName, startLine, and endLine values from the candidates. "
        "Return at most 8 results ordered best to worst. "
        "Confidence must be a number between 0 and 1. "
        "Reason must be short and concrete."
    )

    user_payload = {
        "query": query,
        "task": "Choose the code chunks that best answer the user's natural-language codebase question.",
        "candidates": build_candidate_payload(candidates),
    }

    request_payload = {
        "model": GROQ_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload)},
        ],
    }

    headers = {
        "Authorization": f"Bearer {groq_api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=GROQ_TIMEOUT_SECONDS) as client:
            response = await client.post(
                GROQ_CHAT_COMPLETIONS_URL,
                headers=headers,
                json=request_payload,
            )
    except httpx.TimeoutException:
        return GroqRankResult(results=[], ai_error="Groq timed out. Showing local search results.")
    except httpx.HTTPError:
        return GroqRankResult(results=[], ai_error="Groq request failed. Showing local search results.")

    if response.status_code in {401, 403}:
        return GroqRankResult(
            results=[],
            ai_error="Please add a valid Groq API key to enable AI search. Showing local search results.",
        )
    if response.status_code == 429:
        return GroqRankResult(results=[], ai_error="Groq rate limit reached. Showing local search results.")
    if response.status_code >= 400:
        return GroqRankResult(results=[], ai_error="Groq could not rerank this query. Showing local search results.")

    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        return GroqRankResult(results=[], ai_error="Groq returned an invalid response. Showing local search results.")

    parsed = parse_groq_json_content(content)
    if not parsed:
        return GroqRankResult(results=[], ai_error="Groq returned malformed JSON. Showing local search results.")

    ai_results = parsed.get("results")
    if not isinstance(ai_results, list):
        return GroqRankResult(results=[], ai_error="Groq returned malformed JSON. Showing local search results.")

    reranked_results: List[SearchResult] = []
    seen_ids = set()

    for item in ai_results[:FINAL_RESULT_LIMIT]:
        if not isinstance(item, dict):
            continue

        matched_chunk = find_candidate_match(item, candidates)
        if not matched_chunk or matched_chunk["id"] in seen_ids:
            continue

        seen_ids.add(matched_chunk["id"])
        confidence = clamp_confidence(item.get("confidence"))
        reason = str(item.get("reason", "")).strip() or "AI selected this chunk as a relevant semantic match."
        reranked_results.append(
            SearchResult(
                id=matched_chunk["id"],
                file_name=matched_chunk["file_name"],
                path=matched_chunk["path"],
                symbol_name=matched_chunk.get("symbol_name"),
                symbol_kind=matched_chunk["symbol_kind"],
                start_line=matched_chunk["start_line"],
                end_line=matched_chunk["end_line"],
                score=confidence,
                confidence=confidence,
                local_score=matched_chunk["local_score"],
                explanation=reason,
                preview=matched_chunk["preview"],
                code=matched_chunk["content"],
                language=matched_chunk["language"],
                source="groq",
            )
        )

    if not reranked_results:
        return GroqRankResult(results=[], ai_error="Groq could not confidently map results back to code. Showing local search results.")

    reranked_results.sort(key=lambda result: result.confidence, reverse=True)
    return GroqRankResult(results=reranked_results)


def local_results_from_candidates(query: str, candidates: List[Dict], limit: int = 5) -> List[SearchResult]:
    if not candidates:
        return []

    return [
        SearchResult(
            id=chunk["id"],
            file_name=chunk["file_name"],
            path=chunk["path"],
            symbol_name=chunk.get("symbol_name"),
            symbol_kind=chunk["symbol_kind"],
            start_line=chunk["start_line"],
            end_line=chunk["end_line"],
            score=chunk["local_score"],
            local_score=chunk["local_score"],
            explanation=local_reason(query=query, chunk=chunk),
            preview=chunk["preview"],
            code=chunk["content"],
            language=chunk["language"],
            source="local",
        )
        for chunk in candidates[:limit]
    ]


@app.on_event("startup")
async def startup_event():
    if DEFAULT_FIXTURES_PATH.exists():
        index_repository(DEFAULT_FIXTURES_PATH, reason="startup")

    # Any job still marked running belongs to a worker that died; re-queue it. A server
    # with index jobs disabled must not run persisted jobs either.
    if INDEX_JOBS_ENABLED:
        resumed = await index_queue.start()
        if resumed:
            print(f"Resumed {len(resumed)} interrupted index job(s): {', '.join(resumed)}")


@app.on_event("shutdown")
async def shutdown_event():
    await index_queue.stop()


@app.get("/api/health")
@app.get("/health")
async def health():
    grammars = grammar_status()
    served = effective_config()
    warnings: List[str] = []
    if CHUNKER == "ast" and not all(grammars.values()):
        missing = ", ".join(kind for kind, loaded in grammars.items() if not loaded)
        warnings.append(f"ast chunker configured but grammars failed to load ({missing}); those files use legacy")
    if served.name != retrieval_config.name:
        warnings.append(
            f"{retrieval_config.name} configured but serving {served.name}: {vector_status.get('error')}"
        )
    degraded = index_state["status"] == "error" or bool(warnings)
    return {
        "status": "degraded" if degraded else "healthy",
        "warnings": warnings,
        "chunker": {"name": CHUNKER, "grammars": grammars},
        "memory": memory_snapshot(),
        "indexed_chunks": len(ACTIVE_INDEX),
        "repo_path": str(active_repo_path()),
        "search_architecture": effective_config().describe(),
        "retrieval_config": effective_config().name,
        "vector_search": vector_status,
        "groq_model": GROQ_MODEL,
        "index_status": index_state,
    }


@app.get("/api/tree")
@app.get("/tree")
async def get_tree():
    root = active_repo_path()
    return build_repo_tree(root, root)


@app.get("/api/file-content")
@app.get("/file-content")
async def get_file_content(path: str):
    try:
        full_path = resolve_inside(active_repo_path(), path)
    except PathEscapesRoot as exc:
        raise HTTPException(status_code=400, detail="Path escapes the indexed repository") from exc
    if not is_regular_file(full_path):
        raise HTTPException(status_code=404, detail="File not found")
    # Same cap the indexer applies: anything bigger is not in the tree, and reading a
    # zip bomb's padding file into memory is the /dev/zero DoS by another route.
    if full_path.stat().st_size > MAX_FILE_SIZE_BYTES:
        raise HTTPException(status_code=413, detail="File is too large to preview")

    try:
        content = full_path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not read file") from exc

    return {
        "path": path,
        "content": content,
        "language": get_language(path),
    }


def _reload_sample_repo() -> None:
    """Leave the shared index on the sample repository, never empty or half-built."""
    cleanup_temp_repo()
    index_repository(DEFAULT_FIXTURES_PATH, reason="reset")


def _index_uploaded_zip(source) -> Dict[str, object]:
    """Runs in a worker thread, so the event loop keeps serving while this works."""
    global active_temp_dir

    unload_active_index("Receiving the uploaded repository...")
    cleanup_temp_repo()
    temp_dir = Path(tempfile.mkdtemp(prefix="repomind-upload-"))
    deadline = time.monotonic() + INDEX_TIMEOUT_SECONDS

    def fail(status: int, detail: str) -> HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            _reload_sample_repo()
        except Exception:
            # Still answer with the original, sanitised error; never this one's text.
            logger.exception("Reloading the sample repository after a failed upload failed")
        return HTTPException(status_code=status, detail=detail)

    try:
        zip_path = temp_dir / "repo.zip"
        save_upload(source, zip_path, max_bytes=UPLOAD_LIMITS.max_zip_bytes)
        extract_path = temp_dir / "extracted"
        extract_zip(zip_path, extract_path, UPLOAD_LIMITS)
        zip_path.unlink()

        extracted_items = list(extract_path.iterdir()) if extract_path.exists() else []
        if len(extracted_items) == 1 and extracted_items[0].is_dir():
            final_repo_path = extracted_items[0]
        else:
            final_repo_path = extract_path

        index_repository(final_repo_path, reason="upload", max_chunks=MAX_INDEX_CHUNKS, deadline=deadline)
    except (UploadTooLarge, ArchiveTooLarge, IndexTooLarge) as exc:
        raise fail(413, str(exc)) from exc
    except ArchiveRejected as exc:
        raise fail(400, str(exc)) from exc
    except IndexingTimedOut as exc:
        raise fail(
            504, f"Indexing took longer than {INDEX_TIMEOUT_SECONDS} s on this server. Try a smaller repository."
        ) from exc
    except Exception as exc:
        logger.exception("Upload indexing failed")
        raise fail(500, "Indexing failed.") from exc

    active_temp_dir = temp_dir
    return {"message": "Repository indexed successfully.", "chunk_count": len(ACTIVE_INDEX)}


def _busy() -> HTTPException:
    return HTTPException(status_code=409, detail="Another repository is being indexed. Try again in a moment.")


@app.post("/api/upload-repo")
@app.post("/upload-repo")
async def upload_repo(file: UploadFile = FastAPIFile(...)):
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files allowed")
    if not INDEX_LOCK.acquire(blocking=False):
        raise _busy()
    try:
        return await run_in_threadpool(_index_uploaded_zip, file.file)
    finally:
        INDEX_LOCK.release()


@app.get("/api/reset")
@app.get("/reset")
async def reset_repo():
    if not INDEX_LOCK.acquire(blocking=False):
        raise _busy()
    try:
        await run_in_threadpool(_reload_sample_repo)
    finally:
        INDEX_LOCK.release()
    return {"message": "Sample repository reloaded."}


@app.post("/api/search", response_model=SearchResponse)
@app.post("/search", response_model=SearchResponse)
async def search(query: SearchQuery):
    user_query = query.query.strip()
    if not user_query:
        return SearchResponse(results=[], message="Enter a search query.")

    if not len(ACTIVE_INDEX):
        if index_state["status"] == "indexing":
            return SearchResponse(results=[], message="A repository is being indexed. Try again in a moment.")
        return SearchResponse(results=[], message="No repository indexed.")

    # Scoring is CPU-bound (about 1.4 s on the live 0.15 CPU instance): off the event loop.
    candidates = await run_in_threadpool(get_local_candidates, user_query, LOCAL_CANDIDATE_LIMIT)
    if not candidates:
        return SearchResponse(results=[], message="No matching chunks found in the indexed project.")

    local_results = local_results_from_candidates(user_query, candidates, limit=5)
    message = None
    ai_error = None
    used_ai = False
    final_results = local_results

    groq_api_key = (query.groqApiKey or "").strip()
    if not groq_api_key:
        message = "Please add a valid Groq API key to enable AI search. Showing local search results."
    else:
        groq_rerank = await rerank_with_groq(user_query, groq_api_key, candidates)
        if groq_rerank.results:
            final_results = groq_rerank.results
            used_ai = True
        else:
            ai_error = groq_rerank.ai_error
            message = groq_rerank.ai_error or "Groq reranking failed. Showing local search results."

    top_score = final_results[0].score if final_results else 0.0
    if not final_results:
        message = message or "No matching chunks found."

    return SearchResponse(
        results=final_results[:FINAL_RESULT_LIMIT],
        message=message,
        top_score=top_score,
        used_ai=used_ai,
        ai_error=ai_error,
    )



# ----------------------------------------------------------------------------------
# Async index jobs
# ----------------------------------------------------------------------------------

def index_jobs_enabled(env: Mapping[str, str] = os.environ) -> bool:
    return env.get("REPOMIND_ENABLE_INDEX_JOBS", "").strip().lower() in {"1", "true", "yes", "on"}


# /api/index-jobs lets the caller choose which directory becomes the indexed root, and
# file-content's containment check is relative to that root: pointed at the project
# dir, `?path=.env` is an in-root read. Indexing a checkout by path is a local-dev
# feature, so a public deployment leaves this off.
INDEX_JOBS_ENABLED = index_jobs_enabled()


def require_index_jobs_enabled() -> None:
    if not INDEX_JOBS_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")


INDEX_STATE_DIR = Path(os.getenv("REPOMIND_STATE_DIR", str(PROJECT_ROOT / JOB_STATE_DIR_NAME)))
INDEX_BATCH_SIZE = int(os.getenv("REPOMIND_INDEX_BATCH", "25"))


def allowed_index_roots() -> List[Path]:
    """Directories a caller may ask the server to index.

    ``repoPath`` is attacker-controlled input in any deployment that is not purely
    local, and the indexed root is also what /api/file-content reads from. Rather
    than indexing any absolute path, restrict it: the project itself, the system temp
    dir (where uploads land), and whatever REPOMIND_ALLOWED_INDEX_ROOTS lists.
    """
    roots = [PROJECT_ROOT.resolve(), Path(tempfile.gettempdir()).resolve()]
    extra = os.getenv("REPOMIND_ALLOWED_INDEX_ROOTS", "").strip()
    if extra:
        roots.extend(Path(entry).expanduser().resolve() for entry in extra.split(os.pathsep) if entry.strip())
    return roots


def resolve_index_target(raw_path: Optional[str]) -> Path:
    if not raw_path:
        return active_repo_path().resolve()

    candidate = Path(raw_path).expanduser().resolve()
    if not candidate.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {candidate}")

    roots = allowed_index_roots()
    if not any(candidate == root or candidate.is_relative_to(root) for root in roots):
        raise HTTPException(
            status_code=403,
            detail=(
                "repoPath is outside the allowed index roots. "
                "Set REPOMIND_ALLOWED_INDEX_ROOTS to permit it."
            ),
        )
    return candidate


class IndexJobRequest(BaseModel):
    repoPath: Optional[str] = None
    targetSha: Optional[str] = None
    baseSha: Optional[str] = None
    mode: str = "auto"  # "auto" | "full" | "incremental"
    force: bool = False


def run_index_job(job: IndexJob, report) -> Dict[str, object]:
    """Worker body. Runs on a thread; must not touch the event loop.

    Progress is reported after each batch of paths so an interrupted job can resume
    from ``pending_paths`` rather than starting over.
    """
    repo_path = Path(job.repo_path)

    if job.kind == "full":
        report([], [], f"Full index of {repo_path.name}...")
        index, stats = full_index(repo_path, chunker=job.chunker, index=ACTIVE_INDEX, embed=False)
        prepare_vectors(index)
        update_index_state(
            "ready",
            message=f"Indexed {len(index)} chunks.",
            repo_path=repo_path,
            chunk_count=len(index),
            commit_sha=stats.get("commit_sha"),
        )
        return {
            "chunks_total": len(index),
            "chunks_embedded": len(index) if vector_status.get("enabled") else 0,
            "chunks_vector_reused": 0,
            "commit_sha": stats.get("commit_sha"),
            "kind": "full",
        }

    # --- incremental ---------------------------------------------------------
    changes = diff_changeset(repo_path, job.base_sha, job.target_sha)
    indexer = IncrementalIndexer(ACTIVE_INDEX, chunker=job.chunker)

    # A resumed job keeps whatever it had left; a fresh one starts from the diff.
    pending = list(job.pending_paths) if job.processed_paths or job.pending_paths else changes.paths_to_chunk
    processed = list(job.processed_paths)

    totals: Dict[str, int] = {
        "chunks_removed": 0,
        "chunks_added": 0,
        "chunks_embedded": 0,
        "chunks_vector_reused": 0,
        "chunks_content_unchanged": 0,
        "files_rechunked": 0,
    }

    # Deletions and renames-away are applied once, up front: they are not per-path
    # work and must not be re-applied on resume.
    if not processed:
        dropped = [path for path in changes.paths_to_drop if path not in set(changes.paths_to_chunk)]
        if dropped:
            removed_ids = indexer.chunk_ids_for_paths(dropped)
            if removed_ids:
                stats = ACTIVE_INDEX.apply_delta(removed_ids=removed_ids, commit_sha=job.target_sha)
                totals["chunks_removed"] += int(stats["chunks_removed"])

    report(processed, pending, f"{len(pending)} changed files to re-chunk.")

    while pending:
        batch = pending[:INDEX_BATCH_SIZE]
        batch_changes = ChangeSet(old_sha=job.base_sha or "", new_sha=job.target_sha or "")
        batch_changes.modified = list(batch)
        stats = indexer.apply(repo_path, batch_changes, paths_override=batch)

        for key in totals:
            value = stats.get(key)
            if isinstance(value, (int, float)):
                totals[key] += int(value)

        processed.extend(batch)
        pending = pending[len(batch):]
        report(processed, pending, f"Re-chunked {len(processed)} of {len(processed) + len(pending)} files.")

    totals["chunks_total"] = len(ACTIVE_INDEX)
    totals["commit_sha"] = job.target_sha
    totals["kind"] = "incremental"
    totals["changeset"] = changes.summary()

    update_index_state(
        "ready",
        message=f"Incrementally indexed to {str(job.target_sha)[:10]} ({len(ACTIVE_INDEX)} chunks).",
        repo_path=repo_path,
        chunk_count=len(ACTIVE_INDEX),
        commit_sha=job.target_sha,
    )
    return totals


index_queue = IndexJobQueue(run_index_job, state_dir=INDEX_STATE_DIR)


@app.post("/api/index-jobs", dependencies=[Depends(require_index_jobs_enabled)])
@app.post("/index-jobs", dependencies=[Depends(require_index_jobs_enabled)])
async def create_index_job(request: IndexJobRequest):
    repo_path = resolve_index_target(request.repoPath)

    mode = (request.mode or "auto").lower()
    if mode not in {"auto", "full", "incremental"}:
        raise HTTPException(status_code=400, detail="mode must be auto, full or incremental")

    target_sha: Optional[str] = None
    base_sha: Optional[str] = None
    kind = "full"

    if is_git_repo(repo_path):
        try:
            target_sha = resolve_sha(repo_path, request.targetSha or "HEAD")
        except GitError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        head_sha = resolve_sha(repo_path)
        if target_sha != head_sha:
            # Chunking reads the working tree, so it must already be at the target.
            # Checking out on the caller's behalf would mutate their repo.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Working tree is at {head_sha[:10]}, not {target_sha[:10]}. "
                    "Check out the target commit first."
                ),
            )

        already_indexed = (
            ACTIVE_INDEX.repo_path == repo_path
            and ACTIVE_INDEX.commit_sha == target_sha
            and len(ACTIVE_INDEX) > 0
        )
        if already_indexed and not request.force and mode != "full":
            # The index is already at this commit. Re-running would either re-apply an
            # empty diff or, worse, fall back to a full rebuild — so short-circuit.
            # This is what makes a retried POST genuinely free.
            existing = next(
                (
                    candidate
                    for candidate in index_queue.list()
                    if candidate.repo_path == str(repo_path) and candidate.target_sha == target_sha
                ),
                None,
            )
            if existing is not None:
                return {"job": existing.as_dict(), "created": False, "upToDate": True}
            return {
                "job": None,
                "created": False,
                "upToDate": True,
                "message": f"Index is already at {target_sha[:10]} ({len(ACTIVE_INDEX)} chunks).",
            }

        base_sha = request.baseSha or (
            ACTIVE_INDEX.commit_sha
            if ACTIVE_INDEX.repo_path == repo_path and ACTIVE_INDEX.commit_sha
            else None
        )

        if mode == "incremental" and not base_sha:
            raise HTTPException(
                status_code=400,
                detail="No baseSha to diff from, and no indexed commit for this repo.",
            )

        can_increment = bool(base_sha) and base_sha != target_sha and len(ACTIVE_INDEX) > 0
        if can_increment and not commit_exists(repo_path, base_sha):
            can_increment = False
            base_sha = None

        if mode == "incremental" or (mode == "auto" and can_increment):
            kind = "incremental"
    elif mode == "incremental":
        raise HTTPException(status_code=400, detail=f"{repo_path} is not a git repository")

    job = IndexJob(
        id=make_job_id(str(repo_path), target_sha, base_sha if kind == "incremental" else None, CHUNKER),
        repo_path=str(repo_path),
        kind=kind,
        chunker=CHUNKER,
        target_sha=target_sha,
        base_sha=base_sha if kind == "incremental" else None,
    )

    job, created = await index_queue.submit(job, force=request.force)
    return {"job": job.as_dict(), "created": created}


@app.get("/api/index-jobs", dependencies=[Depends(require_index_jobs_enabled)])
@app.get("/index-jobs", dependencies=[Depends(require_index_jobs_enabled)])
async def list_index_jobs(limit: int = 20):
    return {"jobs": [job.as_dict() for job in index_queue.list()[: max(1, min(limit, 100))]]}


@app.get("/api/index-jobs/{job_id}", dependencies=[Depends(require_index_jobs_enabled)])
@app.get("/index-jobs/{job_id}", dependencies=[Depends(require_index_jobs_enabled)])
async def get_index_job(job_id: str):
    job = index_queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job.as_dict()}


def mount_frontend(target: FastAPI, dist_dir: Path) -> None:
    """Serve the built SPA from ``dist_dir``. Registered last so API routes win."""
    assets_dir = dist_dir / "assets"
    if assets_dir.exists():
        target.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    @target.get("/")
    async def serve_frontend_root():
        return FileResponse(dist_dir / "index.html")

    @target.get("/{full_path:path}")
    async def serve_frontend_app(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")

        try:
            requested_path = resolve_inside(dist_dir, full_path)
        except PathEscapesRoot as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        if is_regular_file(requested_path):
            return FileResponse(requested_path)

        return FileResponse(dist_dir / "index.html")


if FRONTEND_DIST_DIR.exists():
    mount_frontend(app, FRONTEND_DIST_DIR)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
