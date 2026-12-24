"""Test fixtures. Puts the backend package dir on sys.path, matching how the app runs."""

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Keep tests off the real embedding cache and off torch: the hashing provider is
# deterministic, needs no model download, and is enough to exercise the vector path.
os.environ.setdefault("REPOMIND_EMBED_CACHE", str(BACKEND_DIR / ".pytest_cache" / "embeddings"))
os.environ.setdefault("REPOMIND_EMBEDDING_PROVIDER", "hashing")

SAMPLE_REPO = Path(__file__).resolve().parent / "sample_repo"


def zip_bytes(members: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def upload(client, members: dict, *, session: str | None = None, name: str = "proj.zip"):
    data = members if isinstance(members, bytes) else zip_bytes(members)
    headers = {"X-RepoMind-Session": session} if session else {}
    return client.post("/api/upload-repo", files={"file": (name, data, "application/zip")}, headers=headers)


@pytest.fixture
def make_client():
    """``make_client(budget_chunks=10)``: a started app with those settings."""
    from fastapi.testclient import TestClient

    from main import create_app
    from settings import Settings

    clients = []

    def make(*, upload_limits=None, **settings) -> TestClient:
        client = TestClient(create_app(Settings(**settings), upload_limits=upload_limits))
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture(scope="session")
def client():
    """The app with default settings. Tests may upload, but must not change settings."""
    from fastapi.testclient import TestClient

    from main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def hashing_embedder(tmp_path):
    from embeddings import CachedEmbedder

    return CachedEmbedder("hashing", cache_dir=tmp_path / "embed-cache")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


@pytest.fixture
def git_repo(tmp_path):
    """A small real git repo with a commit helper, for incremental-index tests."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git_init(repo)

    class Repo:
        path = repo

        def write(self, relative: str, content: str) -> None:
            target = repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        def remove(self, relative: str) -> None:
            (repo / relative).unlink()

        def move(self, old: str, new: str) -> None:
            target = repo / new
            target.parent.mkdir(parents=True, exist_ok=True)
            _git(repo, "mv", old, new)

        def commit(self, message: str) -> str:
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", message)
            return _git(repo, "rev-parse", "HEAD")

        def sha(self, rev: str = "HEAD") -> str:
            return _git(repo, "rev-parse", rev)

    return Repo()


def _git_init(repo: Path) -> None:
    _git(repo, "init", "-q", ".")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
