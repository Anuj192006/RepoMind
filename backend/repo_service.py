"""Loads the demo repository, indexes uploads, and decides how queries are served."""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Tuple

from allocator import return_free_memory
from demo_repo import DEMO_NAME, load_demo_index
from embeddings import CachedEmbedder, sentence_transformers_available
from indexer import build_index
from repos import ChunkMeter, Repo, RepoStore
from request_log import stage
from search_index import RetrievalConfig, SearchIndex, get_config
from settings import Settings
from uploads import UploadLimits, extract_zip, save_upload

logger = logging.getLogger("repomind")

MAX_REPO_NAME_LENGTH = 80


class AlreadyIndexing(RuntimeError):
    """One build at a time: two would add their memory and share 0.15 CPU."""


@dataclass
class VectorStatus:
    enabled: bool
    provider: Optional[str] = None
    error: Optional[str] = None


def vectors_unavailable_reason(provider: str) -> Optional[str]:
    """Why vector retrieval must not be served with this provider setting, or None.

    Without sentence-transformers, `auto` would mean hashing vectors, and hybrid search
    over those scores below bm25_only (hit@5 0.721 vs 0.756, docs/adr/0004). An explicit
    `hashing` is still allowed: tests and the eval harness choose it knowingly.
    """
    if provider == "auto" and not sentence_transformers_available():
        return (
            "sentence-transformers is not installed; the hashing fallback scores below "
            "bm25_only, so vectors are off (pip install -r backend/requirements-embeddings.txt)"
        )
    return None


class RepoService:
    def __init__(self, settings: Settings, *, upload_limits: Optional[UploadLimits] = None) -> None:
        self.settings = settings
        self.upload_limits = upload_limits or UploadLimits()
        self.visitors = RepoStore(budget=settings.budget_chunks, max_repos=settings.max_visitor_repos)
        self.demo: Optional[Repo] = None
        self.vectors = VectorStatus(enabled=settings.retrieval_config.use_vector)
        self._embedder: Optional[CachedEmbedder] = None
        self._build_lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    def load_demo(self) -> None:
        workdir = Path(tempfile.mkdtemp(prefix="repomind-demo-"))
        try:
            index = load_demo_index(workdir, chunker=self.settings.chunker)
            self.prepare_vectors(index)
        except Exception:
            # Uploads still work without it, and /api/health says it is missing.
            shutil.rmtree(workdir, ignore_errors=True)
            logger.exception("Loading the demo repository failed")
            return
        assert index.repo_path is not None
        self.demo = Repo(name=DEMO_NAME, root=index.repo_path, index=index, temp_dir=workdir)

    def close(self) -> None:
        self.visitors.clear()
        if self.demo is not None:
            self.demo.delete_files()
            self.demo = None

    @property
    def is_indexing(self) -> bool:
        return self._build_lock.locked()

    # ------------------------------------------------------------------- uploads
    def index_upload(
        self, source: BinaryIO, filename: str, *, token: Optional[str] = None
    ) -> Tuple[str, Repo]:
        """Index an uploaded zip for one visitor. Returns their token and repository.

        The visitor's previous repository is kept until this one is ready, unless its
        memory is needed. A failed upload changes nothing else.
        """
        if not self._build_lock.acquire(blocking=False):
            raise AlreadyIndexing
        workdir = Path(tempfile.mkdtemp(prefix="repomind-upload-"))
        try:
            repo = self._build_repo(source, filename, workdir, token)
            return self.visitors.put(repo, token=token), repo
        except BaseException as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            # The traceback keeps every local of the failed build alive, up to a full
            # budget of chunks, until the garbage collector finds it. The next upload
            # would be built on top of that.
            traceback.clear_frames(exc.__traceback__)
            return_free_memory()
            raise
        finally:
            self._build_lock.release()

    def _build_repo(self, source: BinaryIO, filename: str, workdir: Path, token: Optional[str]) -> Repo:
        deadline = time.monotonic() + self.settings.index_timeout_seconds
        with stage("unpack"):
            root = self._unpack(source, workdir)
        meter = ChunkMeter()

        def make_room(chunks: List[Dict]) -> None:
            if self.visitors.make_room(meter.add(chunks), owner=token):
                return_free_memory()

        with stage("index"):
            index = build_index(root, chunker=self.settings.chunker, on_chunks=make_room, deadline=deadline)
            self.prepare_vectors(index)
        name = root.name if root.parent.name == "extracted" else Path(filename).stem
        return Repo(
            name=name[:MAX_REPO_NAME_LENGTH], root=root, index=index, charge=meter.charge, temp_dir=workdir
        )

    def _unpack(self, source: BinaryIO, workdir: Path) -> Path:
        zip_path = workdir / "repo.zip"
        save_upload(source, zip_path, max_bytes=self.upload_limits.max_zip_bytes)
        extracted = workdir / "extracted"
        extract_zip(zip_path, extracted, self.upload_limits)
        zip_path.unlink()
        # GitHub zips wrap everything in one directory; paths should not start with it.
        entries = list(extracted.iterdir())
        return entries[0] if len(entries) == 1 and entries[0].is_dir() else extracted

    # ----------------------------------------------------------------- retrieval
    def prepare_vectors(self, index: SearchIndex) -> None:
        """Embed up front, so the first query does not pay for it. Never fatal: search
        falls back to lexical and /api/health says why."""
        if not self.settings.retrieval_config.use_vector:
            return
        provider = self.settings.embedding_provider
        reason = vectors_unavailable_reason(provider)
        if reason is not None:
            self.vectors = VectorStatus(enabled=False, error=reason)
            return
        try:
            if self._embedder is None:
                self._embedder = CachedEmbedder(provider)
            index.set_embedder(self._embedder)
            index.ensure_vectors()
            self.vectors = VectorStatus(enabled=True, provider=self._embedder.name)
        except Exception as exc:  # pragma: no cover - depends on optional packages
            logger.exception("Embedding failed; serving lexical search only")
            self.vectors = VectorStatus(enabled=False, error=type(exc).__name__)

    @property
    def served_config(self) -> RetrievalConfig:
        """The configured retrieval, or bm25_only when its vectors are unavailable."""
        configured = self.settings.retrieval_config
        if configured.use_vector and not self.vectors.enabled:
            return get_config("bm25_only", chunker=configured.chunker)
        return configured
