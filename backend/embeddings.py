"""Embedding providers with a disk cache.

RepoMind's AI reranking runs on Groq, which exposes no embeddings endpoint, so the
vector half of hybrid retrieval needs its own provider. Two are available:

``local``
    ``sentence-transformers`` (``all-MiniLM-L6-v2`` by default). Real semantic
    embeddings, but it pulls in torch, so it is an optional dependency declared in
    ``backend/requirements-embeddings.txt`` rather than the core requirements.

``hashing``
    A deterministic numpy-only bag-of-tokens projection. Much weaker than a trained
    model, but it needs no model download, so the eval harness and the hybrid search
    path still run on a core install. The server never picks it by itself (ADR 0004).

Vectors are cached on disk keyed by ``sha256(provider + text)`` so re-running the eval
harness over an unchanged corpus costs no model time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent

DEFAULT_LOCAL_MODEL = os.getenv("REPOMIND_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
DEFAULT_CACHE_DIR = Path(os.getenv("REPOMIND_EMBED_CACHE", str(PROJECT_ROOT / ".cache" / "embeddings")))
HASHING_DIM = int(os.getenv("REPOMIND_HASHING_DIM", "512"))

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")


def _split_identifier(token: str) -> List[str]:
    """Split ``parseHeaderLinks`` / ``parse_header_links`` into word pieces."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    spaced = spaced.replace("_", " ").replace("-", " ").replace("/", " ").replace(".", " ")
    return [piece for piece in _TOKEN_PATTERN.findall(spaced.lower()) if piece]


def embedding_tokens(text: str) -> List[str]:
    tokens: List[str] = []
    for raw in re.findall(r"[A-Za-z_][A-Za-z0-9_]*|\d+", text):
        pieces = _split_identifier(raw)
        tokens.extend(pieces)
        if len(pieces) > 1:
            # Keep the joined form too, so `prepare_url` still matches as one unit.
            tokens.append("".join(pieces))
    return tokens


class EmbeddingProvider:
    """Minimal interface the retrieval layer depends on."""

    name = "base"
    dim = 0

    def encode(self, texts: Sequence[str]) -> np.ndarray:  # pragma: no cover - interface
        raise NotImplementedError


class HashingEmbeddingProvider(EmbeddingProvider):
    """Deterministic hashed bag-of-tokens with sublinear term weighting.

    Not a semantic model: it captures lexical overlap in a dense space. It exists so
    that `vector_only` / `hybrid` remain runnable without torch, and so results are
    reproducible without a model download.
    """

    def __init__(self, dim: int = HASHING_DIM) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def _bucket(self, token: str) -> int:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        return int.from_bytes(digest, "big") % self.dim

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        matrix = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            counts: Dict[int, float] = {}
            for token in embedding_tokens(text):
                bucket = self._bucket(token)
                counts[bucket] = counts.get(bucket, 0.0) + 1.0
            for bucket, count in counts.items():
                matrix[row, bucket] = 1.0 + np.log(count)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        return matrix / norms


