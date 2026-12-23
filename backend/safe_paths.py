"""Resolve user-supplied relative paths against a root without letting them escape it.

Both /api/file-content (root = the indexed repo) and the SPA fallback route
(root = dist/) take a path straight from the URL, so both go through here.
"""

from __future__ import annotations

from pathlib import Path


class PathEscapesRoot(ValueError):
    """The requested path is absolute, malformed, or resolves outside the root."""


def resolve_inside(root: Path, relative: str) -> Path:
    """Return ``root / relative`` fully resolved, or raise :class:`PathEscapesRoot`.

    Resolving before the containment check is what makes it hold: ``..`` segments,
    absolute paths (``root / "/etc/passwd"`` is ``/etc/passwd``) and symlinks that
    point outside the root all resolve to somewhere that is not under it.
    """
    resolved_root = root.resolve()
    try:
        candidate = (resolved_root / relative).resolve()
    except (OSError, ValueError) as exc:  # e.g. an embedded NUL byte
        raise PathEscapesRoot(f"Invalid path: {exc}") from exc
    if not candidate.is_relative_to(resolved_root):
        raise PathEscapesRoot("Path escapes the root")
    return candidate


def is_regular_file(path: Path) -> bool:
    """True only for regular files.

    Directories, FIFOs, sockets and device nodes are refused: ``read_text`` on a FIFO
    blocks forever, and on a character device such as ``/dev/zero`` it reads forever.
    """
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False
