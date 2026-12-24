"""Endpoint-level tests against the real FastAPI app."""

from __future__ import annotations

import asyncio
import io
import json
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import repo_service
import routes
from conftest import upload, zip_bytes
from indexer import MAX_FILE_SIZE_BYTES
from main import create_app, mount_frontend
from settings import Settings
from uploads import UploadLimits

GOOD_ZIP = {"proj/src/handler.py": "def handle_upload(req):\n    return 1\n"}


class TestHealth:
    def test_default_server_is_healthy(self, client):
        payload = client.get("/api/health").json()
        assert payload["status"] == "healthy"
        assert payload["warnings"] == []
        assert payload["retrieval_config"] == "bm25_only"
        assert payload["demo_repo"]["name"] == "flask-3.0.3"
        assert payload["indexing"] is False

    def test_unprefixed_route_also_works(self, client):
        """The Vercel frontend calls the API without /api."""
        assert client.get("/health").status_code == 200

    def test_does_not_leak_server_paths(self, client):
        assert "/" not in json.dumps(client.get("/api/health").json()["demo_repo"])
        assert "repo_path" not in client.get("/api/health").text

    def test_reports_chunker_and_which_grammars_loaded(self, client):
        """ast silently falls back to legacy per file when a grammar fails to load,
        so health must say whether the grammars actually loaded on this host."""
        chunker = client.get("/api/health").json()["chunker"]
        assert chunker["name"] == Settings().chunker
        assert chunker["grammars"] == {"python": True, "javascript": True, "typescript": True, "tsx": True}

    @pytest.mark.parametrize("chunker, status", [("ast", "degraded"), ("legacy", "healthy")])
    def test_a_missing_grammar_degrades_only_the_ast_chunker(self, make_client, monkeypatch, chunker, status):
        monkeypatch.setattr(routes, "grammar_status", lambda: {"python": False, "javascript": True})
        payload = make_client(chunker=chunker).get("/api/health").json()
        assert payload["status"] == status
        assert any("python" in warning for warning in payload["warnings"]) == (chunker == "ast")

    def test_missing_demo_is_reported_and_uploads_still_work(self, make_client, monkeypatch):
        def explode(*args, **kwargs):
            raise OSError("no such file /opt/render/x")

        monkeypatch.setattr(repo_service, "load_demo_index", explode)
        client = make_client()
        health = client.get("/api/health")
        assert health.json()["status"] == "degraded"
        assert "/opt" not in health.text
        assert client.post("/api/search", json={"query": "x"}).status_code == 503
        assert upload(client, GOOD_ZIP).status_code == 200


class TestGrammarStatus:
    def test_a_grammar_that_failed_to_load_reports_false(self, monkeypatch):
        import chunking

        monkeypatch.setattr(chunking, "_PARSER_CACHE", {})
        monkeypatch.setattr(chunking, "_LOAD_FAILED", {"python": "No module named tree_sitter_python"})
        status = chunking.grammar_status()
        assert status["python"] is False
        assert status["javascript"] is True


class TestFileContent:
    def test_tree_paths_can_be_opened(self, client):
        tree = client.get("/api/tree").json()
        assert {"src", "tests"} <= {node["name"] for node in tree}
        payload = client.get("/api/file-content", params={"path": "src/flask/sessions.py"}).json()
        assert payload["language"] == "python"
        assert "class SecureCookieSessionInterface" in payload["content"]

    @pytest.mark.parametrize("path", ["nope.ts", "src"])
    def test_missing_files_and_directories_are_404(self, client, path):
        response = client.get("/api/file-content", params={"path": path})
        assert response.status_code == 404
        assert "/" not in response.json()["detail"]

    @pytest.mark.parametrize(
        "path",
        [
            "../../etc/passwd",
            "../main.py",
            "src/../../../../../../etc/hosts",
            "/etc/passwd",  # root / "/etc/passwd" is /etc/passwd
            "/dev/zero",  # read forever, once
            "src/a\x00b.py",
        ],
    )
    def test_paths_outside_the_repository_are_400(self, client, path):
        response = client.get("/api/file-content", params={"path": path})
        assert response.status_code == 400
        assert "escapes" in response.json()["detail"]


