"""Shared tokenization, language detection and preview helpers.

Extracted from ``main.py`` unchanged so that the chunker, the index and the eval
harness all tokenize identically. Behaviour is intentionally identical to the
original inline implementations.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "into",
    "this",
    "that",
    "true",
    "false",
    "null",
    "undefined",
    "const",
    "let",
    "var",
    "function",
    "class",
    "return",
    "await",
    "async",
    "public",
    "private",
    "protected",
    "static",
    "final",
    "void",
    "new",
    "self",
    "super",
    "req",
    "res",
    "next",
    "where",
    "which",
}

RESERVED_KEYWORDS = {
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "return",
    "else",
    "try",
    "do",
}

LANGUAGE_BY_EXTENSION = {
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".cpp": "cpp",
    ".c": "cpp",
    ".h": "cpp",
    ".hpp": "cpp",
    ".py": "python",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".html": "html",
    ".css": "css",
    ".scss": "css",
    ".json": "json",
    ".md": "markdown",
    ".sql": "sql",
    ".sh": "shell",
    ".yml": "yaml",
    ".yaml": "yaml",
}


def get_language(filename: str) -> str:
    return LANGUAGE_BY_EXTENSION.get(Path(filename).suffix.lower(), "text")


def normalize_identifier(value: str) -> str:
    value = value.replace("\\", " ").replace("/", " ").replace(".", " ").replace("-", " ").replace("_", " ")
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip().lower()


def tokenize(value: str) -> List[str]:
    normalized = normalize_identifier(value)
    return [token for token in re.findall(r"[a-z0-9]+", normalized) if token and token not in STOPWORDS]


def unique_preserving_order(items: List[str]) -> List[str]:
    seen = set()
    unique_items = []

    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique_items.append(item)

    return unique_items


def extract_identifiers(text: str, limit: int = 80) -> List[str]:
    identifiers = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text)
    expanded: List[str] = []

    for identifier in identifiers:
        expanded.extend(tokenize(identifier))

    filtered = [token for token in expanded if token not in RESERVED_KEYWORDS]
    return unique_preserving_order(filtered)[:limit]


def body_terms(text: str, limit: int = 400) -> List[str]:
    """Tokens from a chunk body *with* repetition preserved.

    ``extract_identifiers`` de-duplicates, which throws away the term frequencies BM25
    is built on. This keeps them, capped so a huge chunk cannot dominate the index.
    """
    terms: List[str] = []
    for identifier in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text):
        for token in tokenize(identifier):
            if token in RESERVED_KEYWORDS:
                continue
            terms.append(token)
            if len(terms) >= limit:
                return terms
    return terms


def build_preview(content: str, max_lines: int = 8, max_chars: int = 420) -> str:
    trimmed_lines = content.strip().splitlines()[:max_lines]
    preview = "\n".join(trimmed_lines).strip()
    if len(preview) > max_chars:
        preview = preview[: max_chars - 3].rstrip() + "..."
    return preview
