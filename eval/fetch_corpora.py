#!/usr/bin/env python3
"""Clone the eval corpora at the exact SHAs pinned in ``corpora.json``.

Uses a depth-1 fetch of the single commit, so each repo costs a few MB rather than
its full history. Idempotent: a corpus already at the right SHA is left alone.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent


def run(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True)


def head_sha(repo: Path) -> str | None:
    result = run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    return result.stdout.strip() if result.returncode == 0 else None


def fetch(spec: dict, corpora_dir: Path) -> bool:
    name, url, sha = spec["name"], spec["url"], spec["sha"]
    target = corpora_dir / name

    if head_sha(target) == sha:
        print(f"{name}: already at {sha[:10]}")
        return True

    target.mkdir(parents=True, exist_ok=True)
    if not (target / ".git").exists():
        if run(["git", "init", "-q", str(target)]).returncode != 0:
            print(f"{name}: git init failed")
            return False
        run(["git", "-C", str(target), "remote", "add", "origin", url])

    print(f"{name}: fetching {sha[:10]} ({spec['ref']}) from {url}")
    fetched = run(["git", "-C", str(target), "fetch", "-q", "--depth", "1", "origin", sha])
    if fetched.returncode != 0:
        print(f"{name}: fetch failed → {fetched.stderr.strip()}")
        return False

    checked_out = run(["git", "-C", str(target), "checkout", "-q", "FETCH_HEAD"])
    if checked_out.returncode != 0:
        print(f"{name}: checkout failed → {checked_out.stderr.strip()}")
        return False

    actual = head_sha(target)
    if actual != sha:
        print(f"{name}: expected {sha}, got {actual}")
        return False

    print(f"{name}: ready at {sha[:10]}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpora-dir", default=str(EVAL_DIR / "corpora"))
    args = parser.parse_args()

    corpora_dir = Path(args.corpora_dir)
    corpora_dir.mkdir(parents=True, exist_ok=True)
    specs = json.loads((EVAL_DIR / "corpora.json").read_text(encoding="utf-8"))["corpora"]

    ok = all(fetch(spec, corpora_dir) for spec in specs)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
