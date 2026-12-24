"""Construction of index documents (chunk dicts) from a span of source lines.

A chunk dict is the single currency of the retrieval layer. Fields:

``id``                stable identity: ``path:start-end:symbol[#part]``
``content``           raw source for the span — this is what the UI renders
``context_header``    structural preamble (AST chunker only; ``""`` for legacy)
``term_freqs``        token counts backing BM25 (keys interned)
``content_hash``      content address used for incremental re-indexing
``path_terms``        frozenset shared by every chunk of the same file

The text handed to the embedding model is ``embed_text_of(chunk)``: header plus
body. It is derived, not stored: storing it kept a second copy of every body,
about 54 MiB on django's 41k chunks (docs/adr/0002-tree-sitter-chunker-behind-a-flag.md).
"""

from __future__ import annotations

import hashlib
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

from text_utils import (
    body_terms,
    build_preview,
    extract_identifiers,
    normalize_identifier,
    tokenize,
)


# BM25 reads at most the first 400 terms of a body (text_utils.body_terms), and the file
# preview reads the file, so text beyond this is only memory. A minified file is one long
# line, and every function found on it would otherwise hold a copy of the whole line:
# 141 copies of 142,155 characters in django 5.1.
MAX_CHUNK_CHARS = 32_000


def content_hash(embed_text: str) -> str:
    """Content address for a chunk: hash of the text that defines it.

    Keyed on the embedded text (header + body) so that a chunk whose *context*
    changed — moved into a different class, signature edited — is correctly treated
    as new, while an untouched function in an otherwise-modified file is not.
    """
    return hashlib.sha256(embed_text.encode("utf-8")).hexdigest()


def embed_text_of(chunk: Dict) -> str:
    """Context header + body: what gets embedded and what ``content_hash`` addresses."""
    header = chunk.get("context_header") or ""
    return f"{header}\n{chunk['content']}" if header else chunk["content"]


@lru_cache(maxsize=256)
def _path_terms(relative_path: str) -> Tuple[Tuple[str, ...], FrozenSet[str]]:
    """Tokenised once per file, so all of a file's chunks share one frozenset.

    Bounded: chunks of one file are made back to back, and an unbounded cache would
    keep every path of every repo ever indexed alive for the life of the process.
    """
    terms = tuple(sys.intern(term) for term in tokenize(relative_path))
    return terms, frozenset(terms)


def make_chunk(
    relative_path: str,
    language: str,
    content_lines: Sequence[str],
    symbol_name: Optional[str],
    symbol_kind: str,
    start_line: int,
    end_line: int,
    *,
    context_header: str = "",
    term_mode: str = "legacy",
    part_index: int = 1,
    part_total: int = 1,
) -> Dict:
    """Build one index document.

    ``term_mode="legacy"`` reproduces the original term vector exactly (de-duplicated
    identifiers from the body, capped at 50) so the ``bm25_only`` baseline measures
    what actually ships today. ``term_mode="rich"`` keeps term *frequencies* from the
    whole body and folds in the context header, which is what BM25 expects.
    """
    start_line = max(1, start_line)
    end_line = max(start_line, end_line)
    chunk_text = "\n".join(content_lines[start_line - 1 : end_line]).strip()[:MAX_CHUNK_CHARS]
    file_name = Path(relative_path).name
    preview = build_preview(chunk_text)

    path_terms, path_term_set = _path_terms(relative_path)
    symbol_terms = [sys.intern(term) for term in tokenize(symbol_name or "")]

    if term_mode == "rich":
        all_terms = (
            list(path_terms)
            + symbol_terms * 2  # the symbol name is the strongest signal; weight it
            + tokenize(context_header)
            + body_terms(chunk_text)
        )
    else:
        identifier_terms = extract_identifiers(chunk_text, limit=50)
        all_terms = list(path_terms) + symbol_terms + identifier_terms + tokenize(preview)

    term_freqs = Counter(sys.intern(term) for term in all_terms)
    document_length = sum(term_freqs.values()) or 1

    suffix = f"#{part_index}" if part_total > 1 else ""
    chunk_id = f"{relative_path}:{start_line}-{end_line}:{symbol_name or symbol_kind}{suffix}"

    return {
        "id": chunk_id,
        "file_name": file_name,
        "path": relative_path,
        "content": chunk_text,
        "context_header": context_header,
        "content_hash": content_hash(f"{context_header}\n{chunk_text}" if context_header else chunk_text),
        "language": language,
        "symbol_name": symbol_name,
        "symbol_kind": symbol_kind,
        "start_line": start_line,
        "end_line": end_line,
        "part_index": part_index,
        "part_total": part_total,
        "preview": preview,
        "path_terms": path_term_set,
        "symbol_terms": frozenset(symbol_terms),
        "term_freqs": term_freqs,
        "document_length": document_length,
        "search_text": normalize_identifier(
            " ".join([relative_path, symbol_name or "", symbol_kind, preview])
        ),
    }


def dedupe_chunks(chunks: List[Dict]) -> List[Dict]:
    unique_chunks: Dict[tuple, Dict] = {}

    for chunk in chunks:
        key = (
            chunk["start_line"],
            chunk["end_line"],
            chunk.get("symbol_name"),
            chunk["symbol_kind"],
            chunk.get("part_index", 1),
        )
        if key not in unique_chunks:
            unique_chunks[key] = chunk

    return sorted(
        unique_chunks.values(),
        key=lambda chunk: (chunk["start_line"], chunk["end_line"], chunk.get("symbol_name") or ""),
    )
