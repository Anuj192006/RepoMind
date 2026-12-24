"""Tests for the tree-sitter chunker and its context headers."""

from __future__ import annotations

import hashlib
from itertools import pairwise

import pytest
from chunking import (
    MAX_CHUNK_LINES,
    build_context_header,
    extract_ast_spans,
    split_oversized,
)
from documents import MAX_CHUNK_CHARS, embed_text_of
from indexer import chunk_file

EXPRESS_STYLE_JS = """\
var deprecate = require('depd')('express');
var send = require('send');
var merge = require('utils-merge');

var res = Object.create(http.ServerResponse.prototype)

res.status = function status(code) {
  this.statusCode = code;
  return this;
};

res.sendFile = function sendFile(path, options, callback) {
  var opts = merge({}, options);
  send(this.req, path, opts).pipe(this);
};

exports.compileETag = function(val) {
  return val;
};

Route.prototype.dispatch = function dispatch(req, res, done) {
  next();
};

app.get('/users/:id', function (req, res) {
  res.send(1);
});
"""


def names_in(source: str, path: str = "lib/response.js") -> list[str]:
    spans = extract_ast_spans(path, source)
    assert spans is not None
    return [span.symbol_name for span in spans]


class TestAssignmentForms:
    """The shapes the old regex chunker could not see at all."""

    @pytest.mark.parametrize(
        "symbol",
        ["res.status", "res.sendFile", "exports.compileETag", "Route.prototype.dispatch"],
    )
    def test_finds_assignment_assigned_functions(self, symbol):
        assert symbol in names_in(EXPRESS_STYLE_JS)

    def test_finds_route_registration(self):
        assert "GET /users/:id" in names_in(EXPRESS_STYLE_JS)

    def test_route_is_classified_as_route_handler(self):
        spans = extract_ast_spans("lib/response.js", EXPRESS_STYLE_JS)
        route = next(span for span in spans if span.symbol_name == "GET /users/:id")
        assert route.symbol_kind == "route_handler"

    def test_legacy_chunker_misses_them(self):
        """Documents the gap this replaced, so a regression is obvious."""
        legacy = chunk_file("lib/response.js", EXPRESS_STYLE_JS, chunker="legacy")
        legacy_names = {chunk["symbol_name"] for chunk in legacy}
        assert "res.sendFile" not in legacy_names

        ast_names = {chunk["symbol_name"] for chunk in chunk_file("lib/response.js", EXPRESS_STYLE_JS)}
        assert "res.sendFile" in ast_names


PYTHON_SOURCE = '''\
import os
from flask import request

CONSTANT = 1


def module_level(value):
    """A plain function."""
    return value


class SessionInterface:
    """Docstring for the class."""

    salt = "cookie-session"

    def save_session(self, app, session, response):
        return os.path.join("a", "b")

    def open_session(self, app, req):
        return request.cookies


@app.route("/hello")
def hello_handler():
    return "hi"
'''


class TestPythonChunking:
    def test_finds_functions_classes_and_methods(self):
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        names = [span.symbol_name for span in spans]
        assert "module_level" in names
        assert "SessionInterface" in names
        assert "save_session" in names
        assert "open_session" in names

    def test_method_records_enclosing_class(self):
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        save = next(span for span in spans if span.symbol_name == "save_session")
        assert save.enclosing == ("SessionInterface",)
        assert save.symbol_kind == "method"

    def test_class_chunk_stops_before_first_method(self):
        """The class chunk carries the docstring and fields, not the whole body."""
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        klass = next(span for span in spans if span.symbol_name == "SessionInterface")
        save = next(span for span in spans if span.symbol_name == "save_session")
        assert klass.end_line < save.start_line

    def test_decorated_route_is_a_route_handler(self):
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        handler = next(span for span in spans if span.symbol_name == "hello_handler")
        assert handler.symbol_kind == "route_handler"

    def test_decorator_is_inside_the_span(self):
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        handler = next(span for span in spans if span.symbol_name == "hello_handler")
        lines = PYTHON_SOURCE.splitlines()
        assert "@app.route" in lines[handler.start_line - 1]


TSX_SOURCE = """\
import React from 'react';

interface Props { name: string }

type Mode = 'light' | 'dark';

export default function Card({ name }: Props) {
  return <div>{name}</div>;
}

export const useToggle = (): boolean => {
  return true;
};
"""


