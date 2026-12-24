"""Tree-sitter chunking at function/class boundaries, with structural context headers.

Replaces the regex + brace-matching chunkers for Python, JavaScript and TypeScript.
The regex path missed the most common shapes in real code — ``exports.foo = function
(){}``, ``Route.prototype.dispatch = function dispatch(){}``, ``res.status = function
status(){}``, ``app.get('/x', handler)`` — which is most of Express's public surface.

Each chunk carries a context header that is prepended to the text used for embedding
and lexical indexing (never to the code shown in the UI):

    // path: express/lib/router/route.js
    // class: Route
    // signature: Route.prototype.dispatch = function dispatch(req, res, done)
    // imports: Layer, methods, flatten
    // part: 2/3

Without it an embedded chunk is an anonymous code blob: a query like "how does express
dispatch a route" has nothing to match beyond the body tokens. Oversized functions are
split across several chunks and *every* part repeats the header.

Languages other than Python/JS/TS return ``None`` from :func:`extract_ast_spans` so the
caller can fall back to the original regex extractors.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from text_utils import get_language

MAX_CHUNK_LINES = 120
MAX_CHUNK_CHARS = 4000
MAX_HEADER_IMPORTS = 8

PYTHON_SUFFIXES = {".py"}
JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs"}
TS_SUFFIXES = {".ts", ".tsx", ".mts", ".cts"}
AST_SUFFIXES = PYTHON_SUFFIXES | JS_SUFFIXES | TS_SUFFIXES

ROUTE_METHODS = ("get", "post", "put", "patch", "delete", "options", "head", "all", "use")

_PARSER_CACHE: dict[str, object] = {}
_LOAD_FAILED: dict[str, str] = {}


def _comment_prefix(language: str) -> str:
    return "#" if language == "python" else "//"


@dataclass
class ChunkSpan:
    """One indexable unit of code, before it is turned into an index document."""

    symbol_name: str | None
    symbol_kind: str
    start_line: int
    end_line: int
    signature: str = ""
    enclosing: tuple[str, ...] = ()
    part_index: int = 1
    part_total: int = 1
    imports: tuple[str, ...] = field(default=())

    @property
    def is_split(self) -> bool:
        return self.part_total > 1


def _grammar(kind: str):
    """Load and cache a tree-sitter parser. Missing grammars degrade, never raise."""
    if kind in _PARSER_CACHE:
        return _PARSER_CACHE[kind]
    if kind in _LOAD_FAILED:
        return None

    try:
        from tree_sitter import Language, Parser

        if kind == "python":
            import tree_sitter_python as mod

            language = Language(mod.language())
        elif kind == "javascript":
            import tree_sitter_javascript as mod

            language = Language(mod.language())
        elif kind == "tsx":
            import tree_sitter_typescript as mod

            language = Language(mod.language_tsx())
        elif kind == "typescript":
            import tree_sitter_typescript as mod

            language = Language(mod.language_typescript())
        else:
            _LOAD_FAILED[kind] = f"unknown grammar {kind}"
            return None

        parser = Parser(language)
    except Exception as exc:  # pragma: no cover - depends on install
        _LOAD_FAILED[kind] = str(exc)
        return None

    _PARSER_CACHE[kind] = parser
    return parser


def grammar_kind_for(relative_path: str) -> str | None:
    suffix = Path(relative_path).suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        return "python"
    if suffix in JS_SUFFIXES:
        return "javascript"
    if suffix in {".tsx"}:
        return "tsx"
    if suffix in TS_SUFFIXES:
        # The tsx grammar is a superset of typescript and handles .ts fine, but the
        # dedicated one is stricter about JSX-free syntax like `<T>expr` casts.
        return "typescript"
    return None


GRAMMAR_KINDS = ("python", "javascript", "typescript", "tsx")


def grammar_status() -> dict[str, bool]:
    """Which grammars load on this host. A failed one makes ast fall back to legacy
    for that language without any error, so /api/health reports this."""
    return {kind: _grammar(kind) is not None for kind in GRAMMAR_KINDS}


def tree_sitter_available(relative_path: str = "x.py") -> bool:
    kind = grammar_kind_for(relative_path)
    return bool(kind) and _grammar(kind) is not None


def _node_text(node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def _first_line_of(node, source: bytes, lines: Sequence[str]) -> str:
    """A readable one-line signature for a node."""
    start = node.start_point[0]
    text = lines[start].strip() if start < len(lines) else ""
    # Multi-line signatures: keep appending until the parameter list closes.
    if text.count("(") > text.count(")") and start + 1 < len(lines):
        for offset in range(1, 4):
            if start + offset >= len(lines):
                break
            text += " " + lines[start + offset].strip()
            if text.count("(") <= text.count(")"):
                break
    text = re.sub(r"\s+", " ", text).strip()
    for trailer in ("{", ":"):
        if text.endswith(trailer):
            text = text[:-1].strip()
    return text[:240]


# --------------------------------------------------------------------------------------
# imports
# --------------------------------------------------------------------------------------

PY_IMPORT_TYPES = {"import_statement", "import_from_statement", "future_import_statement"}
JS_IMPORT_TYPES = {"import_statement"}


def _collect_imports(root, source: bytes, kind: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return ``(import_line, bound_names)`` for every top-level import.

    Includes CommonJS ``const x = require('y')`` because Express and most Node code
    predates ESM.
    """
    results: list[tuple[str, tuple[str, ...]]] = []

    for child in root.named_children:
        text = _node_text(child, source).strip()
        if not text:
            continue

        if kind == "python":
            if child.type not in PY_IMPORT_TYPES:
                continue
        else:
            is_esm = child.type in JS_IMPORT_TYPES
            is_require = (
                child.type in {"lexical_declaration", "variable_declaration", "expression_statement"}
                and "require(" in text
            )
            if not (is_esm or is_require):
                continue

        one_line = re.sub(r"\s+", " ", text)[:200]
        names = tuple(
            name
            for name in re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", one_line)
            if name not in {"import", "from", "require", "const", "let", "var", "as", "default"}
        )
        if names:
            results.append((one_line, names))

    return results


