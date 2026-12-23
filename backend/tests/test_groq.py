"""The Groq rerank call, exercised against a mocked transport (no network)."""

from __future__ import annotations

import json

import httpx
import pytest

import main

# Groq shut these down for free and developer tiers on 2026-08-16.
SHUT_DOWN_MODELS = {"llama-3.1-8b-instant", "llama-3.3-70b-versatile"}


def _candidate() -> dict:
    return {
        "id": "auth/login.ts:1-9:login",
        "file_name": "login.ts",
        "path": "auth/login.ts",
        "symbol_name": "login",
        "symbol_kind": "function",
        "start_line": 1,
        "end_line": 9,
        "language": "typescript",
        "preview": "export async function login() {}",
        "content": "export async function login() {}",
        "local_score": 1.0,
    }


@pytest.fixture
def captured_requests(monkeypatch):
    """Route main's httpx.AsyncClient through a MockTransport that echoes a valid rerank."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        c = _candidate()
        content = json.dumps(
            {
                "results": [
                    {
                        "filePath": c["path"],
                        "symbolName": c["symbol_name"],
                        "startLine": c["start_line"],
                        "endLine": c["end_line"],
                        "confidence": 0.9,
                        "reason": "defines login",
                    }
                ]
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", client_factory)
    return seen


def test_default_model_is_one_groq_still_serves_on_the_free_tier():
    assert main.DEFAULT_GROQ_MODEL == "openai/gpt-oss-20b"
    assert main.DEFAULT_GROQ_MODEL not in SHUT_DOWN_MODELS


async def test_rerank_request_names_the_configured_model(captured_requests):
    result = await main.rerank_with_groq("where is login", "test-key", [_candidate()])

    assert len(captured_requests) == 1
    body = json.loads(captured_requests[0].content)
    assert body["model"] == main.GROQ_MODEL
    assert captured_requests[0].headers["authorization"] == "Bearer test-key"
    assert result.ai_error is None
    assert [r.path for r in result.results] == ["auth/login.ts"]
