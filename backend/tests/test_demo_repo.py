"""The demo's prebuilt index must be what indexing the bundled source would give."""

from __future__ import annotations

import demo_repo
from indexer import build_index


def test_prebuilt_index_is_up_to_date(tmp_path):
    """If this fails after a chunker change, run: python backend/demo_repo.py"""
    loaded = demo_repo.load_demo_index(tmp_path, chunker="ast")
    fresh = build_index(tmp_path / demo_repo.DEMO_NAME, chunker="ast")
    assert loaded.chunks == fresh.chunks
    assert loaded.doc_frequencies == fresh.doc_frequencies
    assert loaded.average_document_length == fresh.average_document_length


def test_terms_are_shared_like_in_a_fresh_index(tmp_path):
    """Unshared strings would roughly double the demo's memory."""
    chunks = demo_repo.load_demo_index(tmp_path, chunker="ast").chunks
    copies = {id(term) for chunk in chunks for term in chunk["term_freqs"] if term == "flask"}
    assert len(copies) == 1


def test_other_chunkers_index_the_source_instead(tmp_path):
    index = demo_repo.load_demo_index(tmp_path, chunker="legacy")
    assert index.chunks and all(not chunk["context_header"] for chunk in index.chunks)
