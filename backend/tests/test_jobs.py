"""Tests for the async index job queue: idempotency, persistence, resumability."""

from __future__ import annotations

import asyncio
import json

import pytest

from jobs import (
    COMPLETED,
    FAILED,
    QUEUED,
    RUNNING,
    IndexJob,
    IndexJobQueue,
    JobStore,
    make_job_id,
)


def make_job(repo_path="/tmp/repo", target="bbb", base="aaa", kind="incremental", chunker="ast") -> IndexJob:
    return IndexJob(
        id=make_job_id(repo_path, target, base, chunker),
        repo_path=repo_path,
        kind=kind,
        chunker=chunker,
        target_sha=target,
        base_sha=base,
    )


class TestJobId:
    def test_same_work_gives_the_same_id(self):
        assert make_job_id("/tmp/r", "b", "a", "ast") == make_job_id("/tmp/r", "b", "a", "ast")

    @pytest.mark.parametrize(
        "args",
        [
            ("/tmp/other", "b", "a", "ast"),
            ("/tmp/r", "different", "a", "ast"),
            ("/tmp/r", "b", "different", "ast"),
            ("/tmp/r", "b", "a", "legacy"),
        ],
    )
    def test_different_work_gives_a_different_id(self, args):
        assert make_job_id("/tmp/r", "b", "a", "ast") != make_job_id(*args)


class TestJobStore:
    def test_round_trips_a_job(self, tmp_path):
        store = JobStore(tmp_path)
        job = make_job()
        job.pending_paths = ["a.py", "b.py"]
        store.save(job)

        loaded = store.load(job.id)
        assert loaded is not None
        assert loaded.id == job.id
        assert loaded.pending_paths == ["a.py", "b.py"]

    def test_missing_job_is_none(self, tmp_path):
        assert JobStore(tmp_path).load("nope") is None

    def test_corrupt_record_is_ignored_not_fatal(self, tmp_path):
        store = JobStore(tmp_path)
        store.path_for("broken").write_text("{not json", encoding="utf-8")
        assert store.load("broken") is None
        assert store.load_all() == []

    def test_writes_are_atomic(self, tmp_path):
        """A saved record is always complete JSON, never a truncated file."""
        store = JobStore(tmp_path)
        job = make_job()
        store.save(job)
        assert json.loads(store.path_for(job.id).read_text(encoding="utf-8"))["id"] == job.id
        assert not list(tmp_path.glob("jobs/*.tmp"))


class TestQueueExecution:
    async def test_runs_a_job_to_completion(self, tmp_path):
        calls = []

        def runner(job, report):
            report(["a.py"], [], "working")
            calls.append(job.id)
            return {"chunks_total": 7, "chunks_embedded": 3, "chunks_vector_reused": 4}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()
        job, created = await queue.submit(make_job())
        assert created

        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        finished = queue.get(job.id)
        assert finished.status == COMPLETED
        assert finished.stats["chunks_total"] == 7
        assert "7 chunks" in finished.message
        assert finished.duration_ms is not None
        assert calls == [job.id]

    async def test_failure_is_recorded_not_raised(self, tmp_path):
        def runner(job, report):
            raise RuntimeError("disk on fire")

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()
        job, _ = await queue.submit(make_job())
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        finished = queue.get(job.id)
        assert finished.status == FAILED
        assert "disk on fire" in finished.error
        # And it is on disk, so a restart sees the failure.
        assert JobStore(tmp_path).load(job.id).status == FAILED

    async def test_progress_is_persisted_during_the_run(self, tmp_path):
        seen = {}

        def runner(job, report):
            report(["a.py"], ["b.py", "c.py"], "partway")
            seen["record"] = JobStore(tmp_path).load(job.id)
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()
        await queue.submit(make_job())
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        mid_run = seen["record"]
        assert mid_run.status == RUNNING
        assert mid_run.processed_paths == ["a.py"]
        assert mid_run.pending_paths == ["b.py", "c.py"]


class TestIdempotency:
    async def test_duplicate_submit_does_not_queue_twice(self, tmp_path):
        runs = []

        def runner(job, report):
            runs.append(job.id)
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()

        first, created_first = await queue.submit(make_job())
        await asyncio.wait_for(queue._queue.join(), timeout=10)

        second, created_second = await queue.submit(make_job())
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        assert created_first is True
        assert created_second is False, "re-submitting completed work queued it again"
        assert first.id == second.id
        assert len(runs) == 1, "the same update was applied twice"

    async def test_force_reruns_a_completed_job(self, tmp_path):
        runs = []

        def runner(job, report):
            runs.append(job.id)
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()
        await queue.submit(make_job())
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.submit(make_job(), force=True)
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        assert len(runs) == 2

    async def test_submitting_while_queued_returns_the_same_job(self, tmp_path):
        def runner(job, report):
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        # Deliberately not started: nothing drains the queue, so the job stays queued.
        first, created_first = await queue.submit(make_job())
        second, created_second = await queue.submit(make_job())

        assert created_first is True
        assert created_second is False
        assert first.id == second.id
        assert queue.get(first.id).status == QUEUED


class TestResumability:
    async def test_job_left_running_is_requeued_on_start(self, tmp_path):
        """Simulates a worker that died mid-job."""
        store = JobStore(tmp_path)
        abandoned = make_job()
        abandoned.status = RUNNING
        abandoned.processed_paths = ["done.py"]
        abandoned.pending_paths = ["todo.py"]
        store.save(abandoned)

        resumed_with = {}

        def runner(job, report):
            resumed_with["pending"] = list(job.pending_paths)
            resumed_with["processed"] = list(job.processed_paths)
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        resumed = await queue.start()
        assert abandoned.id in resumed

        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        # It resumes from where it stopped rather than restarting the whole changeset.
        assert resumed_with["pending"] == ["todo.py"]
        assert resumed_with["processed"] == ["done.py"]
        assert queue.get(abandoned.id).status == COMPLETED

    async def test_completed_jobs_are_not_requeued(self, tmp_path):
        store = JobStore(tmp_path)
        done = make_job()
        done.status = COMPLETED
        store.save(done)

        def runner(job, report):
            raise AssertionError("a completed job must not run again")

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        resumed = await queue.start()
        await queue.stop()
        assert resumed == []

    async def test_attempts_are_counted_across_resumes(self, tmp_path):
        store = JobStore(tmp_path)
        job = make_job()
        job.status = RUNNING
        job.attempts = 1
        store.save(job)

        def runner(job, report):
            return {"chunks_total": 1}

        queue = IndexJobQueue(runner, state_dir=tmp_path)
        await queue.start()
        await asyncio.wait_for(queue._queue.join(), timeout=10)
        await queue.stop()

        assert queue.get(job.id).attempts == 2


class TestListing:
    async def test_lists_jobs_newest_first(self, tmp_path):
        store = JobStore(tmp_path)
        older = make_job(target="old")
        older.created_at = "2024-01-01T00:00:00+00:00"
        newer = make_job(target="new")
        newer.created_at = "2025-01-01T00:00:00+00:00"
        store.save(older)
        store.save(newer)

        queue = IndexJobQueue(lambda job, report: {}, state_dir=tmp_path)
        listed = queue.list()
        assert [job.id for job in listed] == [newer.id, older.id]

    def test_progress_and_serialisation(self, tmp_path):
        job = make_job()
        job.processed_paths = ["a.py", "b.py"]
        job.pending_paths = ["c.py"]
        payload = job.as_dict()
        assert payload["progress"] == {"done": 2, "pending": 1, "total": 3}