class TestFileContentSpecialFiles:
    @pytest.fixture
    def served(self, make_client, tmp_path):
        """A client whose repository root is a throwaway directory."""
        root = tmp_path / "repo"
        root.mkdir()
        (root / "ok.py").write_text("x = 1\n")
        (tmp_path / "outside.env").write_text("KEY=1\n")
        client = make_client()
        client.app.state.service.demo.root = root
        return client, root

    @staticmethod
    def _get(client, path):
        return client.get("/api/file-content", params={"path": path})

    def test_fifo_inside_the_root_is_refused_without_blocking(self, served):
        import os

        client, root = served
        os.mkfifo(root / "pipe")
        assert self._get(client, "pipe").status_code == 404

    @pytest.mark.parametrize("target", ["/dev/zero", "../outside.env"])
    def test_symlink_out_of_the_root_is_rejected(self, served, target):
        client, root = served
        (root / "link").symlink_to(target)
        assert self._get(client, "link").status_code == 400

    def test_oversized_regular_file_is_refused(self, served):
        """A zip bomb's padding file is a regular file inside the root: same DoS as /dev/zero."""
        client, root = served
        with (root / "pad.txt").open("wb") as handle:
            handle.truncate(MAX_FILE_SIZE_BYTES + 1)
        assert self._get(client, "pad.txt").status_code == 413

    def test_regular_file_is_served(self, served):
        assert self._get(served[0], "ok.py").json()["content"] == "x = 1\n"


class TestFrontendRoutes:
    """The SPA fallback joined the URL path to dist/ unchecked: `/..%2f.env` served .env."""

    @pytest.fixture
    def spa(self, tmp_path):
        dist = tmp_path / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<html>spa</html>")
        (dist / "favicon.svg").write_text("<svg/>")
        (tmp_path / ".env").write_text("GROQ_API_KEY=stand-in-secret\n")
        app = FastAPI()
        mount_frontend(app, dist)
        return TestClient(app)

    def test_serves_a_real_file_from_dist(self, spa):
        assert spa.get("/favicon.svg").text == "<svg/>"

    def test_unknown_route_falls_back_to_index(self, spa):
        assert spa.get("/some/client/route").text == "<html>spa</html>"

    # A bare "//etc/hosts" is a scheme-relative URL (host "etc") to httpx, so the
    # absolute-path case needs the full URL to keep the double slash in the path.
    @pytest.mark.parametrize(
        "raw_path",
        ["/..%2f.env", "/%2e%2e/.env", "/%2e%2e%2f.env", "http://testserver//etc/hosts"],
    )
    def test_traversal_out_of_dist_is_refused(self, spa, raw_path):
        response = spa.get(raw_path)
        assert response.status_code == 404
        assert "stand-in-secret" not in response.text
        assert "localhost" not in response.text  # /etc/hosts


class TestSearch:
    @staticmethod
    def _search(client, query):
        return client.post("/api/search", json={"query": query}).json()

    def test_empty_query_is_handled(self, client):
        payload = self._search(client, "   ")
        assert payload["results"] == []
        assert "Enter a search query" in payload["message"]

    def test_a_very_long_query_is_refused(self, client):
        """The fuzzy pass diffs the query against chunk text: its length costs CPU."""
        assert client.post("/api/search", json={"query": "x" * 501}).status_code == 422

    def test_demo_answers_without_an_upload_or_a_key(self, client):
        payload = self._search(client, "where is the session cookie signed")
        assert any(result["path"] == "src/flask/sessions.py" for result in payload["results"])
        assert payload["used_ai"] is False
        # Reranking is opt-in, so its absence is not something to warn about.
        assert payload["message"] is None

    def test_code_has_no_synthetic_context_header(self, client):
        """The context header is for retrieval; it must never reach the editor pane."""
        for item in self._search(client, "register a blueprint")["results"]:
            assert not item["code"].lstrip().startswith(("// path:", "# path:"))

    def test_local_results_have_a_score_but_no_confidence(self, client):
        """The old "confidence" squeezed scores into 0.18-0.72, so the best local result
        always showed 72%. A BM25 score orders results; it is not a probability."""
        results = self._search(client, "load config from a file")["results"]
        assert results and all(result["source"] == "local" for result in results)
        assert all(result["confidence"] is None for result in results)
        scores = [result["score"] for result in results]
        assert scores == sorted(scores, reverse=True)
        assert scores == [result["local_score"] for result in results]

    def test_explanation_names_the_words_that_matched(self, client):
        results = self._search(client, "register a blueprint")["results"]
        assert results[0]["explanation"] == "Matched in the name: blueprint, register."