class TestTypeScriptChunking:
    def test_interface_and_type_alias(self):
        spans = extract_ast_spans("src/Card.tsx", TSX_SOURCE)
        kinds = {span.symbol_name: span.symbol_kind for span in spans}
        assert kinds.get("Props") == "interface"
        assert kinds.get("Mode") == "type"

    def test_component_and_hook_classification(self):
        spans = extract_ast_spans("src/Card.tsx", TSX_SOURCE)
        kinds = {span.symbol_name: span.symbol_kind for span in spans}
        assert kinds.get("Card") == "component"
        assert kinds.get("useToggle") == "hook"

    def test_plain_capitalised_js_function_is_not_a_component(self):
        source = "function Route(path) { this.path = path; }\n"
        spans = extract_ast_spans("lib/router/route.js", source)
        assert spans[0].symbol_kind != "component"


class TestContextHeader:
    def test_header_carries_path_symbol_signature_and_imports(self):
        spans = extract_ast_spans("lib/response.js", EXPRESS_STYLE_JS)
        span = next(s for s in spans if s.symbol_name == "res.sendFile")
        header = build_context_header("lib/response.js", span)

        assert "path: lib/response.js" in header
        assert "symbol: res.sendFile" in header
        assert "signature:" in header and "sendFile" in header
        assert "imports:" in header
        assert "send" in header

    def test_header_includes_enclosing_class(self):
        spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        span = next(s for s in spans if s.symbol_name == "save_session")
        assert "class: SessionInterface" in build_context_header("app/sessions.py", span)

    def test_header_uses_language_comment_syntax(self):
        py_spans = extract_ast_spans("app/sessions.py", PYTHON_SOURCE)
        assert build_context_header("app/sessions.py", py_spans[0]).startswith("#")

        js_spans = extract_ast_spans("lib/response.js", EXPRESS_STYLE_JS)
        assert build_context_header("lib/response.js", js_spans[0]).startswith("//")

    def test_embed_text_is_header_plus_body_and_code_stays_clean(self):
        chunks = chunk_file("lib/response.js", EXPRESS_STYLE_JS)
        chunk = next(c for c in chunks if c["symbol_name"] == "res.sendFile")

        assert embed_text_of(chunk).startswith("// path: lib/response.js")
        assert chunk["content"] in embed_text_of(chunk)
        # What the UI renders must not contain the synthetic header.
        assert "// path:" not in chunk["content"]


class TestChunkMemory:
    """A 512 MB instance holds every chunk of the indexed repo. On django (41k
    chunks) the ast chunker retained ~76 MiB more than legacy, mostly a second copy
    of each body in a stored `embed_text`. These pin the layout that removed it.
    See docs/adr/0002-tree-sitter-chunker-behind-a-flag.md."""

    @pytest.mark.parametrize("chunker", ["ast", "legacy"])
    def test_body_is_stored_once(self, chunker):
        for chunk in chunk_file("lib/response.js", EXPRESS_STYLE_JS, chunker=chunker):
            assert "embed_text" not in chunk

    @pytest.mark.parametrize("chunker", ["ast", "legacy"])
    def test_content_hash_still_addresses_header_plus_body(self, chunker):
        """Incremental re-indexing and the vector cache key on this hash, so it
        must not change when the stored layout does."""
        for chunk in chunk_file("lib/response.js", EXPRESS_STYLE_JS, chunker=chunker):
            assert chunk["content_hash"] == hashlib.sha256(embed_text_of(chunk).encode("utf-8")).hexdigest()

    def test_legacy_embed_text_is_just_the_body(self):
        for chunk in chunk_file("lib/response.js", EXPRESS_STYLE_JS, chunker="legacy"):
            assert embed_text_of(chunk) == chunk["content"]

    @pytest.mark.parametrize("chunker", ["ast", "legacy"])
    def test_chunks_of_one_file_share_their_path_terms(self, chunker):
        chunks = chunk_file("app/sessions.py", PYTHON_SOURCE, chunker=chunker)
        assert len(chunks) > 1
        assert all(chunk["path_terms"] is chunks[0]["path_terms"] for chunk in chunks)
        assert isinstance(chunks[0]["path_terms"], frozenset)

    def test_terms_are_interned(self):
        a, b = chunk_file("lib/response.js", EXPRESS_STYLE_JS)[:2]
        shared = set(a["term_freqs"]) & set(b["term_freqs"])
        assert shared
        for term in shared:
            left = next(key for key in a["term_freqs"] if key == term)
            right = next(key for key in b["term_freqs"] if key == term)
            assert left is right


