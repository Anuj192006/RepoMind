"""The public HTTP API.

Every request that reads a repository goes through ``current_repo``: no session header
means the shared demo, a session means that visitor's upload and nothing else.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from chunking import grammar_status
from groq_client import rerank_with_groq
from indexer import (
    MAX_FILE_SIZE_BYTES,
    IndexingTimedOut,
    IndexTooLarge,
    is_ignored_directory,
    should_index_file,
)
from repo_service import AlreadyIndexing, RepoService
from repos import Repo
from request_log import stage
from runtime_stats import memory_snapshot
from safe_paths import PathEscapesRoot, is_regular_file, resolve_inside
from schemas import RepoInfo, SearchQuery, SearchResponse, SearchResult, UploadResponse
from search_index import build_query_terms
from text_utils import get_language
from uploads import ArchiveRejected, ArchiveTooLarge, UploadTooLarge

logger = logging.getLogger("repomind")

SESSION_HEADER = "X-RepoMind-Session"
CANDIDATE_LIMIT = 25
LOCAL_RESULT_LIMIT = 5

router = APIRouter()


def get_service(request: Request) -> RepoService:
    return request.app.state.service


Service = Annotated[RepoService, Depends(get_service)]
SessionToken = Annotated[Optional[str], Header(alias=SESSION_HEADER, max_length=100)]


def current_repo(service: Service, session: SessionToken = None) -> Repo:
    if session:
        repo = service.visitors.get(session)
        if repo is None:
            raise HTTPException(
                status_code=410, detail="Your uploaded repository is no longer loaded. Upload it again to search it."
            )
        return repo
    if service.demo is None:
        raise HTTPException(status_code=503, detail="The demo repository is not available. Upload a repository instead.")
    return service.demo


CurrentRepo = Annotated[Repo, Depends(current_repo)]


def repo_info(repo: Repo, service: RepoService) -> RepoInfo:
    source = "demo" if repo is service.demo else "upload"
    return RepoInfo(name=repo.name, source=source, chunk_count=len(repo.index))


@router.get("/health")
async def health(service: Service) -> Dict[str, Any]:
    settings = service.settings
    grammars = grammar_status()
    served = service.served_config
    warnings: List[str] = []
    if settings.chunker == "ast" and not all(grammars.values()):
        missing = ", ".join(kind for kind, loaded in grammars.items() if not loaded)
        warnings.append(f"ast chunker configured but grammars failed to load ({missing}); those files use legacy")
    if served.name != settings.retrieval_config_name:
        warnings.append(
            f"{settings.retrieval_config_name} configured but serving {served.name}: {service.vectors.error}"
        )
    if service.demo is None:
        warnings.append("demo repository is not loaded")
    return {
        "status": "degraded" if warnings else "healthy",
        "warnings": warnings,
        "chunker": {"name": settings.chunker, "grammars": grammars},
        "memory": memory_snapshot(),
        "demo_repo": repo_info(service.demo, service) if service.demo else None,
        "visitor_repos": {
            "loaded": len(service.visitors),
            "budget_used": service.visitors.used,
            "budget": service.visitors.budget,
        },
        "indexing": service.is_indexing,
        "retrieval_config": served.name,
        "search_architecture": served.describe(),
        "vector_search": service.vectors,
        "groq_model": settings.groq_model,
    }


@router.get("/repo")
async def get_repo(repo: CurrentRepo, service: Service) -> RepoInfo:
    return repo_info(repo, service)


@router.delete("/repo", status_code=204)
async def unload_repo(service: Service, session: SessionToken = None) -> None:
    """Free the caller's own upload. The demo cannot be unloaded."""
    if session:
        await run_in_threadpool(service.visitors.remove, session)


@router.get("/tree")
def get_tree(repo: CurrentRepo) -> List[Dict[str, Any]]:
    return build_repo_tree(repo.root, repo.root)


