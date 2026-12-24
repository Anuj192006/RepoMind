"""Request and response bodies."""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class SearchQuery(BaseModel):
    # The fuzzy pass diffs the query against chunk text, so its length costs CPU.
    query: str = Field(max_length=500)
    groqApiKey: Optional[str] = Field(None, max_length=200)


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


class RepoInfo(BaseModel):
    name: str
    source: str  # "demo" | "upload"
    chunk_count: int


class UploadResponse(BaseModel):
    message: str
    chunk_count: int
    # Names this repository on later requests, in the X-RepoMind-Session header.
    session: str
    repo: RepoInfo
