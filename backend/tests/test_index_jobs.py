"""POST /api/index-jobs: indexing a local checkout by path."""

from __future__ import annotations

import time

import pytest
from conftest import SAMPLE_REPO


@pytest.fixture
def jobs_client(make_client, tmp_path):
    return make_client(enable_index_jobs=True, index_state_dir=tmp_path / "state")


def _finish(client, job_id: str) -> dict:
    for _ in range(200):
        job = client.get(f"/api/index-jobs/{job_id}").json()["job"]
        if job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


@pytest.mark.parametrize(
    "method, url",
    [
        ("post", "/api/index-jobs"),
        ("get", "/api/index-jobs"),
        ("get", "/api/index-jobs/x"),
        ("post", "/index-jobs"),
    ],
)
def test_routes_do_not_exist_unless_enabled(client, method, url):
    """The caller picks the served directory: pointed at the project, that serves .env."""
    assert getattr(client, method)(url).status_code == 404
    assert not hasattr(client.app.state, "index_queue")


@pytest.mark.parametrize(
    "body, status",
    [
        ({"mode": "sideways"}, 422),
        ({"repoPath": "/etc"}, 403),
        ({"repoPath": "/etc/hosts"}, 400),
    ],
)
def test_bad_requests_are_refused(jobs_client, body, status):
    assert jobs_client.post("/api/index-jobs", json=body).status_code == status


def test_incremental_needs_an_indexed_git_repo(jobs_client, git_repo, tmp_path):
    git_repo.write("a.py", "def one(): return 1\n")
    sha = git_repo.commit("first")
    plain = tmp_path / "plain"
    plain.mkdir()
    for path, base in ((plain, None), (git_repo.path, None), (git_repo.path, sha)):
        body = {"repoPath": str(path), "mode": "incremental", "baseSha": base}
        assert jobs_client.post("/api/index-jobs", json=body).status_code == 400


def test_full_job_replaces_the_default_repository(jobs_client):
    created = jobs_client.post("/api/index-jobs", json={"repoPath": str(SAMPLE_REPO), "mode": "full"})
    assert created.status_code == 200
    assert _finish(jobs_client, created.json()["job"]["id"])["status"] == "completed"
    assert jobs_client.get("/api/repo").json()["name"] == "sample_repo"
    assert len(jobs_client.get("/api/index-jobs").json()["jobs"]) == 1


def test_unknown_job_is_404(jobs_client):
    assert jobs_client.get("/api/index-jobs/deadbeef").status_code == 404


def test_a_commit_is_applied_incrementally_and_a_retry_is_free(jobs_client, git_repo):
    git_repo.write("src/mod.py", "def only(): return 1\n")
    git_repo.write("src/other.py", "def untouched(): return 1\n")
    git_repo.commit("one")
    body = {"repoPath": str(git_repo.path)}
    first = jobs_client.post("/api/index-jobs", json=body).json()
    assert _finish(jobs_client, first["job"]["id"])["kind"] == "full"

    git_repo.write("src/mod.py", "def only(): return 1\n\n\ndef added(): return 2\n")
    git_repo.commit("two")
    second = jobs_client.post("/api/index-jobs", json=body).json()
    job = _finish(jobs_client, second["job"]["id"])
    assert (job["kind"], job["status"], job["stats"]["files_rechunked"]) == ("incremental", "completed", 1)
    results = jobs_client.post("/api/search", json={"query": "added"}).json()["results"]
    assert results[0]["symbol_name"] == "added"

    retry = jobs_client.post("/api/index-jobs", json=body).json()
    assert (retry["created"], retry["upToDate"]) == (False, True)


def test_sha_mismatch_with_working_tree_is_refused(jobs_client, git_repo):
    git_repo.write("a.py", "def one(): return 1\n")
    first = git_repo.commit("first")
    git_repo.write("a.py", "def one(): return 2\n")
    git_repo.commit("second")
    response = jobs_client.post("/api/index-jobs", json={"repoPath": str(git_repo.path), "targetSha": first})
    assert response.status_code == 409
    assert "Check out the target commit" in response.json()["detail"]