class TestUploadLimits:
    """One request used to be able to take the 512 MB instance down (a 497 KB zip that
    expands to 500 MB), and a large upload blocked every other request while it was
    indexed. A refused upload must leave everything else as it was."""

    @staticmethod
    def _assert_nothing_loaded(client):
        health = client.get("/api/health").json()
        assert health["visitor_repos"]["loaded"] == 0
        assert health["indexing"] is False
        assert client.get("/api/repo").json()["source"] == "demo"

    @pytest.mark.parametrize("declared", [True, False])
    def test_body_over_the_cap_is_cut_off(self, make_client, declared):
        """With a Content-Length it is refused unread; without one, counted as it comes.
        The live frontend is cross-origin: without CORS headers on the 413 the browser
        hides it and the page reports a network error instead."""
        client = make_client(upload_limits=UploadLimits(max_zip_bytes=1024))
        headers = {"content-type": "multipart/form-data; boundary=x", "origin": "https://frontend.example"}
        if declared:
            headers["content-length"] = str(10 * 1024 * 1024)
        body = b"x" * 10 if declared else iter([b"x" * 16 * 1024] * 64)
        response = client.post("/api/upload-repo", content=body, headers=headers)
        assert response.status_code == 413
        assert response.json() == {"detail": "Upload is over the 1 KiB limit"}
        assert response.headers["access-control-allow-origin"] == "*"

    def test_zip_over_the_byte_cap_is_413(self, make_client):
        client = make_client(upload_limits=UploadLimits(max_zip_bytes=200))
        response = upload(client, {f"f{i}.py": f"x = {i}\n" * 50 for i in range(20)})
        assert response.status_code == 413
        self._assert_nothing_loaded(client)

    def test_zip_bomb_is_413(self, make_client):
        client = make_client(upload_limits=UploadLimits(max_total_bytes=256 * 1024, max_entry_bytes=200 * 1024))
        bomb = zip_bytes({f"b{i}.json": b"\0" * (190 * 1024) for i in range(3)})
        assert len(bomb) < 4096
        response = upload(client, bomb)
        assert response.status_code == 413
        assert response.json()["detail"] == "Archive is 570 KiB uncompressed; the limit is 256 KiB"
        self._assert_nothing_loaded(client)

    def test_unreadable_zip_is_400(self, make_client):
        client = make_client()
        assert upload(client, b"PK not really a zip").status_code == 400
        self._assert_nothing_loaded(client)

    def test_only_zips_are_accepted(self, client):
        response = client.post(
            "/api/upload-repo", files={"file": ("repo.tar.gz", b"not a zip", "application/gzip")}
        )
        assert response.status_code == 400

    def test_repository_over_the_budget_is_413(self, make_client):
        client = make_client(budget_chunks=1)
        response = upload(client, {"p/a.py": "def a():\n    pass\n\n\ndef b():\n    pass\n"})
        assert response.status_code == 413
        assert "too large" in response.json()["detail"]
        self._assert_nothing_loaded(client)

    def test_indexing_past_its_deadline_is_504(self, make_client):
        client = make_client(index_timeout_seconds=-1)
        assert upload(client, GOOD_ZIP).status_code == 504
        self._assert_nothing_loaded(client)

    def test_unexpected_failure_does_not_leak_internals(self, make_client, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("boom at /opt/render/project/src/secret")

        client = make_client()
        monkeypatch.setattr(repo_service, "build_index", explode)
        response = upload(client, GOOD_ZIP)
        assert response.status_code == 500
        assert response.json() == {"detail": "Indexing failed."}
        self._assert_nothing_loaded(client)

    async def test_indexing_does_not_block_other_requests(self, monkeypatch):
        """Before, health took 12.4 s to answer during a django upload."""
        real_build_index = repo_service.build_index

        def slow_build_index(*args, **kwargs):
            time.sleep(0.8)
            return real_build_index(*args, **kwargs)

        monkeypatch.setattr(repo_service, "build_index", slow_build_index)
        app: FastAPI = create_app()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

                def post_zip():
                    files = {"file": ("p.zip", io.BytesIO(zip_bytes(GOOD_ZIP)), "application/zip")}
                    return client.post("/api/upload-repo", files=files)

                first = asyncio.create_task(post_zip())
                await asyncio.sleep(0.2)
                started = time.perf_counter()
                health = await client.get("/api/health")
                search = await client.post("/api/search", json={"query": "blueprint"})
                elapsed = time.perf_counter() - started
                second = await post_zip()
                assert not first.done()
                assert (await first).status_code == 200
        assert health.json()["indexing"] is True
        assert search.json()["results"]
        assert elapsed < 0.4
        assert second.status_code == 409
