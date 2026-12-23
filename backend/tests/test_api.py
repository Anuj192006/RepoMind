"""Endpoint-level tests against the real FastAPI app."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    import main

    with TestClient(main.app) as test_client:
        yield test_client


class TestHealth:
    def test_reports_index_and_retrieval_state(self, client):
        payload = client.get("/api/health").json()
        assert payload["status"] == "healthy"
        assert payload["indexed_chunks"] > 0
        assert payload["retrieval_config"]
        assert "vector_search" in payload
        assert payload["index_status"]["status"] == "ready"

    def test_unprefixed_route_also_works(self, client):
        assert client.get("/health").status_code == 200

    def test_reports_chunker_and_which_grammars_loaded(self, client):
        """ast silently falls back to legacy per file when a grammar fails to load,
        so health must say whether the grammars actually loaded on this host."""
        import main

        chunker = client.get("/api/health").json()["chunker"]
        assert chunker["name"] == main.CHUNKER
        assert chunker["grammars"] == {"python": True, "javascript": True, "typescript": True, "tsx": True}


class TestGrammarStatus:
    def test_a_grammar_that_failed_to_load_reports_false(self, monkeypatch):
        import chunking

        monkeypatch.setattr(chunking, "_PARSER_CACHE", {})
        monkeypatch.setattr(chunking, "_LOAD_FAILED", {"python": "No module named tree_sitter_python"})
        status = chunking.grammar_status()
        assert status["python"] is False
        assert status["javascript"] is True

    def test_ast_with_a_missing_grammar_is_degraded(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "CHUNKER", "ast")
        monkeypatch.setattr(main, "grammar_status", lambda: {"python": False, "javascript": True})
        payload = client.get("/api/health").json()
        assert payload["status"] == "degraded"
        assert any("python" in w for w in payload["warnings"])

    def test_legacy_does_not_need_grammars(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "CHUNKER", "legacy")
        monkeypatch.setattr(main, "grammar_status", lambda: {"python": False})
        assert client.get("/api/health").json()["status"] == "healthy"


class TestTree:
    def test_returns_the_fixture_tree(self, client):
        tree = client.get("/api/tree").json()
        assert isinstance(tree, list) and tree
        names = {node["name"] for node in tree}
        assert "auth" in names or "api" in names


class TestFileContent:
    def test_serves_an_indexed_file(self, client):
        payload = client.get("/api/file-content", params={"path": "auth/login.ts"}).json()
        assert payload["path"] == "auth/login.ts"
        assert payload["language"] == "typescript"
        assert payload["content"].strip()

    def test_missing_file_is_404(self, client):
        assert client.get("/api/file-content", params={"path": "nope.ts"}).status_code == 404

    @pytest.mark.parametrize(
        "path",
        [
            "../../etc/passwd",
            "../main.py",
            "auth/../../../../../../etc/hosts",
        ],
    )
    def test_path_traversal_is_rejected(self, client, path):
        """Regression: `root / path` alone let a caller read outside the repo."""
        response = client.get("/api/file-content", params={"path": path})
        assert response.status_code in {400, 404}
        if response.status_code == 400:
            assert "escapes" in response.json()["detail"]

    @pytest.mark.parametrize("path", ["/etc/passwd", "/dev/zero", "/etc/hosts"])
    def test_absolute_paths_and_devices_are_rejected(self, client, path):
        """`root / "/etc/passwd"` is `/etc/passwd`; `/dev/zero` read forever on origin/main."""
        response = client.get("/api/file-content", params={"path": path})
        assert response.status_code == 400

    def test_nul_byte_is_a_400_not_a_crash(self, client):
        assert client.get("/api/file-content", params={"path": "auth/a\x00b.ts"}).status_code == 400

    def test_directory_is_404_without_leaking_server_paths(self, client):
        response = client.get("/api/file-content", params={"path": "auth"})
        assert response.status_code == 404
        assert "/" not in response.json()["detail"]


@pytest.fixture
def repo_root(monkeypatch, tmp_path):
    """Point file-content at a throwaway root so tests can place special files in it."""
    import main

    root = tmp_path / "repo"
    root.mkdir()
    (root / "ok.py").write_text("x = 1\n")
    (tmp_path / "outside.env").write_text("KEY=1\n")
    monkeypatch.setattr(main, "active_repo_path", lambda: root)
    return root


class TestFileContentSpecialFiles:
    def test_fifo_inside_the_root_is_refused_without_blocking(self, client, repo_root):
        import os

        os.mkfifo(repo_root / "pipe")
        assert client.get("/api/file-content", params={"path": "pipe"}).status_code == 404

    def test_symlink_to_dev_zero_is_rejected(self, client, repo_root):
        (repo_root / "zero").symlink_to("/dev/zero")
        assert client.get("/api/file-content", params={"path": "zero"}).status_code == 400

    def test_symlink_out_of_the_root_is_rejected(self, client, repo_root):
        (repo_root / "leak").symlink_to(repo_root.parent / "outside.env")
        assert client.get("/api/file-content", params={"path": "leak"}).status_code == 400

    def test_oversized_regular_file_is_refused(self, client, repo_root):
        """A zip bomb's padding file is a regular file inside the root: same DoS as /dev/zero."""
        import indexer

        with (repo_root / "pad.txt").open("wb") as handle:
            handle.truncate(indexer.MAX_FILE_SIZE_BYTES + 1)
        assert client.get("/api/file-content", params={"path": "pad.txt"}).status_code == 413

    def test_regular_file_is_served(self, client, repo_root):
        assert client.get("/api/file-content", params={"path": "ok.py"}).json()["content"] == "x = 1\n"


