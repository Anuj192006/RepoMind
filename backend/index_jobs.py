"""Index a local git checkout by path, in full or from one commit to another.

Local use only, off unless REPOMIND_ENABLE_INDEX_JOBS is set. The caller chooses the
directory, and file-content then reads from it: pointed at the project directory, that
would serve ``.env``. The indexed checkout takes the demo's place as the repository
served to requests without a session.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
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
from jobs import IndexJob, IndexJobQueue, make_job_id
from pydantic import BaseModel
from repo_service import RepoService
from repos import Repo
from routes import Service
from settings import PROJECT_ROOT

logger = logging.getLogger("repomind")

router = APIRouter(prefix="/index-jobs")

ProgressReport = Callable[[list[str], list[str], str], None]


class IndexJobRequest(BaseModel):
    repoPath: str | None = None
    targetSha: str | None = None
    baseSha: str | None = None
    mode: Literal["auto", "full", "incremental"] = "auto"
    force: bool = False


def create_queue(service: RepoService) -> IndexJobQueue:
    def run(job: IndexJob, report: ProgressReport) -> dict[str, object]:
        return run_index_job(service, job, report)

    return IndexJobQueue(run, state_dir=service.settings.index_state_dir)


def get_queue(request: Request) -> IndexJobQueue:
    return request.app.state.index_queue


Queue = Annotated[IndexJobQueue, Depends(get_queue)]


# -------------------------------------------------------------------------- worker
def run_index_job(service: RepoService, job: IndexJob, report: ProgressReport) -> dict[str, object]:
    """Runs on a worker thread. Progress is reported after each batch of paths, so an
    interrupted job resumes from ``pending_paths`` rather than starting over."""
    if job.kind == "full":
        return _run_full(service, job, report)
    return _run_incremental(service, job, report)


def _run_full(service: RepoService, job: IndexJob, report: ProgressReport) -> dict[str, object]:
    repo_path = Path(job.repo_path)
    report([], [], f"Full index of {repo_path.name}...")
    index, stats = full_index(repo_path, chunker=job.chunker, embed=False)
    service.prepare_vectors(index)
    previous, service.demo = service.demo, Repo(name=repo_path.name, root=repo_path, index=index)
    if previous is not None:
        previous.delete_files()
    return {
        "chunks_total": len(index),
        "chunks_embedded": len(index) if service.vectors.enabled else 0,
        "chunks_vector_reused": 0,
        "commit_sha": stats.get("commit_sha"),
        "kind": "full",
    }


def _run_incremental(service: RepoService, job: IndexJob, report: ProgressReport) -> dict[str, object]:
    if service.demo is None or not job.base_sha or not job.target_sha:
        raise RuntimeError("An incremental job needs an indexed repository and two commits")
    index = service.demo.index
    repo_path = Path(job.repo_path)
    changes = diff_changeset(repo_path, job.base_sha, job.target_sha)
    indexer = IncrementalIndexer(index, chunker=job.chunker)

    # A resumed job keeps whatever it had left; a fresh one starts from the diff.
    resumed = bool(job.processed_paths or job.pending_paths)
    pending = list(job.pending_paths) if resumed else changes.paths_to_chunk
    processed = list(job.processed_paths)

    totals: dict[str, Any] = dict.fromkeys(
        (
            "chunks_removed",
            "chunks_added",
            "chunks_embedded",
            "chunks_vector_reused",
            "chunks_content_unchanged",
            "files_rechunked",
        ),
        0,
    )

    # Deletions and renames-away are applied once, up front: they are not per-path work
    # and must not be re-applied on resume.
    if not processed:
        rechunked = set(changes.paths_to_chunk)
        dropped = [path for path in changes.paths_to_drop if path not in rechunked]
        removed_ids = indexer.chunk_ids_for_paths(dropped) if dropped else []
        if removed_ids:
            stats = index.apply_delta(removed_ids=removed_ids, commit_sha=job.target_sha)
            totals["chunks_removed"] += stats["chunks_removed"]

    report(processed, pending, f"{len(pending)} changed files to re-chunk.")
    batch_size = service.settings.index_batch_size
    while pending:
        batch, pending = pending[:batch_size], pending[batch_size:]
        batch_changes = ChangeSet(old_sha=job.base_sha, new_sha=job.target_sha, modified=list(batch))
        batch_stats = indexer.apply(repo_path, batch_changes, paths_override=batch)
        for key in totals:
            value = batch_stats.get(key)
            if isinstance(value, (int, float)):
                totals[key] += int(value)
        processed.extend(batch)
        report(processed, pending, f"Re-chunked {len(processed)} of {len(processed) + len(pending)} files.")

    return {
        **totals,
        "chunks_total": len(index),
        "commit_sha": job.target_sha,
        "kind": "incremental",
        "changeset": changes.summary(),
    }


# -------------------------------------------------------------------------- routes
def resolve_index_target(service: RepoService, raw_path: str | None) -> Path:
    """The directory to index: the project, the temp dir, or an explicitly allowed root."""
    if not raw_path:
        if service.demo is None:
            raise HTTPException(status_code=400, detail="repoPath is required")
        return service.demo.root.resolve()
    candidate = Path(raw_path).expanduser().resolve()
    if not candidate.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {candidate}")
    roots = [PROJECT_ROOT.resolve(), Path(tempfile.gettempdir()).resolve(), *service.settings.extra_index_roots]
    if not any(candidate.is_relative_to(root) for root in roots):
        raise HTTPException(
            status_code=403,
            detail="repoPath is outside the allowed index roots. Set REPOMIND_ALLOWED_INDEX_ROOTS to permit it.",
        )
    return candidate


@router.post("")
async def create_index_job(request: IndexJobRequest, service: Service, queue: Queue) -> dict[str, Any]:
    repo_path = resolve_index_target(service, request.repoPath)
    chunker = service.settings.chunker
    served = service.demo if service.demo is not None and service.demo.root == repo_path else None
    indexed_sha = served.index.commit_sha if served is not None else None
    target_sha: str | None = None
    base_sha: str | None = None
    kind = "full"

    if is_git_repo(repo_path):
        try:
            target_sha = resolve_sha(repo_path, request.targetSha or "HEAD")
            head_sha = resolve_sha(repo_path)
        except GitError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if target_sha != head_sha:
            # Chunking reads the working tree, so it must already be at the target.
            # Checking out on the caller's behalf would change their repo.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Working tree is at {head_sha[:10]}, not {target_sha[:10]}. "
                    "Check out the target commit first."
                ),
            )
        if served is not None and indexed_sha == target_sha and not request.force and request.mode != "full":
            # Already at this commit. Falling through would rebuild it from scratch, so
            # this is what makes a retried POST free.
            existing = next(
                (job for job in queue.list() if job.repo_path == str(repo_path) and job.target_sha == target_sha),
                None,
            )
            return {
                "job": existing.as_dict() if existing else None,
                "created": False,
                "upToDate": True,
                "message": f"Index is already at {target_sha[:10]} ({len(served.index)} chunks).",
            }

        base_sha = request.baseSha or indexed_sha
        if request.mode == "incremental" and (served is None or not base_sha):
            # Applying a diff to some other repository's index would corrupt it.
            raise HTTPException(status_code=400, detail="This repository is not indexed yet. Run a full job first.")
        can_increment = (
            served is not None
            and base_sha is not None
            and base_sha != target_sha
            and commit_exists(repo_path, base_sha)
        )
        if request.mode == "incremental" or (request.mode == "auto" and can_increment):
            kind = "incremental"
    elif request.mode == "incremental":
        raise HTTPException(status_code=400, detail=f"{repo_path} is not a git repository")

    base_sha = base_sha if kind == "incremental" else None
    job = IndexJob(
        id=make_job_id(str(repo_path), target_sha, base_sha, chunker),
        repo_path=str(repo_path),
        kind=kind,
        chunker=chunker,
        target_sha=target_sha,
        base_sha=base_sha,
    )
    job, created = await queue.submit(job, force=request.force)
    return {"job": job.as_dict(), "created": created}


@router.get("")
async def list_index_jobs(queue: Queue, limit: int = 20) -> dict[str, Any]:
    return {"jobs": [job.as_dict() for job in queue.list()[: max(1, min(limit, 100))]]}


@router.get("/{job_id}")
async def get_index_job(job_id: str, queue: Queue) -> dict[str, Any]:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job.as_dict()}
