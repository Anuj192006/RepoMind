"""Every environment variable the server reads, typed and validated at startup.

(``embeddings.py`` also reads its model name and cache location, because the eval
harness uses it without the server.)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Literal

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from search_index import RetrievalConfig, get_config

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent

load_dotenv(PROJECT_ROOT / ".env")

# Groq shut llama-3.1-8b-instant down for free and developer tiers on 2026-08-16 and
# names openai/gpt-oss-20b as its replacement.
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore", populate_by_name=True)

    # The best configuration that fits the 512 MB deployment (docs/adr/0001, 0003), not
    # the best-scoring one. Local work opts in to hybrid + MiniLM.
    retrieval_config_name: Literal[
        "bm25_only", "vector_only", "hybrid", "hybrid_weighted", "hybrid_rerank"
    ] = Field("bm25_only", validation_alias="REPOMIND_RETRIEVAL_CONFIG")
    chunker: Literal["ast", "legacy"] = Field("ast", validation_alias="REPOMIND_CHUNKER")
    embedding_provider: Literal["auto", "local", "hashing"] = Field(
        "auto", validation_alias="REPOMIND_EMBEDDING_PROVIDER"
    )
    groq_model: str = Field(DEFAULT_GROQ_MODEL, validation_alias="GROQ_MODEL")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field("INFO", validation_alias="REPOMIND_LOG_LEVEL")
    cors_allow_origins: str = Field("*", validation_alias="CORS_ALLOW_ORIGINS")

    # Memory for all visitors' repositories together, in chunks of typical size
    # (docs/adr/0008-per-visitor-repositories.md): at most 171 MiB of chunks.
    budget_chunks: int = Field(50_000, gt=0, validation_alias="REPOMIND_BUDGET_CHUNKS")
    # Bounds disk: each repository keeps up to 150 MiB of extracted files.
    max_visitor_repos: int = Field(20, gt=0, validation_alias="REPOMIND_MAX_VISITOR_REPOS")
    # Below the frontend's 180 s upload timeout, so the server answers first.
    index_timeout_seconds: float = Field(150, validation_alias="REPOMIND_INDEX_TIMEOUT")

    # Index jobs let the caller choose which directory is served. Local use only.
    enable_index_jobs: bool = Field(False, validation_alias="REPOMIND_ENABLE_INDEX_JOBS")
    allowed_index_roots: str = Field("", validation_alias="REPOMIND_ALLOWED_INDEX_ROOTS")
    index_state_dir: Path = Field(
        PROJECT_ROOT / ".repomind_index", validation_alias="REPOMIND_STATE_DIR"
    )
    index_batch_size: int = Field(25, gt=0, validation_alias="REPOMIND_INDEX_BATCH")

    @property
    def retrieval_config(self) -> RetrievalConfig:
        return get_config(self.retrieval_config_name, chunker=self.chunker)

    @property
    def cors_origins(self) -> List[str]:
        return [origin.strip() for origin in self.cors_allow_origins.split(",") if origin.strip()] or ["*"]

    @property
    def extra_index_roots(self) -> List[Path]:
        entries = self.allowed_index_roots.split(os.pathsep)
        return [Path(entry).expanduser().resolve() for entry in entries if entry.strip()]