class TestFrontendRoutes:
    """The SPA fallback joined the URL path to dist/ unchecked: `/..%2f.env` served .env."""

    @pytest.fixture
    def spa(self, tmp_path):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import main

        dist = tmp_path / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<html>spa</html>")
        (dist / "favicon.svg").write_text("<svg/>")
        (tmp_path / ".env").write_text("GROQ_API_KEY=stand-in-secret\n")
        app = FastAPI()
        main.mount_frontend(app, dist)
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
    def test_empty_query_is_handled(self, client):
        payload = client.post("/api/search", json={"query": "   "}).json()
        assert payload["results"] == []
        assert "Enter a search query" in payload["message"]

    def test_returns_ranked_results_without_an_api_key(self, client):
        payload = client.post("/api/search", json={"query": "verify a jwt token"}).json()
        assert payload["results"]
        assert payload["used_ai"] is False
        assert "Groq API key" in payload["message"]

        top = payload["results"][0]
        for field in ("path", "symbol_kind", "start_line", "end_line", "score", "code"):
            assert field in top

    def test_results_are_capped(self, client):
        payload = client.post("/api/search", json={"query": "function"}).json()
        assert len(payload["results"]) <= 8

    def test_code_has_no_synthetic_context_header(self, client):
        """The context header is for retrieval; it must never reach the editor pane."""
        payload = client.post("/api/search", json={"query": "retry a payment"}).json()
        for item in payload["results"]:
            assert not item["code"].lstrip().startswith("// path:")
            assert not item["code"].lstrip().startswith("# path:")


class TestLocalResultConfidence:
    """Local results used to carry a "confidence" made by squeezing each score relative
    to the best one into 0.18-0.72, so the top local result always showed 72%,
    whatever it matched. BM25 scores are not probabilities, so local results carry no
    confidence; `score` is the raw local score, used only for ordering."""

    @staticmethod
    def _search(client, query):
        return client.post("/api/search", json={"query": query}).json()

    def test_local_results_have_no_confidence(self, client):
        results = self._search(client, "verify a jwt token")["results"]
        assert results
        assert all(result["source"] == "local" for result in results)
        assert all(result["confidence"] is None for result in results)

    def test_score_is_the_raw_local_score(self, client):
        results = self._search(client, "verify a jwt token")["results"]
        assert all(result["score"] == pytest.approx(result["local_score"]) for result in results)
        scores = [result["score"] for result in results]
        assert scores == sorted(scores, reverse=True)

    def test_top_result_is_not_pinned_to_a_fixed_number(self, client):
        tops = {self._search(client, query)["results"][0]["score"] for query in ("verify a jwt token", "retry with backoff")}
        assert 0.72 not in tops
        assert len(tops) == 2


