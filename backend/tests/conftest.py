"""Test fixtures. Puts the backend package dir on sys.path, matching how the app runs."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Keep tests off the real embedding cache and off torch: the hashing provider is
# deterministic, needs no model download, and is enough to exercise the vector path.
os.environ.setdefault("REPOMIND_EMBED_CACHE", str(BACKEND_DIR / ".pytest_cache" / "embeddings"))
os.environ.setdefault("REPOMIND_EMBEDDING_PROVIDER", "hashing")
# /api/index-jobs is off by default (it lets the caller pick the indexed root). The
# job tests need it on; TestIndexJobsDisabled switches it off per test.
os.environ.setdefault("REPOMIND_ENABLE_INDEX_JOBS", "1")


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
