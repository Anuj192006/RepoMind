"""The original regex + brace-matching chunkers.

Moved out of ``main.py`` unchanged. These remain the chunking strategy for Go, Rust,
C/C++, Java and every other supported extension, and they stay reachable for Python/
JS/TS via ``chunker="legacy"`` so the AST chunker's effect can be measured and so the
old behaviour is recoverable if a regression shows up.

Python here uses the stdlib ``ast`` module; JS/TS/Go/Rust/C-like use line-anchored
regexes plus brace balancing. The known weakness of the regex path is that it only
recognises declarations that start a line, so assignment forms such as
``exports.foo = function(){}`` or ``res.status = function status(){}`` are never
chunked — those files collapse into a single whole-file fallback chunk.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Dict, List, Optional

from documents import dedupe_chunks, make_chunk
from text_utils import RESERVED_KEYWORDS, get_language

ROUTE_METHODS = ("get", "post", "put", "patch", "delete", "options", "head")

JS_ROUTE_PATTERN = re.compile(
    r"^\s*(?:app|router)\.(get|post|put|patch|delete|options|head)\s*\(\s*['\"`]([^'\"`]+)['\"`]"
)
JS_CLASS_PATTERN = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)\b")
JS_FUNCTION_PATTERN = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
)
JS_ARROW_PATTERN = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)
JS_METHOD_PATTERN = re.compile(r"^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*\{")

GO_FUNCTION_PATTERN = re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")
GO_TYPE_PATTERN = re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b")

RUST_FUNCTION_PATTERN = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
RUST_STRUCT_PATTERN = re.compile(r"^\s*(?:pub\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)\b")
RUST_IMPL_PATTERN = re.compile(r"^\s*impl(?:<[^>]+>)?\s+([A-Za-z_][A-Za-z0-9_:<>]*)")

C_LIKE_CLASS_PATTERN = re.compile(
    r"^\s*(?:public\s+|private\s+|protected\s+)?(?:static\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
C_LIKE_FUNCTION_PATTERN = re.compile(
    r"^\s*(?:template\s*<[^>]+>\s*)?(?:[\w:\<\>\[\],~*&]+\s+)+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:const\s*)?\{"
)


def find_brace_block_end(lines: List[str], start_index: int) -> int:
    brace_balance = 0
    saw_opening_brace = False

    for index in range(start_index, len(lines)):
        line = lines[index]
        open_count = line.count("{")
        close_count = line.count("}")

        if open_count:
            saw_opening_brace = True

        if saw_opening_brace:
            brace_balance += open_count - close_count
            if brace_balance <= 0:
                return index + 1
        elif index > start_index and line.rstrip().endswith(";"):
            return index + 1

    return len(lines)


def classify_js_symbol(symbol_name: Optional[str], relative_path: str, content: str, base_kind: str) -> str:
    if base_kind == "route_handler":
        return base_kind
    if base_kind == "class":
        return "class"

    name = symbol_name or ""

    if name.startswith("use") and len(name) > 3 and name[3].isupper():
        return "hook"

    if name[:1].isupper() or re.search(r"return\s*\(\s*<", content):
        return "component"

    if "/api/" in relative_path or "\\api\\" in relative_path or re.search(r"\b(req|request)\b.*\b(res|response)\b", content):
        return "api_function"

    if "utils" in relative_path or "helpers" in relative_path:
        return "utility_function"

    return "function"


def extract_python_chunks(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    chunks: List[Dict] = []

    try:
        tree = ast.parse(content)
    except SyntaxError:
        return chunks

    parent_map: Dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    nodes: List[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if getattr(node, "lineno", None) and getattr(node, "end_lineno", None):
                nodes.append(node)

    nodes.sort(key=lambda node: (node.lineno, node.end_lineno))  # type: ignore[attr-defined]

    for node in nodes:
        parent = parent_map.get(node)
        symbol_kind = "class"
        symbol_name = getattr(node, "name", None)

        if isinstance(node, ast.ClassDef):
            symbol_kind = "class"
        else:
            symbol_kind = "method" if isinstance(parent, ast.ClassDef) else "function"
            decorators = []
            for decorator in getattr(node, "decorator_list", []):
                if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute):
                    decorators.append(decorator.func.attr.lower())
                elif isinstance(decorator, ast.Attribute):
                    decorators.append(decorator.attr.lower())
            if any(decorator in ROUTE_METHODS for decorator in decorators):
                symbol_kind = "route_handler"
            elif "api" in relative_path.replace("\\", "/").split("/"):
                symbol_kind = "api_function"

        chunks.append(
            make_chunk(
                relative_path,
                language,
                lines,
                symbol_name,
                symbol_kind,
                node.lineno,  # type: ignore[attr-defined]
                node.end_lineno,  # type: ignore[attr-defined]
            )
        )

    return dedupe_chunks(chunks)


def extract_javascript_chunks(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    chunks: List[Dict] = []

    for index, line in enumerate(lines):
        symbol_name: Optional[str] = None
        base_kind: Optional[str] = None

        route_match = JS_ROUTE_PATTERN.match(line)
        if route_match:
            method, route_path = route_match.groups()
            symbol_name = f"{method.upper()} {route_path}"
            base_kind = "route_handler"
        else:
            for pattern, candidate_kind in (
                (JS_CLASS_PATTERN, "class"),
                (JS_FUNCTION_PATTERN, "function"),
                (JS_ARROW_PATTERN, "function"),
                (JS_METHOD_PATTERN, "method"),
            ):
                match = pattern.match(line)
                if not match:
                    continue
                candidate_name = match.group(1)
                if candidate_name in RESERVED_KEYWORDS:
                    continue
                symbol_name = candidate_name
                base_kind = candidate_kind
                break

        if not base_kind:
            continue

        end_line = find_brace_block_end(lines, index)
        symbol_kind = classify_js_symbol(
            symbol_name,
            relative_path,
            "\n".join(lines[index:end_line]),
            base_kind,
        )
        chunks.append(
            make_chunk(
                relative_path,
                language,
                lines,
                symbol_name,
                symbol_kind,
                index + 1,
                end_line,
            )
        )

    return dedupe_chunks(chunks)


def extract_go_chunks(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    chunks: List[Dict] = []

    for index, line in enumerate(lines):
        symbol_name: Optional[str] = None
        symbol_kind: Optional[str] = None

        function_match = GO_FUNCTION_PATTERN.match(line)
        type_match = GO_TYPE_PATTERN.match(line)

        if function_match:
            symbol_name = function_match.group(1)
            symbol_kind = "function"
        elif type_match:
            symbol_name = type_match.group(1)
            symbol_kind = "class"
        else:
            continue

        end_line = find_brace_block_end(lines, index)
        chunks.append(
            make_chunk(
                relative_path,
                language,
                lines,
                symbol_name,
                symbol_kind,
                index + 1,
                end_line,
            )
        )

    return dedupe_chunks(chunks)


def extract_rust_chunks(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    chunks: List[Dict] = []

    for index, line in enumerate(lines):
        symbol_name: Optional[str] = None
        symbol_kind: Optional[str] = None

        for pattern, kind in (
            (RUST_FUNCTION_PATTERN, "function"),
            (RUST_STRUCT_PATTERN, "class"),
            (RUST_IMPL_PATTERN, "class"),
        ):
            match = pattern.match(line)
            if not match:
                continue
            symbol_name = match.group(1)
            symbol_kind = kind
            break

        if not symbol_kind:
            continue

        end_line = find_brace_block_end(lines, index)
        chunks.append(
            make_chunk(
                relative_path,
                language,
                lines,
                symbol_name,
                symbol_kind,
                index + 1,
                end_line,
            )
        )

    return dedupe_chunks(chunks)


def extract_c_like_chunks(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    chunks: List[Dict] = []

    for index, line in enumerate(lines):
        symbol_name: Optional[str] = None
        symbol_kind: Optional[str] = None

        for pattern, kind in (
            (C_LIKE_CLASS_PATTERN, "class"),
            (C_LIKE_FUNCTION_PATTERN, "function"),
        ):
            match = pattern.match(line)
            if not match:
                continue
            symbol_name = match.group(1)
            if symbol_name in RESERVED_KEYWORDS:
                symbol_name = None
                continue
            symbol_kind = kind
            break

        if not symbol_kind or not symbol_name:
            continue

        end_line = find_brace_block_end(lines, index)
        chunks.append(
            make_chunk(
                relative_path,
                language,
                lines,
                symbol_name,
                symbol_kind,
                index + 1,
                end_line,
            )
        )

    return dedupe_chunks(chunks)


def extract_fallback_chunk(content: str, relative_path: str, language: str) -> List[Dict]:
    lines = content.splitlines()
    if not lines:
        return []
    return [
        make_chunk(
            relative_path,
            language,
            lines,
            Path(relative_path).stem,
            "file",
            1,
            len(lines),
        )
    ]


def extract_legacy_chunks(relative_path: str, content: str) -> List[Dict]:
    language = get_language(relative_path)
    suffix = Path(relative_path).suffix.lower()

    if suffix == ".py":
        chunks = extract_python_chunks(content, relative_path, language)
    elif suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}:
        chunks = extract_javascript_chunks(content, relative_path, language)
    elif suffix == ".go":
        chunks = extract_go_chunks(content, relative_path, language)
    elif suffix == ".rs":
        chunks = extract_rust_chunks(content, relative_path, language)
    elif suffix in {".cpp", ".c", ".h", ".hpp", ".java"}:
        chunks = extract_c_like_chunks(content, relative_path, language)
    else:
        chunks = []

    return chunks or extract_fallback_chunk(content, relative_path, language)