class TestHybridWithoutSentenceTransformers:
    """`auto` used to fall back to hashing vectors when sentence-transformers was
    missing. Hybrid over hashing scores below bm25_only (hit@5 0.721 vs 0.756), so
    the server serves bm25_only and says so on /api/health (ADR 0004)."""

    @pytest.fixture
    def hybrid_server(self, monkeypatch):
        import main

        monkeypatch.setattr(main, "retrieval_config", main.get_config("hybrid", chunker="ast"))
        monkeypatch.setattr(main, "vector_status", {"enabled": True, "provider": None, "error": None})
        return main

    def test_auto_without_sentence_transformers_serves_bm25_only(self, hybrid_server, monkeypatch):
        main = hybrid_server
        monkeypatch.setattr(main, "EMBEDDING_PROVIDER", "auto")
        monkeypatch.setattr(main, "sentence_transformers_available", lambda: False)
        index = main.SearchIndex()

        main.prepare_vectors(index)

        assert main.vector_status["enabled"] is False
        assert "sentence-transformers" in main.vector_status["error"]
        assert main.effective_config().name == "bm25_only"
        assert index.vectors_ready is False  # nothing was embedded

    def test_health_warns_and_reports_degraded(self, client, hybrid_server, monkeypatch):
        main = hybrid_server
        monkeypatch.setattr(main, "EMBEDDING_PROVIDER", "auto")
        monkeypatch.setattr(main, "sentence_transformers_available", lambda: False)
        main.prepare_vectors(main.SearchIndex())

        payload = client.get("/api/health").json()
        assert payload["status"] == "degraded"
        assert payload["retrieval_config"] == "bm25_only"
        assert any("hybrid" in w and "bm25_only" in w for w in payload["warnings"])

    def test_explicit_hashing_is_still_an_opt_in(self, hybrid_server, monkeypatch):
        main = hybrid_server
        monkeypatch.setattr(main, "EMBEDDING_PROVIDER", "hashing")
        monkeypatch.setattr(main, "sentence_transformers_available", lambda: False)
        index = main.SearchIndex()
        index.set_chunks([main.build_index(main.DEFAULT_FIXTURES_PATH).chunks[0]])

        main.prepare_vectors(index)

        assert main.vector_status["enabled"] is True
        assert main.vector_status["provider"].startswith("hashing")
        assert main.effective_config().name == "hybrid"

    def test_reason_is_none_when_sentence_transformers_is_present(self, monkeypatch):
        import main

        monkeypatch.setattr(main, "sentence_transformers_available", lambda: True)
        assert main.vectors_unavailable_reason("auto") is None
        assert main.vectors_unavailable_reason("hashing") is None

    def test_default_server_has_no_warnings(self, client):
        payload = client.get("/api/health").json()
        assert payload["warnings"] == []


