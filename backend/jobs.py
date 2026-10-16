"""Async index jobs: queue, worker, disk-persisted status.

Indexing a large repo takes tens of seconds, which is too long to hold an HTTP
request open. Callers POST a job, get an id back immediately, and poll it.

Guarantees, and how they are met:

**Idempotent.** A job's id is ``sha256(repo_path | target_sha | base_sha | chunker)``
truncated. Submitting the same work twice returns the *existing* job rather than
queueing a second one, so a client retrying a timed-out POST cannot double-apply an
update. Applying a changeset is itself idempotent: chunks are replaced per path, never
appended, and a content hash that has not changed is left alone.

**Resumable.** Every status transition is written to ``.repomind_index/jobs/<id>.json``
including the list of paths still to process. A job found in ``running`` at startup was
interrupted by a dead worker; it is re-queued with its remaining paths. Re-chunking a
path is deterministic and embeddings are cached by content hash, so resuming costs only
the work that had not finished.

The queue is deliberately a single worker: the index it mutates is a single in-memory
structure, and one writer removes any need for locking around it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

JOB_STATE_DIR_NAME = ".repomind_index"

QUEUED = "queued"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
INTERRUPTED = "interrupted"

TERMINAL_STATUSES = {COMPLETED, FAILED}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_job_id(repo_path: str, target_sha: Optional[str], base_sha: Optional[str], chunker: str) -> str:
    payload = "|".join([str(Path(repo_path).resolve()), target_sha or "-", base_sha or "-", chunker])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class IndexJob:
    id: str
    repo_path: str
    kind: str  # "full" | "incremental"
    chunker: str
    target_sha: Optional[str] = None
    base_sha: Optional[str] = None
    status: str = QUEUED
    message: str = "Queued."
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    duration_ms: Optional[float] = None
    pending_paths: List[str] = field(default_factory=list)
    processed_paths: List[str] = field(default_factory=list)
    stats: Dict[str, object] = field(default_factory=dict)
    error: Optional[str] = None
    attempts: int = 0

    @property
    def progress(self) -> Dict[str, int]:
        done = len(self.processed_paths)
        return {"done": done, "pending": len(self.pending_paths), "total": done + len(self.pending_paths)}

    def as_dict(self) -> Dict[str, object]:
        payload = asdict(self)
        payload["progress"] = self.progress
        # The full path lists can be long; the API exposes counts plus a sample.
        payload["pending_paths"] = self.pending_paths[:25]
        payload["processed_paths"] = self.processed_paths[:25]
        return payload


class JobStore:
    """Disk-backed job records. One small JSON file per job."""

    def __init__(self, state_dir: Path) -> None:
        self.dir = Path(state_dir) / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, job_id: str) -> Path:
        return self.dir / f"{job_id}.json"

    def save(self, job: IndexJob) -> None:
        job.updated_at = utc_now_iso()
        target = self.path_for(job.id)
        temporary = target.with_suffix(".json.tmp")
        # Write-then-rename so a crash mid-write cannot leave a truncated record.
        temporary.write_text(json.dumps(asdict(job), indent=2), encoding="utf-8")
        temporary.replace(target)

    def load(self, job_id: str) -> Optional[IndexJob]:
        target = self.path_for(job_id)
        if not target.exists():
            return None
        try:
            return IndexJob(**json.loads(target.read_text(encoding="utf-8")))
        except Exception:
            return None

    def load_all(self) -> List[IndexJob]:
        jobs: List[IndexJob] = []
        for candidate in sorted(self.dir.glob("*.json")):
            try:
                jobs.append(IndexJob(**json.loads(candidate.read_text(encoding="utf-8"))))
            except Exception:
                continue
        return jobs


class IndexJobQueue:
    """Single-worker asyncio queue over :class:`JobStore`.

    ``runner`` does the actual indexing. It receives the job and a callback to report
    progress, and returns a stats dict. It runs in a worker thread, because chunking
    and embedding are CPU-bound and would otherwise block the event loop.
    """

    def __init__(
        self,
        runner: Callable[[IndexJob, Callable[[List[str], List[str], str], None]], Dict[str, object]],
        *,
        state_dir: Path,
    ) -> None:
        self.store = JobStore(state_dir)
        self.runner = runner
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._jobs: Dict[str, IndexJob] = {job.id: job for job in self.store.load_all()}
        self._worker: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> List[str]:
        """Start the worker and re-queue anything a previous process left running."""
        resumed: List[str] = []
        for job in self._jobs.values():
            if job.status in {RUNNING, QUEUED, INTERRUPTED}:
                job.status = QUEUED
                job.message = (
                    "Re-queued after an interrupted run; resuming remaining paths."
                    if job.processed_paths
                    else "Re-queued after an interrupted run."
                )
                self.store.save(job)
                await self._queue.put(job.id)
                resumed.append(job.id)

        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker(), name="repomind-index-worker")
        return resumed

    async def stop(self) -> None:
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
        self._worker = None

    # -------------------------------------------------------------------- submit
    async def submit(self, job: IndexJob, *, force: bool = False) -> tuple[IndexJob, bool]:
        """Queue a job. Returns ``(job, created)``.

        An existing job with the same id is returned untouched unless ``force``, which
        is what makes a duplicate POST a no-op instead of a second apply.
        """
        existing = self._jobs.get(job.id) or self.store.load(job.id)
        if existing is not None and not force:
            if existing.status in {QUEUED, RUNNING}:
                self._jobs[existing.id] = existing
                return existing, False
            if existing.status == COMPLETED:
                self._jobs[existing.id] = existing
                return existing, False

        self._jobs[job.id] = job
        job.status = QUEUED
        job.message = "Queued."
        self.store.save(job)
        await self._queue.put(job.id)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker(), name="repomind-index-worker")
        return job, True

    def get(self, job_id: str) -> Optional[IndexJob]:
        return self._jobs.get(job_id) or self.store.load(job_id)

    def list(self) -> List[IndexJob]:
        merged = {job.id: job for job in self.store.load_all()}
        merged.update(self._jobs)
        return sorted(merged.values(), key=lambda job: job.created_at, reverse=True)

    # -------------------------------------------------------------------- worker
    async def _run_worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                await self._execute(job_id)
            except asyncio.CancelledError:
                # Leave the record in `running`; startup will resume it.
                raise
            except Exception as exc:  # pragma: no cover - defensive
                job = self._jobs.get(job_id)
                if job is not None:
                    job.status = FAILED
                    job.error = str(exc)
                    job.message = f"Indexing failed: {exc}"
                    job.completed_at = utc_now_iso()
                    self.store.save(job)
            finally:
                self._queue.task_done()

    async def _execute(self, job_id: str) -> None:
        job = self._jobs.get(job_id) or self.store.load(job_id)
        if job is None or job.status in TERMINAL_STATUSES:
            return

        job.status = RUNNING
        job.attempts += 1
        job.started_at = job.started_at or utc_now_iso()
        job.message = "Indexing..."
        job.error = None
        self.store.save(job)

        def report(processed: List[str], pending: List[str], message: str) -> None:
            job.processed_paths = processed
            job.pending_paths = pending
            job.message = message
            self.store.save(job)

        started = time.perf_counter()
        try:
            stats = await asyncio.to_thread(self.runner, job, report)
        except Exception as exc:
            job.status = FAILED
            job.error = str(exc)
            job.message = f"Indexing failed: {exc}"
            job.completed_at = utc_now_iso()
            job.duration_ms = (time.perf_counter() - started) * 1000.0
            self.store.save(job)
            return

        job.duration_ms = (time.perf_counter() - started) * 1000.0
        job.stats = stats or {}
        job.pending_paths = []
        job.status = COMPLETED
        job.completed_at = utc_now_iso()
        job.message = (
            f"Indexed {stats.get('chunks_total', 0)} chunks "
            f"({stats.get('chunks_embedded', 0)} embedded, "
            f"{stats.get('chunks_vector_reused', 0)} vectors reused)."
        )
        self.store.save(job)
