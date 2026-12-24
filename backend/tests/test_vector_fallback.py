"""`auto` used to fall back to hashing vectors when sentence-transformers was missing.
Hybrid over hashing scores below bm25_only (hit@5 0.721 vs 0.756), so the server serves
bm25_only and says so on /api/health (ADR 0004)."""

from __future__ import annotations

import pytest

import repo_service


@pytest.fixture
def no_sentence_transformers(monkeypatch):
    monkeypatch.setattr(repo_service, "sentence_transformers_available", lambda: False)


def test_auto_serves_bm25_only_and_health_says_why(make_client, no_sentence_transformers):
    client = make_client(retrieval_config_name="hybrid", embedding_provider="auto")
    payload = client.get("/api/health").json()
    assert payload["status"] == "degraded"
    assert payload["retrieval_config"] == "bm25_only"
    assert payload["vector_search"]["enabled"] is False
    assert any("hybrid" in warning and "sentence-transformers" in warning for warning in payload["warnings"])
    assert client.app.state.service.demo.index.vectors_ready is False


def test_explicit_hashing_is_still_an_opt_in(make_client, no_sentence_transformers):
    client = make_client(retrieval_config_name="hybrid", embedding_provider="hashing")
    payload = client.get("/api/health").json()
    assert payload["status"] == "healthy"
    assert payload["retrieval_config"] == "hybrid"
    assert payload["vector_search"]["provider"].startswith("hashing")
    results = client.post("/api/search", json={"query": "register a blueprint"}).json()["results"]
    assert results


def test_no_reason_when_sentence_transformers_is_present(monkeypatch):
    monkeypatch.setattr(repo_service, "sentence_transformers_available", lambda: True)
    assert repo_service.vectors_unavailable_reason("auto") is None
    assert repo_service.vectors_unavailable_reason("hashing") is None
