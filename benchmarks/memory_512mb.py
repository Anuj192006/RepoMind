#!/usr/bin/env python3
"""Peak memory of the server in a 512 MB container, as Render's free tier runs it.

    python benchmarks/memory_512mb.py                 # every scenario
    python benchmarks/memory_512mb.py --only full     # one of them
    python benchmarks/memory_512mb.py --image x       # an image built earlier

Builds the image from the working tree, starts a fresh container per scenario, uploads
real repositories through the API, and reads the container's own peak (cgroup v2
``memory.peak``) from /api/health. Swap is off, so going over the limit kills the
container and the scenario fails. Needs Docker; downloads about 40 MB of zips once.

A container's peak includes page cache, which the kernel can reclaim. RSS does not.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPORA = Path(__file__).resolve().parent / "corpora"
ZIPS = {
    "flask": "https://github.com/pallets/flask/archive/refs/tags/3.0.3.zip",
    "fastapi": "https://github.com/fastapi/fastapi/archive/refs/tags/0.115.0.zip",
    "react": "https://github.com/facebook/react/archive/refs/tags/v19.0.0.zip",
    "django": "https://github.com/django/django/archive/refs/tags/5.1.zip",
}
# Archives built to cost more memory than their chunk count suggests. Python stores text
# containing an emoji at four bytes per character, so a 32 KB JSON file, which is one
# chunk, holds 125 KiB.
HOSTILE = {
    "wide-text": 200,  # fits the budget
    "wide-text-over": 413,
    "unique-words": 413,  # millions of distinct terms
}
# Each upload is a different visitor.
SCENARIOS = {
    "idle": [],
    "django": ["django"],
    "full": ["fastapi", "react", "flask", "django", "flask", "fastapi", "react", "fastapi", "flask", "react", "django"],
    "hostile": [
        "wide-text", "django", "react", "wide-text", "fastapi", "flask", "wide-text", "django",
        "unique-words", "wide-text-over",
    ],
    "refused": [
        "unique-words", "unique-words", "wide-text-over", "wide-text-over", "wide-text", "unique-words",
        "react", "wide-text",
    ],
}


def write_hostile(name: str, path: Path) -> None:
    rng = random.Random(1)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        if name == "unique-words":
            for i in range(50):
                source = ""
                for j in range(150):
                    words = ",".join("".join(rng.choices("bcdfghjklm", k=7)) for _ in range(390))
                    source += f"def f{i}_{j}():\n    x = [{words}]\n\n"
                archive.writestr(f"r/f{i}.py", source)
        else:
            for i in range(1_300 if name == "wide-text" else 4_000):
                archive.writestr(f"r/d{i}.json", '{"k": "\U0001f600' + "word " * 6_400 + '"}')


def fetch(name: str) -> Path:
    path = CORPORA / f"{name}.zip"
    if not path.exists():
        CORPORA.mkdir(exist_ok=True)
        partial = path.with_suffix(".part")
        if name in HOSTILE:
            write_hostile(name, partial)
        else:
            print(f"downloading {ZIPS[name]}", file=sys.stderr)
            urllib.request.urlretrieve(ZIPS[name], partial)
        partial.rename(path)
    return path


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


def health(base: str) -> dict:
    with urllib.request.urlopen(f"{base}/api/health", timeout=30) as response:
        return json.load(response)


def upload(base: str, path: Path) -> tuple[int, dict, float]:
    boundary = uuid.uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    )
    request = urllib.request.Request(
        f"{base}/api/upload-repo",
        data=head.encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return response.status, json.load(response), time.perf_counter() - started
    except urllib.error.HTTPError as error:
        return error.code, json.load(error), time.perf_counter() - started


def run(image: str, scenario: str) -> dict:
    container = docker("run", "-d", "--memory=512m", "--memory-swap=512m", "-p", "127.0.0.1::8000", image)
    try:
        base = "http://" + docker("port", container, "8000").splitlines()[0]
        for _ in range(120):
            try:
                health(base)
                break
            except (OSError, urllib.error.URLError):
                time.sleep(0.25)
        for name in SCENARIOS[scenario]:
            status, result, seconds = upload(base, fetch(name))
            assert status == HOSTILE.get(name, 200), (name, status, result)
            report = health(base)
            state = report["visitor_repos"]
            assert state["budget_used"] <= state["budget"], state
            print(
                f"  {scenario}: {name:14} {status} {result.get('chunk_count', 0):6} chunks in {seconds:4.1f} s, "
                f"{state['loaded']} loaded, budget {state['budget_used']:6}, RSS {report['memory']['rss_mib']} MiB",
                file=sys.stderr,
                flush=True,
            )
        report = health(base)
        return {**report["memory"], **report["visitor_repos"]}
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", container], capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", help="use this image instead of building one")
    parser.add_argument("--only", choices=SCENARIOS, help="run one scenario")
    args = parser.parse_args()

    image = args.image
    if image is None:
        image = "repomind-bench"
        docker("build", "-t", image, str(ROOT))

    print("| Scenario | Repositories loaded | Budget used | Peak (cgroup) | Peak RSS |")
    print("| --- | --- | --- | --- | --- |")
    for scenario in [args.only] if args.only else SCENARIOS:
        row = run(image, scenario)
        print(
            f"| {scenario} | {row['loaded']} | {row['budget_used']:,} / {row['budget']:,} "
            f"| {row['cgroup_peak_mib']} MiB | {row['peak_rss_mib']} MiB |",
            flush=True,
        )


if __name__ == "__main__":
    main()
