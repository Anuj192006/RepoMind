"""Incremental, content-addressed indexing against a git commit SHA.

A full re-index of a large repo re-chunks and re-embeds everything, which is wasted
work when a commit touched one file. This module narrows that to the actual delta:

1. ``git diff --name-status -M <old_sha> <new_sha>`` gives added / modified / deleted /
   renamed paths. Renames are detected (``-M``) rather than reported as delete + add.
2. Binary and generated paths are dropped, as are paths outside the indexable set.
3. Only the surviving paths are re-chunked.
4. Each chunk is content-addressed by ``sha256(context_header + body)``. A chunk whose
   hash is unchanged keeps its existing vector, so an untouched function inside a
   modified file is never re-embedded.

Caveat worth knowing: the context header contains the file path, so a *pure rename*
changes every chunk hash in that file and forces a re-embed. That is the correct
behaviour for retrieval (the path is part of what gets embedded and matched), but it
means renames cost the same as modifications.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from indexer import chunk_file, is_binary_or_generated, read_source, should_index_relative
from search_index import SearchIndex


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def is_git_repo(path: Path) -> bool:
    try:
        return _git(Path(path), "rev-parse", "--is-inside-work-tree").strip() == "true"
    except GitError:
        return False


def resolve_sha(repo: Path, rev: str = "HEAD") -> str:
    return _git(Path(repo), "rev-parse", rev).strip()


def commit_exists(repo: Path, sha: str) -> bool:
    try:
        _git(Path(repo), "cat-file", "-e", f"{sha}^{{commit}}")
        return True
    except GitError:
        return False


@dataclass
class ChangeSet:
    """Indexable consequences of moving from one commit to another."""

    old_sha: str
    new_sha: str
    added: List[str] = field(default_factory=list)
    modified: List[str] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    renamed: List[Tuple[str, str]] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)

    @property
    def paths_to_chunk(self) -> List[str]:
        """Every path whose chunks must be rebuilt."""
        paths = list(self.added) + list(self.modified) + [new for _old, new in self.renamed]
        return sorted(set(paths))

    @property
    def paths_to_drop(self) -> List[str]:
        """Every path whose existing chunks must be discarded."""
        paths = list(self.deleted) + [old for old, _new in self.renamed] + list(self.modified)
        return sorted(set(paths))

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.modified or self.deleted or self.renamed)

    def summary(self) -> Dict[str, int]:
        return {
            "added": len(self.added),
            "modified": len(self.modified),
            "deleted": len(self.deleted),
            "renamed": len(self.renamed),
            "skipped": len(self.skipped),
        }


def diff_changeset(repo: Path, old_sha: str, new_sha: str) -> ChangeSet:
    """Parse ``git diff --name-status -M`` into a :class:`ChangeSet`."""
    repo = Path(repo)
    changes = ChangeSet(old_sha=old_sha, new_sha=new_sha)

    # -M enables rename detection; -z NUL-separates paths so odd filenames survive.
    raw = _git(repo, "diff", "--name-status", "-M", "-z", old_sha, new_sha)

    # -z output: NUL-separated. Rename/copy records are status\0old\0new.
    fields = [field for field in raw.split("\0") if field != ""]
    position = 0
    while position < len(fields):
        status = fields[position]
        code = status[0]

        if code in {"R", "C"}:
            if position + 2 >= len(fields):
                break
            old_path, new_path = fields[position + 1], fields[position + 2]
            position += 3
            keep_old = _indexable(old_path)
            keep_new = _indexable(new_path)
            if keep_old and keep_new:
                changes.renamed.append((old_path, new_path))
            elif keep_new:
                changes.added.append(new_path)
            elif keep_old:
                changes.deleted.append(old_path)
            else:
                changes.skipped.append(f"{old_path} -> {new_path}")
            continue

        if position + 1 >= len(fields):
            break
        path = fields[position + 1]
        position += 2

        if not _indexable(path):
            changes.skipped.append(path)
            continue

        if code == "A":
            changes.added.append(path)
        elif code in {"M", "T"}:
            changes.modified.append(path)
        elif code == "D":
            changes.deleted.append(path)
        else:
            # U (unmerged), X (unknown) — treat as modified and let chunking decide.
            changes.modified.append(path)

    return changes


def _indexable(path: str) -> bool:
    return should_index_relative(path) and not is_binary_or_generated(path)


class IncrementalIndexer:
    """Tracks which chunks belong to which path so updates can be path-scoped.

    The mapping is rebuilt from the index itself, so it stays correct even if the
    process restarts and re-chunks from the working tree.
    """

    def __init__(self, index: SearchIndex, *, chunker: str = "ast") -> None:
        self.index = index
        self.chunker = chunker

    # ------------------------------------------------------------------ helpers
    def chunk_ids_for_paths(self, paths: Iterable[str]) -> List[str]:
        wanted = {path.replace("\\", "/") for path in paths}
        return [chunk["id"] for chunk in self.index.chunks if chunk["path"] in wanted]

    def hashes_for_paths(self, paths: Iterable[str]) -> Dict[str, str]:
        wanted = {path.replace("\\", "/") for path in paths}
        return {
            chunk["id"]: chunk["content_hash"]
            for chunk in self.index.chunks
            if chunk["path"] in wanted
        }

    def chunk_paths(self, repo_path: Path, paths: Sequence[str]) -> List[Dict]:
        """Re-chunk the given repo-relative paths from the working tree."""
        repo_path = Path(repo_path)
        produced: List[Dict] = []
        for relative in paths:
            target = repo_path / relative
            if not target.is_file():
                continue
            content = read_source(target)
            if content is None:
                continue
            produced.extend(chunk_file(relative, content, chunker=self.chunker))
        return produced

    # ------------------------------------------------------------------- update
    def apply(
        self,
        repo_path: Path,
        changes: ChangeSet,
        *,
        paths_override: Optional[Sequence[str]] = None,
    ) -> Dict[str, object]:
        """Apply a changeset to the index.

        ``paths_override`` lets a resumed job re-process only the paths it had not
        finished, instead of the whole changeset.
        """
        repo_path = Path(repo_path)
        to_chunk = list(paths_override) if paths_override is not None else changes.paths_to_chunk
        to_drop = set(changes.paths_to_drop) | set(to_chunk)

        existing_hashes = self.hashes_for_paths(to_drop)
        removed_ids = self.chunk_ids_for_paths(to_drop)

        fresh_chunks = self.chunk_paths(repo_path, to_chunk)

        # Content addressing: a chunk whose hash is unchanged is the same chunk, so
        # hand back the stored document (and keep its vector) instead of the new one.
        unchanged_ids: Set[str] = set()
        by_id = {chunk["id"]: chunk for chunk in self.index.chunks}
        kept: List[Dict] = []
        genuinely_new: List[Dict] = []

        for chunk in fresh_chunks:
            previous_hash = existing_hashes.get(chunk["id"])
            if previous_hash is not None and previous_hash == chunk["content_hash"]:
                unchanged_ids.add(chunk["id"])
                kept.append(by_id.get(chunk["id"], chunk))
            else:
                genuinely_new.append(chunk)

        # Don't remove-and-re-add chunks that did not change.
        effective_removed = [chunk_id for chunk_id in removed_ids if chunk_id not in unchanged_ids]

        stats = self.index.apply_delta(
            removed_ids=effective_removed,
            added_chunks=genuinely_new,
            commit_sha=changes.new_sha,
        )

        stats.update(
            {
                "files_rechunked": len(to_chunk),
                "chunks_content_unchanged": len(unchanged_ids),
                "changeset": changes.summary(),
            }
        )
        return stats


def full_index(
    repo_path: Path,
    *,
    chunker: str = "ast",
    index: Optional[SearchIndex] = None,
    embed: bool = True,
) -> Tuple[SearchIndex, Dict[str, object]]:
    """Cold index of a whole repo, recording its commit SHA when it is a git repo."""
    from indexer import build_index

    repo_path = Path(repo_path)
    sha = resolve_sha(repo_path) if is_git_repo(repo_path) else None
    target = build_index(repo_path, chunker=chunker, index=index, commit_sha=sha)
    if embed:
        target.ensure_vectors()
    return target, {"chunks_total": len(target), "commit_sha": sha, "files_rechunked": None}
