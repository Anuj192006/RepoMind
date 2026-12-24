"""Who is searching what: the shared demo repository and one repository per visitor.

A visitor's repository is reached only with the token the server issued when it was
uploaded. Repositories share a fixed memory budget; when an upload needs room, the least
recently used ones are unloaded (docs/adr/0008-per-visitor-repositories.md).
"""

from __future__ import annotations

import secrets
import shutil
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from sys import getsizeof
from typing import Dict, Iterable, Optional, Set

from indexer import IndexTooLarge
from search_index import SearchIndex

# Python heap per chunk at or above which a repository is charged by size, not by count.
# Measured averages are 3.3 KiB on django and 3.1 on flask. The budget is then at most
# 50,000 x 3.5 KiB = 171 MiB of chunks, whatever is uploaded.
TYPICAL_CHUNK_BYTES = 3584
_TERM_OVERHEAD_BYTES = 100  # a distinct term's entry in the document-frequency table


@dataclass
class Repo:
    name: str
    root: Path
    index: SearchIndex
    charge: int = 0
    temp_dir: Optional[Path] = None

    def delete_files(self) -> None:
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)


class ChunkMeter:
    """What a repository costs, in chunks of typical size.

    Counting chunks is not enough: Python stores text containing an emoji at four bytes
    per character, so one whole-file chunk can hold 125 KiB, thirty times the average.
    So a repository is charged its chunk count or its estimated size, whichever is more.
    """

    def __init__(self) -> None:
        self.chunks = 0
        self.bytes = 0
        self._terms: Set[str] = set()

    def add(self, chunks: Iterable[Dict]) -> int:
        for chunk in chunks:
            self.chunks += 1
            self.bytes += getsizeof(chunk) + sum(
                getsizeof(chunk[field])
                for field in (
                    "id", "content", "content_hash", "context_header", "preview",
                    "search_text", "symbol_terms", "term_freqs",
                )
            )
            new_terms = chunk["term_freqs"].keys() - self._terms
            self._terms |= new_terms
            self.bytes += sum(getsizeof(term) + _TERM_OVERHEAD_BYTES for term in new_terms)
        return self.charge

    @property
    def charge(self) -> int:
        return max(self.chunks, -(-self.bytes // TYPICAL_CHUNK_BYTES))


class RepoStore:
    """Visitors' repositories by token, least recently used first."""

    def __init__(self, *, budget: int, max_repos: int) -> None:
        self.budget = budget
        self.max_repos = max_repos
        self._repos: "OrderedDict[str, Repo]" = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._repos)

    @property
    def used(self) -> int:
        with self._lock:
            return self._used()

    def _used(self) -> int:
        return sum(repo.charge for repo in self._repos.values())

    def get(self, token: str) -> Optional[Repo]:
        with self._lock:
            repo = self._repos.get(token)
            if repo is not None:
                self._repos.move_to_end(token)
            return repo

    def make_room(self, needed: int, *, owner: Optional[str] = None) -> int:
        """Unload repositories until ``needed`` more fits. Returns how many went.

        ``owner``'s own repository goes first: they are replacing it.
        """
        if needed > self.budget:
            raise IndexTooLarge(
                f"Repository is too large for this server (limit: about {self.budget:,} functions and classes)"
            )
        evicted = []
        with self._lock:
            while self._repos and self._used() + needed > self.budget:
                token = owner if owner in self._repos else next(iter(self._repos))
                evicted.append(self._repos.pop(token))
        for repo in evicted:
            repo.delete_files()
        return len(evicted)

    def put(self, repo: Repo, *, token: Optional[str] = None) -> str:
        """Store ``repo`` and return its token.

        A token is reused only if it currently names a repository. Any other value came
        from the client, and a client must not be able to choose a token.
        """
        dropped = []
        with self._lock:
            if token is not None and token in self._repos:
                dropped.append(self._repos.pop(token))
            else:
                token = secrets.token_urlsafe(32)
            while len(self._repos) >= self.max_repos:
                dropped.append(self._repos.popitem(last=False)[1])
            self._repos[token] = repo
        for old in dropped:
            old.delete_files()
        return token

    def remove(self, token: str) -> bool:
        with self._lock:
            repo = self._repos.pop(token, None)
        if repo is None:
            return False
        repo.delete_files()
        return True

    def clear(self) -> None:
        with self._lock:
            repos, self._repos = list(self._repos.values()), OrderedDict()
        for repo in repos:
            repo.delete_files()
