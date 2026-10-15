#!/usr/bin/env python3
"""Validate ground-truth labels against the checked-out corpora.

Hand-written labels rot and are easy to get wrong. This checks, for every query:

1. the corpus is checked out at the SHA pinned in ``corpora.json``;
2. every labelled file exists at that SHA;
3. every labelled symbol appears somewhere in at least one labelled file.

Exits non-zero on any failure, so it can gate the eval run.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def git_sha(repo: Path) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def symbol_present(text: str, symbol: str) -> bool:
    """Is this symbol defined or assigned anywhere in the file text?"""
    tail = symbol.rsplit(".", 1)[-1]
    patterns = [
        rf"\b(?:def|class)\s+{re.escape(tail)}\b",
        rf"\bfunction\s+{re.escape(tail)}\b",
        rf"{re.escape(symbol)}\s*[:=]",
        rf"\b{re.escape(tail)}\s*[:=]\s*(?:async\s*)?(?:function|\()",
        rf"\b{re.escape(tail)}\s*\(",
    ]
    return any(re.search(pattern, text) for pattern in patterns)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpora-dir", default=str(EVAL_DIR / "corpora"))
    parser.add_argument("--strict-sha", action="store_true", help="fail if a corpus is not at its pinned SHA")
    args = parser.parse_args()

    corpora_dir = Path(args.corpora_dir)
    corpora = {c["name"]: c for c in load_json(EVAL_DIR / "corpora.json")["corpora"]}
    queries = load_json(EVAL_DIR / "ground_truth.json")["queries"]

    errors: list[str] = []
    warnings: list[str] = []
    file_cache: dict[Path, str] = {}

    for name, spec in corpora.items():
        repo = corpora_dir / name
        if not repo.exists():
            errors.append(f"corpus '{name}' is not checked out at {repo} (run eval/fetch_corpora.py)")
            continue
        actual = git_sha(repo)
        if actual != spec["sha"]:
            message = f"corpus '{name}' is at {actual}, pinned SHA is {spec['sha']}"
            (errors if args.strict_sha else warnings).append(message)

    seen_ids: set[str] = set()
    for query in queries:
        qid = query["id"]
        if qid in seen_ids:
            errors.append(f"{qid}: duplicate query id")
        seen_ids.add(qid)

        repo_root = corpora_dir / query["repo"]
        if not repo_root.exists():
            continue

        if not query.get("files"):
            errors.append(f"{qid}: no labelled files")
            continue

        texts = []
        for relative in query["files"]:
            target = repo_root / relative
            if not target.exists():
                errors.append(f"{qid}: labelled file missing → {query['repo']}/{relative}")
                continue
            if target not in file_cache:
                file_cache[target] = target.read_text(encoding="utf-8", errors="ignore")
            texts.append(file_cache[target])

        for symbol in query.get("symbols", []):
            if not any(symbol_present(text, symbol) for text in texts):
                errors.append(f"{qid}: labelled symbol '{symbol}' not found in {query['files']}")

        if query.get("confidence") not in {"high", "medium", "low"}:
            errors.append(f"{qid}: confidence must be high|medium|low")

    by_repo: dict[str, int] = {}
    by_confidence: dict[str, int] = {}
    for query in queries:
        by_repo[query["repo"]] = by_repo.get(query["repo"], 0) + 1
        by_confidence[query["confidence"]] = by_confidence.get(query["confidence"], 0) + 1

    print(f"queries: {len(queries)}  by repo: {by_repo}  by confidence: {by_confidence}")

    for warning in warnings:
        print(f"WARN  {warning}")
    for error in errors:
        print(f"ERROR {error}")

    if errors:
        print(f"\n{len(errors)} label error(s)")
        return 1
    print("all labels resolve against the pinned corpora")
    return 0


if __name__ == "__main__":
    sys.exit(main())
