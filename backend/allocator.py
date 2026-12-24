"""Keep freed memory returnable to the system, on hosts that use glibc.

Uploads are indexed in worker threads. By default glibc gives each thread its own heap,
and after the first large block is freed it stops handing large blocks back directly.
Freed multi-megabyte strings then leave holes in several heaps: one repository uploaded
four times in a row grew the process from 278 to 375 MiB while the store held a constant
amount (docs/adr/0008-per-visitor-repositories.md). One heap and fixed thresholds keep
it flat. Set in code, not in the hosting dashboard, so every deployment gets it.
"""

from __future__ import annotations

import ctypes

# Parameter numbers from glibc's malloc.h.
_M_TRIM_THRESHOLD = -1
_M_MMAP_THRESHOLD = -3
_M_ARENA_MAX = -8

_LARGE_BLOCK_BYTES = 128 * 1024  # glibc's own default, before it starts adapting


def keep_heap_compact() -> bool:
    """Apply the settings. False where there is no ``mallopt`` (macOS, musl)."""
    try:
        mallopt = ctypes.CDLL(None).mallopt
    except (AttributeError, OSError, TypeError):
        return False
    settings = (
        (_M_ARENA_MAX, 1),
        (_M_MMAP_THRESHOLD, _LARGE_BLOCK_BYTES),
        (_M_TRIM_THRESHOLD, _LARGE_BLOCK_BYTES),
    )
    return all(mallopt(parameter, value) == 1 for parameter, value in settings)


def return_free_memory() -> None:
    """Hand freed heap pages back to the system. Takes a few milliseconds.

    Freeing alone does not: one live block near the top of the heap keeps everything
    below it resident. Called when a whole repository has just been dropped.
    """
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, TypeError):
        pass