class TestShippedRetrievalDefaults:
    """The deployment target is Render's 512 MB free tier, so the shipped defaults
    are the best configuration that fits there. Since ADR 0002 the ast chunker
    peaks at ~368 MiB on fastapi then django in 512 MB, so it ships (ADR 0003).
    Vectors stay off: without sentence-transformers `hybrid` fuses hashing vectors
    that score below bm25_only (hit@5 0.721 vs 0.756), and torch does not fit."""

    def test_unset_environment_gives_the_512mb_configuration(self):
        import main

        assert main.retrieval_settings({}) == ("bm25_only", "ast")

    def test_blank_values_count_as_unset(self):
        import main

        env = {"REPOMIND_RETRIEVAL_CONFIG": "  ", "REPOMIND_CHUNKER": ""}
        assert main.retrieval_settings(env) == ("bm25_only", "ast")

    def test_shipped_default_uses_no_vectors(self):
        import main

        config_name, chunker = main.retrieval_settings({})
        config = main.get_config(config_name, chunker=chunker)
        assert config.use_vector is False
        assert config.rerank is False

    def test_local_override_is_respected(self):
        import main

        env = {"REPOMIND_RETRIEVAL_CONFIG": "hybrid", "REPOMIND_CHUNKER": "ast"}
        assert main.retrieval_settings(env) == ("hybrid", "ast")

    def test_unknown_chunker_fails_at_startup(self):
        """Previously any unknown value silently meant legacy."""
        import main

        with pytest.raises(ValueError, match="REPOMIND_CHUNKER"):
            main.retrieval_settings({"REPOMIND_CHUNKER": "AST"})

    def test_unknown_config_fails_at_startup(self):
        import main

        with pytest.raises(KeyError, match="hybird"):
            main.retrieval_settings({"REPOMIND_RETRIEVAL_CONFIG": "hybird"})


class TestIndexJobsDisabled:
    """index-jobs lets the caller choose the indexed root, and file-content's
    containment is relative to that root: pointing it at the project dir made
    `?path=.env` an in-root read. It is a local-dev feature, so it is off unless
    REPOMIND_ENABLE_INDEX_JOBS is set."""

    @pytest.mark.parametrize("value", [None, "", "0", "false", "no", "off", "maybe"])
    def test_flag_parses_to_off(self, value):
        import main

        env = {} if value is None else {"REPOMIND_ENABLE_INDEX_JOBS": value}
        assert main.index_jobs_enabled(env) is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_flag_parses_to_on(self, value):
        import main

        assert main.index_jobs_enabled({"REPOMIND_ENABLE_INDEX_JOBS": value}) is True

    @pytest.mark.parametrize(
        "method, url, body",
        [
            ("post", "/api/index-jobs", {"repoPath": "/tmp", "mode": "full"}),
            ("get", "/api/index-jobs", None),
            ("get", "/api/index-jobs/deadbeef", None),
            ("post", "/index-jobs", {"mode": "full"}),
        ],
    )
    def test_every_route_is_404_when_disabled(self, client, monkeypatch, method, url, body):
        import main

        monkeypatch.setattr(main, "INDEX_JOBS_ENABLED", False)
        kwargs = {"json": body} if body is not None else {}
        response = getattr(client, method)(url, **kwargs)
        assert response.status_code == 404

    def test_disabled_server_does_not_resume_persisted_jobs(self, monkeypatch):
        from fastapi.testclient import TestClient

        import main

        calls = []

        async def spy_start():
            calls.append(True)
            return []

        monkeypatch.setattr(main, "INDEX_JOBS_ENABLED", False)
        monkeypatch.setattr(main.index_queue, "start", spy_start)
        with TestClient(main.app):
            pass
        assert calls == []