def build_repo_tree(path: Path, base_path: Path) -> List[Dict[str, Any]]:
    tree: List[Dict[str, Any]] = []
    try:
        items = sorted(path.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
    except OSError:  # unloaded while being read
        return tree
    for item in items:
        relative = item.relative_to(base_path).as_posix()
        if item.is_dir():
            children = [] if is_ignored_directory(item.name) else build_repo_tree(item, base_path)
            if children:
                tree.append({"id": relative, "name": item.name, "type": "folder", "children": children})
        elif should_index_file(item):
            tree.append({"id": relative, "name": item.name, "type": "file"})
    return tree


@router.get("/file-content")
def get_file_content(repo: CurrentRepo, path: str) -> Dict[str, str]:
    try:
        full_path = resolve_inside(repo.root, path)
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
        raise HTTPException(status_code=404, detail="File not found") from exc
    return {"path": path, "content": content, "language": get_language(path)}


@router.post("/upload-repo")
async def upload_repo(
    service: Service, file: UploadFile = File(...), session: SessionToken = None
) -> UploadResponse:
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files allowed")
    try:
        token, repo = await run_in_threadpool(
            service.index_upload, file.file, file.filename, token=session
        )
    except AlreadyIndexing as exc:
        raise HTTPException(
            status_code=409, detail="Another repository is being indexed. Try again in a moment."
        ) from exc
    except (UploadTooLarge, ArchiveTooLarge, IndexTooLarge) as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except ArchiveRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except IndexingTimedOut as exc:
        limit = f"{service.settings.index_timeout_seconds:g}"
        raise HTTPException(
            status_code=504, detail=f"Indexing took longer than {limit} s on this server. Try a smaller repository."
        ) from exc
    except Exception as exc:
        # Exception text can carry server paths. It goes to the log, not the response.
        logger.exception("Upload indexing failed")
        raise HTTPException(status_code=500, detail="Indexing failed.") from exc
    return UploadResponse(
        message="Repository indexed successfully.",
        chunk_count=len(repo.index),
        session=token,
        repo=repo_info(repo, service),
    )


@router.post("/search")
async def search(query: SearchQuery, repo: CurrentRepo, service: Service) -> SearchResponse:
    text = query.query.strip()
    if not text:
        return SearchResponse(results=[], message="Enter a search query.")

    # CPU-bound, so off the event loop.
    with stage("retrieve"):
        candidates = await run_in_threadpool(
            repo.index.retrieve, text, service.served_config, limit=CANDIDATE_LIMIT
        )
    if not candidates:
        return SearchResponse(results=[], message="This repository has no indexable source files.")

    results = [local_result(text, chunk) for chunk in candidates[:LOCAL_RESULT_LIMIT]]
    message: Optional[str] = None
    used_ai = False
    groq_api_key = (query.groqApiKey or "").strip()
    if groq_api_key:
        with stage("rerank"):
            reranked = await rerank_with_groq(text, groq_api_key, candidates, model=service.settings.groq_model)
        message = reranked.ai_error
        if reranked.results:
            results, used_ai = reranked.results, True

    return SearchResponse(
        results=results,
        message=message,
        top_score=results[0].score,
        used_ai=used_ai,
        ai_error=message,
    )


def local_result(query: str, chunk: Dict[str, Any]) -> SearchResult:
    return SearchResult(
        id=chunk["id"],
        file_name=chunk["file_name"],
        path=chunk["path"],
        symbol_name=chunk.get("symbol_name"),
        symbol_kind=chunk["symbol_kind"],
        start_line=chunk["start_line"],
        end_line=chunk["end_line"],
        score=chunk["local_score"],
        local_score=chunk["local_score"],
        explanation=local_reason(query, chunk),
        preview=chunk["preview"],
        code=chunk["content"],
        language=chunk["language"],
        source="local",
    )


def local_reason(query: str, chunk: Dict[str, Any]) -> str:
    terms = {term for term, _ in build_query_terms(query)}
    for label, field in (("name", "symbol_terms"), ("path", "path_terms"), ("code", "term_freqs")):
        matched = sorted(terms & chunk[field].keys() if field == "term_freqs" else terms & chunk[field])
        if matched:
            return f"Matched in the {label}: {', '.join(matched)}."
    if chunk.get("vector_score", 0.0) > 0:
        return f"Similar in meaning (cosine {chunk['vector_score']:.2f})."
    return "No query word matched; this is the closest text."
