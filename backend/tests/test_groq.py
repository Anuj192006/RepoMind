"""The Groq rerank call, exercised against a mocked transport (no network)."""

from __future__ import annotations

import json

import httpx
import pytest

import groq_client
from settings import DEFAULT_GROQ_MODEL, Settings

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
    """Route the client's httpx.AsyncClient through a MockTransport that echoes a valid rerank."""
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

    monkeypatch.setattr(groq_client.httpx, "AsyncClient", client_factory)
    return seen


def test_default_model_is_one_groq_still_serves_on_the_free_tier():
    assert DEFAULT_GROQ_MODEL == "openai/gpt-oss-20b"
    assert DEFAULT_GROQ_MODEL not in SHUT_DOWN_MODELS


async def test_rerank_request_names_the_configured_model(captured_requests):
    result = await groq_client.rerank_with_groq(
        "where is login", "test-key", [_candidate()], model=Settings().groq_model
    )

    assert len(captured_requests) == 1
    body = json.loads(captured_requests[0].content)
    assert body["model"] == Settings().groq_model
    assert captured_requests[0].headers["authorization"] == "Bearer test-key"
    assert result.ai_error is None
    assert [r.path for r in result.results] == ["auth/login.ts"]


@pytest.mark.parametrize("line", ["x = compute(a, b)\n", '\t"quoted"\t"text"\n'])
def test_payload_fits_the_free_tier_token_limit(line):
    """25 full chunks came to about 15,700 tokens against a limit of 8,000 a minute, so
    a free key was refused on every search of a real repository."""
    candidates = [{**_candidate(), "content": line * 500} for _ in range(25)]
    payload = groq_client.build_candidate_payload(candidates)
    assert len(payload) == 25
    assert all(item["code"] for item in payload)
    assert len(json.dumps(payload)) <= groq_client.MAX_CANDIDATES_CHARS


def test_short_chunks_are_sent_whole():
    assert groq_client.build_candidate_payload([_candidate()])[0]["code"] == _candidate()["content"]
