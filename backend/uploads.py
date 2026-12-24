"""Receiving and unpacking an uploaded repository zip within fixed limits.

The live instance has 512 MB of memory, 0.15 CPU and an ephemeral disk. Before these
limits a 497 KB zip that expands to 500 MB could take it down with one request. The
checks here run on the zip's central directory before anything is extracted, so a
zip bomb is refused without being inflated. Python's zipfile also stops each member
at its declared size, so the declared sizes checked here are upper bounds on what
gets written.

The defaults admit every corpus measured so far (django 5.1: 15 MB zip, 10,049
entries, 57 MB extracted) with room to spare.
"""

from __future__ import annotations

import json
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException

from indexer import MAX_FILE_SIZE_BYTES, is_indexable_name
from safe_paths import PathEscapesRoot, resolve_inside

_COPY_CHUNK = 1024 * 1024


def format_size(size: int) -> str:
    """Bytes as text in binary units, matching how the limits are defined."""
    for unit, scale in (("MiB", 1024 * 1024), ("KiB", 1024)):
        if size >= scale:
            return f"{round(size / scale, 1):g} {unit}"
    return f"{size} B"


def upload_too_large_message(max_bytes: int) -> str:
    return f"Upload is over the {format_size(max_bytes)} limit"


@dataclass(frozen=True)
class UploadLimits:
    max_zip_bytes: int = 30 * 1024 * 1024
    max_entries: int = 20_000
    max_total_bytes: int = 150 * 1024 * 1024
    # Larger files are never indexed or previewed (indexer.MAX_FILE_SIZE_BYTES), so
    # they are not worth writing to disk.
    max_entry_bytes: int = MAX_FILE_SIZE_BYTES


class UploadTooLarge(ValueError):
    """The upload itself is over the byte cap."""


class ArchiveRejected(ValueError):
    """The zip is unreadable or its contents are over a limit."""


def save_upload(source: BinaryIO, target: Path, *, max_bytes: int) -> int:
    """Stream ``source`` to ``target``; stop and delete the partial file past ``max_bytes``."""
    written = 0
    try:
        with target.open("wb") as out:
            while True:
                block = source.read(_COPY_CHUNK)
                if not block:
                    break
                written += len(block)
                if written > max_bytes:
                    raise UploadTooLarge(upload_too_large_message(max_bytes))
                out.write(block)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return written


def extract_zip(zip_path: Path, dest: Path, limits: UploadLimits) -> None:
    """Validate the whole archive first, then extract the files worth indexing."""
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveRejected("File is not a readable zip archive") from exc

    with archive:
        members = [info for info in archive.infolist() if not info.is_dir()]
        if len(members) > limits.max_entries:
            raise ArchiveTooLarge(f"Archive has {len(members)} entries; the limit is {limits.max_entries}")
        wanted = [
            info
            for info in members
            if info.file_size <= limits.max_entry_bytes and is_indexable_name(Path(info.filename).name)
        ]
        total = sum(info.file_size for info in wanted)
        if total > limits.max_total_bytes:
            raise ArchiveTooLarge(
                f"Archive is {format_size(total)} uncompressed; "
                f"the limit is {format_size(limits.max_total_bytes)}"
            )

        dest.mkdir(parents=True, exist_ok=True)
        for info in wanted:
            try:
                target = resolve_inside(dest, info.filename.lstrip("/"))
            except PathEscapesRoot:
                continue  # "../x" and friends: never written anywhere
            if target == dest.resolve():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info) as source, target.open("wb") as out:
                    shutil.copyfileobj(source, out, _COPY_CHUNK)
            except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
                raise ArchiveRejected("Archive is corrupt") from exc


class ArchiveTooLarge(ArchiveRejected):
    """The zip is readable but its contents are over a limit."""


class UploadBodyLimit:
    """ASGI middleware: cap the request body on upload routes.

    FastAPI reads the whole multipart body before the endpoint runs, so a cap inside
    the endpoint comes too late. A declared Content-Length over the cap is refused
    before any of the body is read. Without one (chunked transfer), the bytes are
    counted as they arrive and the request is cut off at the cap. That case raises
    FastAPI's HTTPException from inside body parsing, because FastAPI turns any other
    exception there into a 400.
    """

    MULTIPART_OVERHEAD = 64 * 1024

    def __init__(self, app, *, paths, max_bytes):
        self.app = app
        self.paths = frozenset(paths)
        self.max_bytes = max_bytes  # callable, read per request so the limit can change

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return

        max_bytes = self.max_bytes()
        limit = max_bytes + self.MULTIPART_OVERHEAD
        too_large = upload_too_large_message(max_bytes)
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(send, too_large)
            return

        received = 0

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail=too_large)
            return message

        await self.app(scope, counting_receive, send)

    async def _reject(self, send, message):
        body = json.dumps({"detail": message}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body})