class TestOversizedSplitting:
    @staticmethod
    def _big_function(body_lines: int) -> str:
        body = "\n".join(f"    const x{index} = {index};" for index in range(body_lines))
        return f"function huge(a) {{\n{body}\n}}\n"

    def test_long_function_is_split(self):
        source = self._big_function(MAX_CHUNK_LINES * 3)
        spans = extract_ast_spans("lib/huge.js", source)
        parts = [span for span in spans if span.symbol_name == "huge"]
        assert len(parts) > 1

    def test_every_part_keeps_the_context_header(self):
        source = self._big_function(MAX_CHUNK_LINES * 3)
        chunks = [c for c in chunk_file("lib/huge.js", source) if c["symbol_name"] == "huge"]
        assert len(chunks) > 1
        for chunk in chunks:
            assert "path: lib/huge.js" in chunk["context_header"]
            assert "symbol: huge" in chunk["context_header"]
            assert "part:" in chunk["context_header"]

    def test_parts_are_numbered_and_consistent(self):
        source = self._big_function(MAX_CHUNK_LINES * 3)
        parts = [s for s in extract_ast_spans("lib/huge.js", source) if s.symbol_name == "huge"]
        total = parts[0].part_total
        assert total == len(parts)
        assert [part.part_index for part in parts] == list(range(1, total + 1))

    def test_parts_cover_the_whole_span_without_gaps_or_overlap(self):
        source = self._big_function(MAX_CHUNK_LINES * 3)
        parts = [s for s in extract_ast_spans("lib/huge.js", source) if s.symbol_name == "huge"]
        for earlier, later in pairwise(parts):
            assert later.start_line == earlier.end_line + 1

    def test_parts_have_distinct_ids(self):
        source = self._big_function(MAX_CHUNK_LINES * 3)
        chunks = [c for c in chunk_file("lib/huge.js", source) if c["symbol_name"] == "huge"]
        assert len({chunk["id"] for chunk in chunks}) == len(chunks)

    def test_small_function_is_not_split(self):
        spans = extract_ast_spans("lib/small.js", "function tiny() { return 1; }\n")
        assert all(span.part_total == 1 for span in spans)

    def test_split_oversized_is_a_noop_under_budget(self):
        from chunking import ChunkSpan

        span = ChunkSpan(symbol_name="f", symbol_kind="function", start_line=1, end_line=3)
        assert split_oversized(span, ["a", "b", "c"]) == [span]


class TestFallbackBehaviour:
    def test_unsupported_language_returns_none(self):
        assert extract_ast_spans("main.go", "func main() {}\n") is None
        assert extract_ast_spans("a.cpp", "int main(){}\n") is None

    def test_other_languages_still_chunk_via_legacy(self):
        chunks = chunk_file("main.go", "func Handle(w, r) {\n\treturn\n}\n")
        assert chunks
        assert any(chunk["symbol_name"] == "Handle" for chunk in chunks)

    def test_broken_syntax_does_not_raise(self):
        chunks = chunk_file("broken.py", "def (((:\n  ???\n")
        assert isinstance(chunks, list)

    def test_empty_file_produces_no_chunks(self):
        assert chunk_file("empty.py", "") == []

    def test_symbol_free_file_falls_back_to_a_file_chunk(self):
        chunks = chunk_file("config.py", "DEBUG = True\nPORT = 8000\n")
        assert len(chunks) == 1
        assert chunks[0]["symbol_kind"] == "file"


class TestDeterminism:
    def test_same_input_gives_identical_chunks(self):
        first = chunk_file("lib/response.js", EXPRESS_STYLE_JS)
        second = chunk_file("lib/response.js", EXPRESS_STYLE_JS)
        assert [chunk["id"] for chunk in first] == [chunk["id"] for chunk in second]
        assert [chunk["content_hash"] for chunk in first] == [chunk["content_hash"] for chunk in second]

    def test_spans_are_sorted_by_position(self):
        spans = extract_ast_spans("lib/response.js", EXPRESS_STYLE_JS)
        starts = [span.start_line for span in spans]
        assert starts == sorted(starts)


def test_functions_on_one_minified_line_do_not_each_store_the_whole_line():
    line = "".join(f"function f{i}(a){{return a+{i}}};" for i in range(5_000))
    chunks = chunk_file("dist/bundle.js", line)
    assert len(chunks) > 100
    assert max(len(chunk["content"]) for chunk in chunks) == MAX_CHUNK_CHARS
