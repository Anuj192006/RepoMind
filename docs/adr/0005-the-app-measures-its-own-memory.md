# ADR 0005: The app reports its own memory on /api/health

- Status: accepted
- Date: 2026-12-24

## Context

The shipped defaults (ADRs 0001 and 0003) are justified by memory measured in arm64
Docker. The deployment target is Render's free plan on amd64. That plan records no
memory or CPU metrics: the dashboard panels are placeholders behind an upgrade
prompt. Without another source, the target's memory could not be measured at all, and
every memory claim would rest on a different architecture.

## Decision

`/api/health` includes a `memory` object, produced by `backend/runtime_stats.py`:

- `rss_mib` and `peak_rss_mib`, from `/proc/self/status` (`VmRSS`, `VmHWM`);
- `cgroup_current_mib`, `cgroup_peak_mib` and `cgroup_limit_mib`, from cgroup v2
  `memory.current`, `memory.peak` and `memory.max`.

Values a host does not expose are `null`, and macOS reports all of them as `null`.
Nothing fails.

The cgroup figures are the measure the 512 MB Docker tests used, so live and local
readings are directly comparable. A cgroup peak cannot miss a short spike the way a
sampled platform graph can.

## Consequences

- The amd64 worst case could be projected from real live figures (DESIGN.md, "Live
  amd64 memory, measured"). Before this, it was an assumption.
- Anyone can read the instance's memory from outside, including a reviewer. That is
  low-sensitivity for a public demo. On a deployment where it mattered, this would move
  behind an operator-only endpoint.
- `memory.peak` covers the container's lifetime. A per-upload peak needs a reading just
  before and just after, with no other traffic, which is how the reference upload was
  measured.
