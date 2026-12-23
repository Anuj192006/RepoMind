"""Memory figures the server reports about itself on /api/health.

Render's free plan has no memory graph, so this is the only view of the live
instance's memory. Two sources, both Linux-only (missing values are None):

- ``/proc/self/status``: the server process's resident set (VmRSS) and its peak since
  start (VmHWM).
- cgroup v2 ``memory.current`` / ``memory.peak`` / ``memory.max``: what the container
  limit is enforced against, page cache included. ``memory.peak`` is the figure the
  512 MB Docker tests in docs/DESIGN.md measured, so live and local are comparable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

PROC_STATUS = Path("/proc/self/status")
CGROUP_DIR = Path("/sys/fs/cgroup")
_MIB = 1024 * 1024


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _bytes_to_mib(raw: Optional[str]) -> Optional[float]:
    if raw is None or not raw.isdigit():
        return None  # absent, or "max" for an unlimited cgroup
    return round(int(raw) / _MIB, 1)


def _proc_kib_to_mib(status: Optional[str], field: str) -> Optional[float]:
    for line in (status or "").splitlines():
        if line.startswith(f"{field}:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024, 1)
            return None
    return None


def memory_snapshot(
    *, proc_status: Path = PROC_STATUS, cgroup_dir: Path = CGROUP_DIR
) -> Dict[str, Optional[float]]:
    status = _read(proc_status)
    return {
        "rss_mib": _proc_kib_to_mib(status, "VmRSS"),
        "peak_rss_mib": _proc_kib_to_mib(status, "VmHWM"),
        "cgroup_current_mib": _bytes_to_mib(_read(cgroup_dir / "memory.current")),
        "cgroup_peak_mib": _bytes_to_mib(_read(cgroup_dir / "memory.peak")),
        "cgroup_limit_mib": _bytes_to_mib(_read(cgroup_dir / "memory.max")),
    }
