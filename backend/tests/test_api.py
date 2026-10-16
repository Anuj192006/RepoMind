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
