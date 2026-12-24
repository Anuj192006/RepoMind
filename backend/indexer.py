"""Repository walking and chunk-document production.

One place decides what counts as an indexable file and which chunker handles it:

* Python / JavaScript / TypeScript → tree-sitter AST chunker with context headers.
* Everything else → the original regex extractors.
* Unparseable or symbol-free files → a whole-file fallback chunk.

``chunker="legacy"`` forces the old path for every language, which is what the eval
harness uses to measure the AST chunker's contribution.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from chunking import (
    AST_SUFFIXES,
    build_context_header,
    extract_ast_spans,
)
from documents import make_chunk
from legacy_chunking import extract_legacy_chunks
from search_index import SearchIndex
from text_utils import get_language

logger = logging.getLogger("repomind")

MAX_FILE_SIZE_BYTES = 1_500_000


class IndexTooLarge(ValueError):
    """The repository would not fit in the memory budget."""


class IndexingTimedOut(TimeoutError):
    """Chunking passed its deadline."""


IGNORED_FOLDERS = {
    "node_modules",
    ".git",
    "dist",
    "build",
    "__pycache__",
    ".next",
    "venv",
    "env",
    ".venv",
    ".vscode",
    ".idea",
    "coverage",
    "images",
    "image",
    "assets",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
}

IGNORED_FILES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Cargo.lock",
}

SUPPORTED_EXTENSIONS = {
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".py",
    ".cpp",
    ".c",
    ".h",
    ".hpp",
    ".java",
    ".go",
    ".rs",
    ".html",
    ".css",
    ".scss",
    ".json",
    ".md",
    ".yml",
    ".yaml",
    ".sql",
    ".sh",
}

# Suffixes that are tracked in git but never worth indexing as source.
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".pdf",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".zip", ".gz", ".tar", ".bz2", ".xz", ".7z",
    ".mp3", ".mp4", ".mov", ".avi", ".webm", ".wav",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm",
    ".pyc", ".pyo", ".class", ".o", ".a",
}

GENERATED_PATH_MARKERS = (
    "/dist/", "/build/", "/node_modules/", "/__pycache__/", "/.git/",
    ".min.js", ".min.css", ".bundle.js", ".map",
)


def is_ignored_directory(name: str) -> bool:
    return name.lower() in IGNORED_FOLDERS


def is_binary_or_generated(relative_path: str) -> bool:
    """Cheap path-based filter used by the incremental indexer on git diffs."""
    normalized = "/" + relative_path.replace("\\", "/").lstrip("/")
    if Path(relative_path).suffix.lower() in BINARY_SUFFIXES:
        return True
    return any(marker in normalized for marker in GENERATED_PATH_MARKERS)


def is_indexable_name(name: str) -> bool:
    return name not in IGNORED_FILES and Path(name).suffix.lower() in SUPPORTED_EXTENSIONS


def should_index_file(path: Path) -> bool:
    try:
        return (
            path.is_file()
            and is_indexable_name(path.name)
            and path.stat().st_size <= MAX_FILE_SIZE_BYTES
        )
    except OSError:
        return False


def should_index_relative(relative_path: str) -> bool:
    """Path-only variant: does this repo-relative path belong in the index?"""
    posix = relative_path.replace("\\", "/")
    parts = posix.split("/")
    if any(is_ignored_directory(part) for part in parts[:-1]):
        return False
    name = parts[-1]
    if name in IGNORED_FILES:
        return False
    if is_binary_or_generated(posix):
        return False
    return Path(name).suffix.lower() in SUPPORTED_EXTENSIONS


def iter_source_files(root: Path) -> Iterator[Path]:
    for current_root, dirs, files in os.walk(root):
        # Sorted, or the order of the index would depend on the filesystem.
        dirs[:] = sorted(directory for directory in dirs if not is_ignored_directory(directory))
        current_path = Path(current_root)
        for file_name in sorted(files):
            file_path = current_path / file_name
            if should_index_file(file_path):
                yield file_path


def read_source(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception as exc:
        logger.warning("Could not read a source file: %s", type(exc).__name__)
        return None


def fallback_chunk(relative_path: str, content: str) -> list[dict]:
    lines = content.splitlines()
    if not lines:
        return []
    language = get_language(relative_path)
    return [
        make_chunk(
            relative_path,
            language,
            lines,
            Path(relative_path).stem,
            "file",
            1,
            len(lines),
            term_mode="legacy",
        )
    ]


def chunk_file(relative_path: str, content: str, *, chunker: str = "ast") -> list[dict]:
    """Chunk one file's text into index documents."""
    language = get_language(relative_path)
    suffix = Path(relative_path).suffix.lower()

    if chunker == "ast" and suffix in AST_SUFFIXES:
        spans = extract_ast_spans(relative_path, content)
        if spans:
            lines = content.splitlines()
            chunks: list[dict] = []
            for span in spans:
                header = build_context_header(relative_path, span, language=language)
                chunk = make_chunk(
                    relative_path,
                    language,
                    lines,
                    span.symbol_name,
                    span.symbol_kind,
                    span.start_line,
                    span.end_line,
                    context_header=header,
                    term_mode="rich",
                    part_index=span.part_index,
                    part_total=span.part_total,
                )
                if chunk["content"]:
                    chunks.append(chunk)
            if chunks:
                return chunks
        if spans == []:
            # Parsed cleanly but holds no symbols (config module, re-export barrel).
            return fallback_chunk(relative_path, content)
        # spans is None → grammar unavailable or parse failed; fall through to legacy.

    chunks = [chunk for chunk in extract_legacy_chunks(relative_path, content) if chunk["content"]]
    return chunks or fallback_chunk(relative_path, content)


def build_chunks(
    repo_path: Path,
    *,
    chunker: str = "ast",
    on_chunks: Callable[[list[dict]], object] | None = None,
    deadline: float | None = None,
) -> list[dict]:
    """Chunk every indexable file.

    ``on_chunks`` gets each file's chunks as they are made and may raise to stop, so a
    repository over the memory budget stops early instead of finishing and then failing.
    ``deadline`` is a ``time.monotonic()`` value, checked before each file.
    """
    repo_path = Path(repo_path)
    all_chunks: list[dict] = []

    for file_path in iter_source_files(repo_path):
        if deadline is not None and time.monotonic() > deadline:
            raise IndexingTimedOut(f"Indexing stopped after {len(all_chunks)} chunks: time limit reached")
        content = read_source(file_path)
        if content is None:
            continue
        relative_path = file_path.relative_to(repo_path).as_posix()
        file_chunks = chunk_file(relative_path, content, chunker=chunker)
        if on_chunks is not None:
            on_chunks(file_chunks)
        all_chunks.extend(file_chunks)

    return all_chunks


def build_index(
    repo_path: Path,
    *,
    chunker: str = "ast",
    index: SearchIndex | None = None,
    commit_sha: str | None = None,
    on_chunks: Callable[[list[dict]], object] | None = None,
    deadline: float | None = None,
) -> SearchIndex:
    repo_path = Path(repo_path)
    chunks = build_chunks(repo_path, chunker=chunker, on_chunks=on_chunks, deadline=deadline)
    # `index or SearchIndex()` would be wrong: an empty SearchIndex is falsy via
    # __len__, so a caller's fresh index would be silently replaced.
    target = index if index is not None else SearchIndex()
    target.set_chunks(chunks, repo_path=repo_path, commit_sha=commit_sha)
    return target