class SentenceTransformerProvider(EmbeddingProvider):
    """Wraps sentence-transformers. Loads the model lazily on first encode."""

    def __init__(self, model_name: str = DEFAULT_LOCAL_MODEL, batch_size: int = 64) -> None:
        self.model_name = model_name
        self.batch_size = batch_size
        self.name = model_name
        self._model = None
        self._lock = threading.Lock()
        self.dim = 384 if "MiniLM-L6" in model_name else 0

    def _ensure_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from sentence_transformers import SentenceTransformer

                    self._model = SentenceTransformer(self.model_name)
                    # Renamed in sentence-transformers 6; keep both paths working.
                    getter = getattr(self._model, "get_embedding_dimension", None) or (
                        self._model.get_sentence_embedding_dimension
                    )
                    self.dim = int(getter())
        return self._model

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim or 384), dtype=np.float32)
        model = self._ensure_model()
        vectors = model.encode(
            list(texts),
            batch_size=self.batch_size,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return np.asarray(vectors, dtype=np.float32)


def sentence_transformers_available() -> bool:
    try:
        import sentence_transformers  # noqa: F401
    except Exception:
        return False
    return True


def get_provider(kind: str = "auto", *, model_name: str = DEFAULT_LOCAL_MODEL) -> EmbeddingProvider:
    """Resolve a provider name.

    ``auto`` prefers the real model and silently degrades to hashing so that a core
    install still serves hybrid search instead of erroring.
    """
    kind = (kind or "auto").lower()
    if kind in {"local", "sentence-transformers", "st"}:
        return SentenceTransformerProvider(model_name)
    if kind == "hashing":
        return HashingEmbeddingProvider()
    if kind == "auto":
        if sentence_transformers_available():
            return SentenceTransformerProvider(model_name)
        return HashingEmbeddingProvider()
    raise ValueError(f"Unknown embedding provider: {kind}")


class EmbeddingCache:
    """Disk-backed vector cache keyed by provider name + text hash.

    One ``.npz`` of stacked vectors plus a json key index per provider. Reads are a
    dict lookup; writes are appended and flushed once per ``encode`` batch.
    """

    def __init__(self, provider: EmbeddingProvider, cache_dir: Optional[Path] = None) -> None:
        self.provider = provider
        self.cache_dir = Path(cache_dir or DEFAULT_CACHE_DIR)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", provider.name)
        self.vectors_path = self.cache_dir / f"{safe_name}.npz"
        self.keys_path = self.cache_dir / f"{safe_name}.keys.json"
        self._keys: Dict[str, int] = {}
        self._vectors: Optional[np.ndarray] = None
        self._dirty = False
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if self.keys_path.exists() and self.vectors_path.exists():
            try:
                self._keys = json.loads(self.keys_path.read_text(encoding="utf-8"))
                with np.load(self.vectors_path) as payload:
                    self._vectors = payload["vectors"].astype(np.float32)
            except Exception:
                # A corrupt cache is never fatal; recompute instead.
                self._keys = {}
                self._vectors = None

    def _hash(self, text: str) -> str:
        return hashlib.sha256(f"{self.provider.name}\x00{text}".encode("utf-8")).hexdigest()

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            dim = self.provider.dim or (self._vectors.shape[1] if self._vectors is not None else 384)
            return np.zeros((0, dim), dtype=np.float32)

        keys = [self._hash(text) for text in texts]
        missing_order: List[str] = []
        missing_texts: List[str] = []
        seen = set()
        for key, text in zip(keys, texts):
            if key in self._keys or key in seen:
                continue
            seen.add(key)
            missing_order.append(key)
            missing_texts.append(text)

        if missing_texts:
            fresh = self.provider.encode(missing_texts)
            with self._lock:
                if self._vectors is None or self._vectors.size == 0:
                    self._vectors = fresh.copy()
                    start = 0
                else:
                    start = self._vectors.shape[0]
                    self._vectors = np.vstack([self._vectors, fresh])
                for offset, key in enumerate(missing_order):
                    self._keys[key] = start + offset
                self._dirty = True

        assert self._vectors is not None
        rows = [self._keys[key] for key in keys]
        return self._vectors[rows]

    def flush(self) -> None:
        with self._lock:
            if not self._dirty or self._vectors is None:
                return
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(self.vectors_path, vectors=self._vectors)
            self.keys_path.write_text(json.dumps(self._keys), encoding="utf-8")
            self._dirty = False

    @property
    def size(self) -> int:
        return len(self._keys)


class CachedEmbedder:
    """Provider + cache pairing used by the index and the eval harness."""

    def __init__(self, kind: str = "auto", *, cache_dir: Optional[Path] = None, model_name: str = DEFAULT_LOCAL_MODEL) -> None:
        self.provider = get_provider(kind, model_name=model_name)
        self.cache = EmbeddingCache(self.provider, cache_dir=cache_dir)

    @property
    def name(self) -> str:
        return self.provider.name

    @property
    def dim(self) -> int:
        return self.provider.dim

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        """Cached: used for corpus chunks, which are re-encoded across runs."""
        return self.cache.encode(texts)

    def encode_query(self, text: str) -> np.ndarray:
        """Uncached, deliberately.

        Caching a query vector would make the second measurement of the same query
        ~15x faster than the first and report a latency no real user ever sees. A
        query is one short encode, so there is nothing worth caching here anyway.
        """
        return self.provider.encode([text])[0]

    def encode_one(self, text: str) -> np.ndarray:
        return self.encode([text])[0]

    def flush(self) -> None:
        self.cache.flush()