class TestIndexJobs:
    def test_rejects_a_bad_mode(self, client):
        response = client.post("/api/index-jobs", json={"mode": "sideways"})
        assert response.status_code == 400

    def test_rejects_a_path_outside_the_allowed_roots(self, client):
        response = client.post("/api/index-jobs", json={"repoPath": "/etc"})
        assert response.status_code in {400, 403}

    def test_rejects_a_non_directory(self, client):
        response = client.post("/api/index-jobs", json={"repoPath": "/etc/hosts"})
        assert response.status_code == 400

    def test_incremental_requires_a_git_repo(self, client):
        import main

        response = client.post(
            "/api/index-jobs",
            json={"repoPath": str(main.DEFAULT_FIXTURES_PATH), "mode": "incremental"},
        )
        # fixtures/ is not its own git repo, so this cannot be an incremental job.
        assert response.status_code == 400

    def test_full_index_job_runs_and_is_pollable(self, client):
        import main

        created = client.post(
            "/api/index-jobs",
            json={"repoPath": str(main.DEFAULT_FIXTURES_PATH), "mode": "full", "force": True},
        )
        assert created.status_code == 200
        job = created.json()["job"]
        assert job["kind"] == "full"

        polled = client.get(f"/api/index-jobs/{job['id']}")
        assert polled.status_code == 200
        assert polled.json()["job"]["id"] == job["id"]

    def test_unknown_job_is_404(self, client):
        assert client.get("/api/index-jobs/deadbeef").status_code == 404

    def test_sha_mismatch_with_working_tree_is_refused(self, client, git_repo):
        git_repo.write("a.py", "def one(): return 1\n")
        first = git_repo.commit("first")
        git_repo.write("a.py", "def one(): return 2\n")
        git_repo.commit("second")

        response = client.post(
            "/api/index-jobs", json={"repoPath": str(git_repo.path), "targetSha": first}
        )
        assert response.status_code == 409
        assert "Check out the target commit" in response.json()["detail"]

    def test_resubmitting_at_the_same_sha_is_a_no_op(self, client, git_repo):
        """Regression: this used to fall through to a full re-index.

        Once the index is at the target commit, the diff is empty, so `auto` mode
        has nothing to do. It must not quietly rebuild from scratch.
        """
        git_repo.write("src/mod.py", "def only(): return 1\n")
        git_repo.commit("one")
        payload = {"repoPath": str(git_repo.path)}

        created = client.post("/api/index-jobs", json=payload)
        assert created.status_code == 200
        job_id = created.json()["job"]["id"]

        for _ in range(100):
            status = client.get(f"/api/index-jobs/{job_id}").json()["job"]["status"]
            if status in {"completed", "failed"}:
                break
        assert status == "completed"

        chunks = client.get("/api/health").json()["indexed_chunks"]

        repeat = client.post("/api/index-jobs", json=payload).json()
        assert repeat["created"] is False
        assert repeat["upToDate"] is True
        assert client.get("/api/health").json()["indexed_chunks"] == chunks

        client.get("/api/reset")

    def test_listing_returns_jobs(self, client):
        payload = client.get("/api/index-jobs").json()
        assert "jobs" in payload
        assert isinstance(payload["jobs"], list)


def _zip_bytes(members):
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _upload(client, data, name="proj.zip"):
    return client.post("/api/upload-repo", files={"file": (name, data, "application/zip")})


GOOD_ZIP = {"proj/src/handler.py": "def handle_upload(req):\n    return 1\n"}


