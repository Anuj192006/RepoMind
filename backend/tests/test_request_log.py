"""Structured request logs: one line per request, an ID that ties lines together, stage
timings from worker threads, and nothing private."""

from __future__ import annotations

import json
import logging

import pytest

import repo_service
from conftest import upload
from request_log import JsonFormatter, logger

SECRET_KEY = "gsk_not-a-real-key"


@pytest.fixture
def log_lines():
    """Everything logged by the app, as parsed JSON."""
    lines: list[dict] = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(self.format(record)))

    handler = Capture()
    handler.setFormatter(JsonFormatter())
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield lines
    logger.removeHandler(handler)
    logger.setLevel(level)


def _requests(lines, path):
    return [line for line in lines if line["event"] == "request" and line["path"] == path]


def test_a_search_logs_one_line_with_its_id_and_stage_time(client, log_lines):
    response = client.post("/api/search", json={"query": "blueprint"})
    (line,) = _requests(log_lines, "/api/search")
    assert line["request_id"] == response.headers["x-request-id"]
    assert (line["method"], line["status"], line["level"]) == ("POST", 200, "info")
    assert 0 < line["stages"]["retrieve_ms"] <= line["duration_ms"]


def test_an_upload_times_each_stage(make_client, log_lines):
    upload(make_client(), {"p/a.py": "def a():\n    pass\n"})
    (line,) = _requests(log_lines, "/api/upload-repo")
    assert {"unpack_ms", "index_ms"} <= set(line["stages"])


def test_health_polls_are_debug_only(client, log_lines):
    client.get("/api/health")
    (line,) = _requests(log_lines, "/api/health")
    assert line["level"] == "debug"


def test_secrets_and_search_text_are_never_logged(make_client, log_lines, monkeypatch):
    async def fake_rerank(*args, **kwargs):
        from groq_client import GroqRankResult

        return GroqRankResult(results=[], ai_error="Groq timed out.")

    monkeypatch.setattr("routes.rerank_with_groq", fake_rerank)
    client = make_client()
    session = upload(client, {"p/a.py": "def a():\n    pass\n"}).json()["session"]
    headers = {"X-RepoMind-Session": session}
    client.post("/api/search", json={"query": "private-question", "groqApiKey": SECRET_KEY}, headers=headers)
    client.get("/api/file-content", params={"path": "private-file.py"}, headers=headers)
    logged = json.dumps(log_lines)
    assert len(log_lines) >= 3
    for secret in (session, SECRET_KEY, "private-question", "private-file"):
        assert secret not in logged


def test_a_crash_is_logged_in_full_but_answered_without_details(make_client, log_lines, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom at /opt/render/secret")

    client = make_client()
    monkeypatch.setattr(repo_service, "build_index", explode)
    response = upload(client, {"p/a.py": "def a():\n    pass\n"})
    assert "boom" not in response.text
    crash = next(line for line in log_lines if "exception" in line)
    assert "boom at /opt/render/secret" in crash["exception"]
    assert crash["request_id"] == response.headers["x-request-id"]


def test_an_unhandled_error_is_a_json_500_with_cors_and_an_id(make_client, log_lines):
    from fastapi.testclient import TestClient

    client = make_client()
    client.app.state.service.demo.index = None  # nothing handles this
    lenient = TestClient(client.app, raise_server_exceptions=False)
    response = lenient.post("/api/search", json={"query": "x"}, headers={"origin": "https://a.example"})
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert response.headers["access-control-allow-origin"] == "*"
    assert _requests(log_lines, "/api/search")[0]["request_id"] == response.headers["x-request-id"]


def test_every_error_detail_is_text(client):
    """The frontend shows ``detail`` as is; FastAPI's default 422 sends a list."""
    response = client.post("/api/search", json={"query": "x" * 501})
    assert response.status_code == 422
    assert response.json() == {"detail": "query: String should have at most 500 characters"}
