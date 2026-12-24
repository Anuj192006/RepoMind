"""The demo repository: flask 3.0.3, bundled with a prebuilt index.

Indexing flask takes 6.7 s at the live instance's 0.15 CPU; loading the prebuilt index
takes about 0.3 s, and that happens on every cold start. The index is plain JSON.

Rebuild it after any change to the chunkers (a test fails if it is out of date):

    python backend/demo_repo.py
"""

from __future__ import annotations

import gzip
import json
import sys
import zipfile
from collections import Counter
from pathlib import Path
from typing import Dict, List

from indexer import build_index
from search_index import SearchIndex

DEMO_DIR = Path(__file__).resolve().parent / "demo"
DEMO_NAME = "flask-3.0.3"
SOURCE_ZIP = DEMO_DIR / f"{DEMO_NAME}.zip"
INDEX_FILE = DEMO_DIR / f"{DEMO_NAME}.index.json.gz"
INDEXED_WITH = "ast"


def dump_chunks(chunks: List[Dict]) -> bytes:
    rows = [
        {
            **chunk,
            "path_terms": sorted(chunk["path_terms"]),
            "symbol_terms": sorted(chunk["symbol_terms"]),
            "term_freqs": dict(sorted(chunk["term_freqs"].items())),
        }
        for chunk in chunks
    ]
    # mtime=0: the same chunks always give the same bytes.
    return gzip.compress(json.dumps(rows, separators=(",", ":")).encode(), mtime=0)


def load_chunks(data: bytes) -> List[Dict]:
    chunks = json.loads(gzip.decompress(data))
    for chunk in chunks:
        # Same sharing as documents.make_chunk: one string object per distinct term.
        chunk["path_terms"] = frozenset(map(sys.intern, chunk["path_terms"]))
        chunk["symbol_terms"] = frozenset(map(sys.intern, chunk["symbol_terms"]))
        chunk["term_freqs"] = Counter({sys.intern(term): n for term, n in chunk["term_freqs"].items()})
    return chunks


def load_demo_index(extract_to: Path, *, chunker: str) -> SearchIndex:
    """Unpack the demo's files (the editor pane reads them) and load its index."""
    with zipfile.ZipFile(SOURCE_ZIP) as archive:
        archive.extractall(extract_to)
    root = extract_to / DEMO_NAME
    if chunker != INDEXED_WITH:
        return build_index(root, chunker=chunker)
    index = SearchIndex()
    index.set_chunks(load_chunks(INDEX_FILE.read_bytes()), repo_path=root)
    return index


def main() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as workdir:
        with zipfile.ZipFile(SOURCE_ZIP) as archive:
            archive.extractall(workdir)
        index = build_index(Path(workdir) / DEMO_NAME, chunker=INDEXED_WITH)
    INDEX_FILE.write_bytes(dump_chunks(index.chunks))
    print(f"wrote {INDEX_FILE} ({len(index)} chunks)")


if __name__ == "__main__":
    main()