def _relevant_imports(body: str, imports: Sequence[tuple[str, tuple[str, ...]]]) -> tuple[str, ...]:
    """Imports whose bound names actually appear in this chunk's body."""
    body_names = set(re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", body))
    selected: list[str] = []
    for _line, names in imports:
        hit = [name for name in names if name in body_names]
        if hit:
            selected.extend(hit)
    deduped: list[str] = []
    for name in selected:
        if name not in deduped:
            deduped.append(name)
    return tuple(deduped[:MAX_HEADER_IMPORTS])


# --------------------------------------------------------------------------------------
# symbol classification (mirrors the original classify_js_symbol rules)
# --------------------------------------------------------------------------------------


def classify_symbol(
    symbol_name: str | None,
    relative_path: str,
    body: str,
    base_kind: str,
    *,
    language: str,
) -> str:
    if base_kind in {"route_handler", "class", "interface", "type", "file"}:
        return base_kind

    name = symbol_name or ""
    tail = name.rsplit(".", 1)[-1]
    normalized_path = relative_path.replace("\\", "/")

    if language in {"javascript", "typescript"}:
        if tail.startswith("use") and len(tail) > 3 and tail[3].isupper():
            return "hook"
        # The original heuristic treated any capitalised name as a React component,
        # which mislabels plain constructors like Express's `function Route(path)`.
        # Require actual JSX evidence, or a .jsx/.tsx file, before claiming component.
        looks_like_jsx = bool(re.search(r"return\s*\(?\s*<[A-Za-z/>]", body))
        in_jsx_file = normalized_path.endswith((".jsx", ".tsx"))
        if looks_like_jsx or (in_jsx_file and tail[:1].isupper()):
            return "component"

    if "/api/" in normalized_path or re.search(r"\b(req|request)\b[\s\S]{0,400}?\b(res|response)\b", body):
        return "api_function"
    if "utils" in normalized_path or "helpers" in normalized_path:
        return "utility_function"
    return base_kind


# --------------------------------------------------------------------------------------
# span collection
# --------------------------------------------------------------------------------------

PY_FUNC_TYPES = {"function_definition"}
PY_CLASS_TYPES = {"class_definition"}
JS_FUNC_TYPES = {
    "function_declaration",
    "generator_function_declaration",
    "method_definition",
    "function_expression",
    "arrow_function",
    "function_signature",
    "abstract_method_signature",
}
JS_CLASS_TYPES = {"class_declaration", "abstract_class_declaration", "class"}
TS_TYPE_TYPES = {"interface_declaration", "type_alias_declaration", "enum_declaration"}


def _unwrap(node):
    """Step through export/decorator wrappers to the definition they wrap."""
    while node.type in {"export_statement", "decorated_definition", "ambient_declaration"}:
        inner = None
        for child in node.named_children:
            if child.type in (
                PY_FUNC_TYPES | PY_CLASS_TYPES | JS_FUNC_TYPES | JS_CLASS_TYPES | TS_TYPE_TYPES
                | {"lexical_declaration", "variable_declaration"}
            ):
                inner = child
                break
        if inner is None:
            return node
        node = inner
    return node


def _name_of(node, source: bytes) -> str | None:
    field_name = node.child_by_field_name("name")
    if field_name is not None:
        return _node_text(field_name, source)
    return None


def _declarator_function(node, source: bytes) -> tuple[str, object] | None:
    """``const foo = () => {}`` / ``const foo = function(){}`` → (name, function node)."""
    for declarator in node.named_children:
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name_node is None or value is None:
            continue
        if value.type in {"arrow_function", "function_expression", "function"}:
            return _node_text(name_node, source), declarator
    return None


def _assignment_function(node, source: bytes) -> tuple[str, object] | None:
    """``res.status = function status(){}`` / ``exports.etag = function(){}``."""
    if node.type != "expression_statement":
        return None
    for child in node.named_children:
        if child.type != "assignment_expression":
            continue
        left = child.child_by_field_name("left")
        right = child.child_by_field_name("right")
        if left is None or right is None:
            continue
        if right.type in {"arrow_function", "function_expression", "function"}:
            return re.sub(r"\s+", "", _node_text(left, source)), child
    return None


def _route_call(node, source: bytes) -> tuple[str, object] | None:
    """``app.get('/users/:id', handler)`` → ("GET /users/:id", call node)."""
    if node.type != "expression_statement":
        return None
    for child in node.named_children:
        if child.type != "call_expression":
            continue
        function_node = child.child_by_field_name("function")
        arguments = child.child_by_field_name("arguments")
        if function_node is None or arguments is None:
            continue
        if function_node.type != "member_expression":
            continue
        obj = function_node.child_by_field_name("object")
        prop = function_node.child_by_field_name("property")
        if obj is None or prop is None:
            continue
        obj_text = _node_text(obj, source)
        method = _node_text(prop, source).lower()
        if method not in ROUTE_METHODS:
            continue
        if obj_text.split(".")[-1] not in {"app", "router", "Router"}:
            continue
        has_handler = any(
            arg.type in {"arrow_function", "function_expression", "function", "identifier", "member_expression"}
            for arg in arguments.named_children
        )
        if not has_handler:
            continue
        literal = next((arg for arg in arguments.named_children if arg.type in {"string", "template_string"}), None)
        route_path = re.sub(r"['\"`]", "", _node_text(literal, source)) if literal is not None else "/"
        return f"{method.upper()} {route_path}", child
    return None


def _python_base_kind(node, parents: Sequence[str], source: bytes) -> str:
    if node.type in PY_CLASS_TYPES:
        return "class"
    base = "method" if parents else "function"
    parent = node.parent
    if parent is not None and parent.type == "decorated_definition":
        decorators = " ".join(
            _node_text(child, source) for child in parent.named_children if child.type == "decorator"
        ).lower()
        if any(f".{method}(" in decorators or f"@{method}(" in decorators for method in ROUTE_METHODS):
            return "route_handler"
        if ".route(" in decorators:
            return "route_handler"
    return base


def _collect_spans(root, source: bytes, lines: Sequence[str], relative_path: str, kind: str) -> list[ChunkSpan]:
    language = get_language(relative_path)
    imports = _collect_imports(root, source, kind)
    spans: list[ChunkSpan] = []

    def emit(
        node,
        symbol_name: str | None,
        base_kind: str,
        enclosing: tuple[str, ...],
        *,
        end_override: int | None = None,
    ) -> None:
        start_line = node.start_point[0] + 1
        end_line = (end_override if end_override is not None else node.end_point[0] + 1)
        if end_line < start_line:
            return
        body = "\n".join(lines[start_line - 1 : end_line])
        if not body.strip():
            return
        spans.append(
            ChunkSpan(
                symbol_name=symbol_name,
                symbol_kind=classify_symbol(symbol_name, relative_path, body, base_kind, language=language),
                start_line=start_line,
                end_line=end_line,
                signature=_first_line_of(node, source, lines),
                enclosing=enclosing,
                imports=_relevant_imports(body, imports),
            )
        )

    def visit(node, enclosing: tuple[str, ...]) -> None:
        target = _unwrap(node)

        # --- classes -------------------------------------------------------------
        if target.type in PY_CLASS_TYPES | JS_CLASS_TYPES:
            class_name = _name_of(target, source) or "anonymous"
            body_node = target.child_by_field_name("body")
            members = []
            if body_node is not None:
                for child in body_node.named_children:
                    inner = _unwrap(child)
                    if inner.type in PY_FUNC_TYPES | JS_FUNC_TYPES:
                        members.append(child)

            if members:
                # Emit the class *header* (docstring, fields, signature) up to the first
                # member, then each member separately. Avoids indexing a 1200-line class
                # body twice.
                first_member_start = min(child.start_point[0] + 1 for child in members)
                emit(
                    target,
                    class_name,
                    "class",
                    enclosing,
                    end_override=max(target.start_point[0] + 1, first_member_start - 1),
                )
            else:
                emit(target, class_name, "class", enclosing)

            if body_node is not None:
                for child in body_node.named_children:
                    visit(child, enclosing + (class_name,))
            return

        # --- TS interfaces / type aliases / enums --------------------------------
        if target.type in TS_TYPE_TYPES:
            base = {
                "interface_declaration": "interface",
                "type_alias_declaration": "type",
                "enum_declaration": "type",
            }[target.type]
            emit(target, _name_of(target, source), base, enclosing)
            return

        # --- plain functions / methods -------------------------------------------
        if target.type in PY_FUNC_TYPES:
            name = _name_of(target, source)
            base_kind = _python_base_kind(target, enclosing, source)
            decorated = target.parent is not None and target.parent.type == "decorated_definition"
            node_for_span = target.parent if decorated else target
            emit(node_for_span, name, base_kind, enclosing)
            for child in target.named_children:
                if child.type == "block":
                    for inner in child.named_children:
                        if _unwrap(inner).type in PY_FUNC_TYPES | PY_CLASS_TYPES:
                            visit(inner, enclosing + ((name or "anonymous"),))
            return

        if target.type in {
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "function_signature",
            "abstract_method_signature",
        }:
            emit(target, _name_of(target, source), "method" if enclosing else "function", enclosing)
            return

        # --- JS/TS assignment and declarator function forms ----------------------
        if kind != "python":
            route = _route_call(target, source)
            if route is not None:
                name, node_ref = route
                emit(node_ref, name, "route_handler", enclosing)
                return

            assigned = _assignment_function(target, source)
            if assigned is not None:
                name, node_ref = assigned
                emit(node_ref, name, "function", enclosing)
                return

            if target.type in {"lexical_declaration", "variable_declaration"}:
                declared = _declarator_function(target, source)
                if declared is not None:
                    name, node_ref = declared
                    emit(node_ref, name, "function", enclosing)
                    return

        for child in node.named_children:
            visit(child, enclosing)

    for child in root.named_children:
        visit(child, ())

    return spans


# --------------------------------------------------------------------------------------
# oversize splitting
# --------------------------------------------------------------------------------------


def split_oversized(span: ChunkSpan, lines: Sequence[str]) -> list[ChunkSpan]:
    """Split a span that exceeds the size budget, repeating context on every part."""
    total_lines = span.end_line - span.start_line + 1
    body = "\n".join(lines[span.start_line - 1 : span.end_line])
    if total_lines <= MAX_CHUNK_LINES and len(body) <= MAX_CHUNK_CHARS:
        return [span]

    # Choose a part size that satisfies both the line and char budget.
    parts_by_lines = (total_lines + MAX_CHUNK_LINES - 1) // MAX_CHUNK_LINES
    parts_by_chars = (len(body) + MAX_CHUNK_CHARS - 1) // MAX_CHUNK_CHARS
    part_total = max(1, parts_by_lines, parts_by_chars)
    step = max(1, (total_lines + part_total - 1) // part_total)

    pieces: list[ChunkSpan] = []
    index = 1
    cursor = span.start_line
    while cursor <= span.end_line:
        end = min(span.end_line, cursor + step - 1)
        pieces.append(
            ChunkSpan(
                symbol_name=span.symbol_name,
                symbol_kind=span.symbol_kind,
                start_line=cursor,
                end_line=end,
                signature=span.signature,
                enclosing=span.enclosing,
                part_index=index,
                part_total=part_total,
                imports=span.imports,
            )
        )
        cursor = end + 1
        index += 1

    actual_total = len(pieces)
    for piece in pieces:
        piece.part_total = actual_total
    return pieces


# --------------------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------------------


def build_context_header(relative_path: str, span: ChunkSpan, *, language: str | None = None) -> str:
    """The structural preamble prepended to a chunk's embedded/indexed text."""
    language = language or get_language(relative_path)
    prefix = _comment_prefix(language)
    lines = [f"{prefix} path: {relative_path}"]

    if span.enclosing:
        lines.append(f"{prefix} class: {'.'.join(span.enclosing)}")
    if span.symbol_name:
        lines.append(f"{prefix} symbol: {span.symbol_name} ({span.symbol_kind})")
    if span.signature:
        lines.append(f"{prefix} signature: {span.signature}")
    if span.imports:
        lines.append(f"{prefix} imports: {', '.join(span.imports)}")
    if span.is_split:
        lines.append(f"{prefix} part: {span.part_index}/{span.part_total}")

    return "\n".join(lines)


def extract_ast_spans(relative_path: str, content: str) -> list[ChunkSpan] | None:
    """Chunk spans for a Python/JS/TS file, or ``None`` if unsupported/unparseable.

    ``None`` means "caller should fall back"; an empty list means "parsed fine, found
    no symbols" (e.g. a config-only module), which the caller turns into a file chunk.
    """
    suffix = Path(relative_path).suffix.lower()
    if suffix not in AST_SUFFIXES:
        return None

    kind = grammar_kind_for(relative_path)
    if kind is None:
        return None
    parser = _grammar(kind)
    if parser is None:
        return None

    source = content.encode("utf-8", errors="ignore")
    try:
        tree = parser.parse(source)
    except Exception:
        return None

    if tree.root_node.has_error and kind == "typescript":
        # Retry .ts files with the JSX-capable grammar before giving up.
        fallback = _grammar("tsx")
        if fallback is not None:
            retry = fallback.parse(source)
            if not retry.root_node.has_error:
                tree = retry

    lines = content.splitlines()
    try:
        spans = _collect_spans(tree.root_node, source, lines, relative_path, kind)
    except Exception:
        return None

    expanded: list[ChunkSpan] = []
    for span in spans:
        expanded.extend(split_oversized(span, lines))

    # Deduplicate identical spans (a shape can match two forms) deterministically.
    seen = set()
    unique: list[ChunkSpan] = []
    for span in expanded:
        key = (span.start_line, span.end_line, span.symbol_name, span.symbol_kind, span.part_index)
        if key in seen:
            continue
        seen.add(key)
        unique.append(span)

    unique.sort(key=lambda s: (s.start_line, s.end_line, s.symbol_name or "", s.part_index))
    return unique