class TestUploadLimits:
    """One request used to be able to take the 512 MB instance down (a 497 KB zip that
    expands to 500 MB), and a large upload blocked every other request while it was
    indexed. Every failure must also leave the sample repository loaded, because the
    index is still shared by all visitors."""

    @pytest.fixture(autouse=True)
    def _restore_sample(self, client):
        yield
        client.get("/api/reset")

    @staticmethod
    def _assert_sample_repo_loaded(client):
        import main

        health = client.get("/api/health").json()
        assert health["repo_path"] == str(main.DEFAULT_FIXTURES_PATH)
        assert health["indexed_chunks"] > 0

    def test_declared_body_over_the_cap_is_refused_before_reading(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "UPLOAD_LIMITS", main.UploadLimits(max_zip_bytes=1024))
        response = client.post(
            "/api/upload-repo",
            content=b"x" * 10,
            headers={"content-type": "multipart/form-data; boundary=x", "content-length": str(10 * 1024 * 1024)},
        )
        assert response.status_code == 413
        assert response.json() == {"detail": "Upload is over the 1 KiB limit"}

    @pytest.mark.parametrize("declared", [True, False])
    def test_413_carries_cors_headers(self, client, monkeypatch, declared):
        """The live frontend calls the API cross-origin. Without CORS headers on the 413,
        the browser hides it and the page reports a network error instead."""
        import main

        monkeypatch.setattr(main, "UPLOAD_LIMITS", main.UploadLimits(max_zip_bytes=1024))
        headers = {"content-type": "multipart/form-data; boundary=x", "origin": "https://frontend.example"}
        if declared:
            headers["content-length"] = str(10 * 1024 * 1024)
            body = b"x" * 10
        else:
            body = iter([b"x" * 16 * 1024] * 8)
        response = client.post("/api/upload-repo", content=body, headers=headers)
        assert response.status_code == 413
        assert response.headers.get("access-control-allow-origin") in {"*", "https://frontend.example"}

    def test_streamed_body_over_the_cap_is_cut_off(self, client, monkeypatch):
        """No Content-Length (chunked transfer): bytes are counted as they arrive."""
        import main

        monkeypatch.setattr(main, "UPLOAD_LIMITS", main.UploadLimits(max_zip_bytes=1024))

        def body():
            for _ in range(64):
                yield b"x" * 16 * 1024

        response = client.post(
            "/api/upload-repo", content=body(), headers={"content-type": "multipart/form-data; boundary=x"}
        )
        assert response.status_code == 413
        assert response.json() == {"detail": "Upload is over the 1 KiB limit"}

    def test_zip_over_the_byte_cap_is_413(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "UPLOAD_LIMITS", main.UploadLimits(max_zip_bytes=200))
        response = _upload(client, _zip_bytes({f"f{i}.py": f"x = {i}\n" * 50 for i in range(20)}))
        assert response.status_code == 413
        self._assert_sample_repo_loaded(client)

    def test_zip_bomb_is_413_and_sample_repo_survives(self, client, monkeypatch):
        import main

        monkeypatch.setattr(
            main, "UPLOAD_LIMITS", main.UploadLimits(max_total_bytes=256 * 1024, max_entry_bytes=200 * 1024)
        )
        bomb = _zip_bytes({f"b{i}.txt": b"\0" * (190 * 1024) for i in range(3)})
        assert len(bomb) < 4096
        response = _upload(client, bomb)
        assert response.status_code == 413
        assert response.json()["detail"] == "Archive is 570 KiB uncompressed; the limit is 256 KiB"
        self._assert_sample_repo_loaded(client)

    def test_unreadable_zip_is_400(self, client):
        response = _upload(client, b"PK not really a zip")
        assert response.status_code == 400
        self._assert_sample_repo_loaded(client)

    def test_too_many_chunks_is_413(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "MAX_INDEX_CHUNKS", 1)
        response = _upload(client, _zip_bytes({"p/a.py": "def a():\n    pass\n\n\ndef b():\n    pass\n"}))
        assert response.status_code == 413
        assert "chunks" in response.json()["detail"]
        self._assert_sample_repo_loaded(client)

    def test_indexing_past_its_deadline_is_504(self, client, monkeypatch):
        import main

        monkeypatch.setattr(main, "INDEX_TIMEOUT_SECONDS", -1)
        response = _upload(client, _zip_bytes(GOOD_ZIP))
        assert response.status_code == 504
        self._assert_sample_repo_loaded(client)

    def test_a_second_upload_while_indexing_is_409(self, client):
        import main

        assert main.INDEX_LOCK.acquire(blocking=False)
        try:
            response = _upload(client, _zip_bytes(GOOD_ZIP))
        finally:
            main.INDEX_LOCK.release()
        assert response.status_code == 409

    def test_unexpected_failure_does_not_leak_internals(self, client, monkeypatch):
        import main

        real_build_index = main.build_index

        def explode_on_uploads(path, **kwargs):
            if path != main.DEFAULT_FIXTURES_PATH:
                raise RuntimeError("boom at /opt/render/project/src/secret")
            return real_build_index(path, **kwargs)

        monkeypatch.setattr(main, "build_index", explode_on_uploads)
        response = _upload(client, _zip_bytes(GOOD_ZIP))
        assert response.status_code == 500
        assert "/opt" not in response.text and "boom" not in response.text
        assert "/opt" not in client.get("/api/health").text
        self._assert_sample_repo_loaded(client)

    def test_failed_restore_still_answers_cleanly(self, client, monkeypatch):
        import main

        def explode(*args, **kwargs):
            raise RuntimeError("boom at /opt/render/project/src/secret")

        monkeypatch.setattr(main, "build_index", explode)
        response = _upload(client, _zip_bytes(GOOD_ZIP))
        assert response.status_code == 500
        assert "boom" not in response.text

    def test_previous_upload_is_not_served_once_its_files_are_deleted(self, client, monkeypatch):
        """A re-upload deletes the previous upload's files before saving the new zip.
        Searches now run while an upload is in progress, so an index still pointing at
        those files would return results that cannot be opened."""
        import main

        assert client.post("/api/upload-repo", files={"file": ("a.zip", _zip_bytes(GOOD_ZIP), "application/zip")}).status_code == 200
        previous_dir = main.active_temp_dir
        seen = {}
        real_extract = main.extract_zip

        def recording_extract(*args, **kwargs):
            seen["previous_files_exist"] = previous_dir.exists()
            seen["served_chunks"] = len(main.ACTIVE_INDEX)
            seen["status"] = main.index_state["status"]
            return real_extract(*args, **kwargs)

        monkeypatch.setattr(main, "extract_zip", recording_extract)
        assert client.post("/api/upload-repo", files={"file": ("b.zip", _zip_bytes(GOOD_ZIP), "application/zip")}).status_code == 200
        assert seen == {"previous_files_exist": False, "served_chunks": 0, "status": "indexing"}

    async def test_indexing_does_not_block_other_requests(self, monkeypatch):
        """Before, health took 12.4 s to answer during a django upload."""
        import asyncio
        import time

        import httpx

        import main

        real_build_index = main.build_index

        def slow_build_index(*args, **kwargs):
            time.sleep(1.0)
            return real_build_index(*args, **kwargs)

        monkeypatch.setattr(main, "build_index", slow_build_index)
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            upload = asyncio.create_task(
                client.post("/api/upload-repo", files={"file": ("p.zip", _zip_bytes(GOOD_ZIP), "application/zip")})
            )
            await asyncio.sleep(0.2)
            started = time.perf_counter()
            health = await client.get("/api/health")
            health_seconds = time.perf_counter() - started
            assert not upload.done()
            assert (await upload).status_code == 200
            await client.get("/api/reset")
        assert health.status_code == 200
        assert health_seconds < 0.5


class TestReset:
    def test_reload_sample_repository(self, client):
        payload = client.get("/api/reset").json()
        assert "Sample repository" in payload["message"]
        assert client.get("/api/health").json()["indexed_chunks"] > 0


class TestUpload:
    def test_rejects_non_zip(self, client):
        response = client.post(
            "/api/upload-repo",
            files={"file": ("repo.tar.gz", b"not a zip", "application/gzip")},
        )
        assert response.status_code == 400

    def test_indexes_an_uploaded_zip(self, client, tmp_path):
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("proj/src/handler.py", "def handle_upload(req):\n    return 1\n")
            archive.writestr("proj/README.md", "# proj\n")
        buffer.seek(0)

        response = client.post(
            "/api/upload-repo",
            files={"file": ("proj.zip", buffer.getvalue(), "application/zip")},
        )
        assert response.status_code == 200
        assert response.json()["chunk_count"] > 0

        found = client.post("/api/search", json={"query": "handle an upload request"}).json()
        assert any("handler.py" in item["path"] for item in found["results"])

        client.get("/api/reset")
