"""Memory figures reported on /api/health.

Render's free plan shows no memory graph, so the only view of the live instance's
memory is what the app reports about itself. The cgroup figures match what the
512 MB Docker tests measured (memory.peak), so the two are directly comparable.
"""

from __future__ import annotations

from runtime_stats import memory_snapshot

MIB = 1024 * 1024


def _proc_status(tmp_path, rss_kb: int, hwm_kb: int):
    status = tmp_path / "status"
    status.write_text(f"Name:\tpython3\nVmHWM:\t{hwm_kb} kB\nVmRSS:\t{rss_kb} kB\nThreads:\t4\n")
    return status


def _cgroup(tmp_path, current: int, peak: int, limit: str):
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.current").write_text(f"{current}\n")
    (cgroup / "memory.peak").write_text(f"{peak}\n")
    (cgroup / "memory.max").write_text(f"{limit}\n")
    return cgroup


def test_reads_process_and_cgroup_figures_in_mib(tmp_path):
    snapshot = memory_snapshot(
        proc_status=_proc_status(tmp_path, rss_kb=45 * 1024, hwm_kb=60 * 1024),
        cgroup_dir=_cgroup(tmp_path, current=50 * MIB, peak=370 * MIB, limit=str(512 * MIB)),
    )
    assert snapshot == {
        "rss_mib": 45.0,
        "peak_rss_mib": 60.0,
        "cgroup_current_mib": 50.0,
        "cgroup_peak_mib": 370.0,
        "cgroup_limit_mib": 512.0,
    }


def test_unlimited_cgroup_reports_no_limit(tmp_path):
    snapshot = memory_snapshot(
        proc_status=_proc_status(tmp_path, rss_kb=1024, hwm_kb=1024),
        cgroup_dir=_cgroup(tmp_path, current=MIB, peak=MIB, limit="max"),
    )
    assert snapshot["cgroup_limit_mib"] is None


def test_missing_files_give_none_not_an_error(tmp_path):
    """macOS has no /proc, and a host may hide its cgroup files."""
    snapshot = memory_snapshot(proc_status=tmp_path / "absent", cgroup_dir=tmp_path / "absent-dir")
    assert snapshot == {
        "rss_mib": None,
        "peak_rss_mib": None,
        "cgroup_current_mib": None,
        "cgroup_peak_mib": None,
        "cgroup_limit_mib": None,
    }


def test_garbage_values_give_none(tmp_path):
    status = tmp_path / "status"
    status.write_text("VmRSS:\tlots kB\n")
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.current").write_text("unknown\n")
    snapshot = memory_snapshot(proc_status=status, cgroup_dir=cgroup)
    assert snapshot["rss_mib"] is None
    assert snapshot["cgroup_current_mib"] is None


def test_health_reports_memory():
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as client:
        memory = client.get("/api/health").json()["memory"]
    assert set(memory) == {"rss_mib", "peak_rss_mib", "cgroup_current_mib", "cgroup_peak_mib", "cgroup_limit_mib"}
