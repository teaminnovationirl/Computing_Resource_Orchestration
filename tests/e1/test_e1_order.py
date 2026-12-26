"""Slice E1-2, the reviewer's focus 1: dispatch, pushes and E1's notices happen only after COMMIT, never while a lock
is held (invariant 3).

Every engine port is wrapped by a probe that, at each call, checks from another connection that the job's row, its
attempts and the CPU row can be locked at once (NOWAIT), that the calling thread is in no transaction, and that E1's
registry lock is free. Calls come from supervisor threads, where an assertion would only be logged, so the probe keeps
what it found and each test asserts it found nothing, over every ending of plan 9.5's table.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any, LiteralString, cast

import psycopg
import pytest

import app.e3_allocation as e3
from app.common.clock import FakeClock
from app.common.db import in_transaction
from app.common.ports import Engines, install
from app.e1_execution.sandbox import SandboxError
from tests.e1.rig import Job, Rig, text
from tests.helpers import TempDb, lockable

ROWS: tuple[tuple[LiteralString, str], ...] = (
    ("SELECT 1 FROM jobs WHERE job_id = %s FOR UPDATE NOWAIT", "the job's row"),
    ("SELECT 1 FROM attempts WHERE job_id = %s FOR UPDATE NOWAIT", "its attempts"),
)
CPU_ROW: LiteralString = "SELECT 1 FROM resources WHERE resource_id = %s FOR UPDATE NOWAIT"


class Probe:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.conn = psycopg.connect(rig.db.owner_url, autocommit=True)
        self.lock = threading.Lock()
        self.job_id = 0
        self.seen: list[str] = []
        self.found: list[str] = []

    def check(self, what: str) -> None:
        problems = []
        if in_transaction():
            problems.append("inside a transaction")
        with self.lock:
            for query, name in ROWS:
                if not lockable(self.conn, query, self.job_id):
                    problems.append(f"{name} is locked")
            if self.rig.one("SELECT count(*) FROM resources")[0] and not lockable(self.conn, CPU_ROW, 1):
                problems.append("the CPU row is locked")
            if self.rig.e1._lock.locked():  # pyright: ignore[reportPrivateUsage]
                problems.append("E1's registry lock is held")
            self.seen.append(what)
            if problems:
                self.found.append(f"{what}: {', '.join(problems)}")


class Probed:
    """An engine whose every method is checked by the probe before it runs."""

    def __init__(self, target: object, name: str, probe: Probe) -> None:
        self._target = target
        self._name = name
        self._probe = probe

    def __getattr__(self, method: str) -> Any:
        real = getattr(self._target, method)
        if not callable(real):
            return real

        def call(*args: Any, **rest: Any) -> Any:
            self._probe.check(f"{self._name}.{method}")
            return real(*args, **rest)

        return call


@pytest.fixture
def probe(rig: Rig) -> Iterator[Probe]:
    probe = Probe(rig)
    stubs = rig.db.stubs
    install(Engines(e1=cast(Any, Probed(rig.e1, "e1", probe)), e2=cast(Any, Probed(stubs.e2, "e2", probe)),
                    e3=cast(Any, Probed(e3, "e3", probe)), e4=cast(Any, Probed(stubs.e4, "e4", probe))))
    yield probe
    probe.conn.close()


def run_under(probe: Probe, job: Job, go: Callable[[], None]) -> None:
    probe.job_id = job.job_id
    go()
    probe.rig.settle(job)


def test_a_completed_submit(rig: Rig, probe: Probe):
    problem = rig.problem([b"1\n", b"2\n"])
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem)
    run_under(probe, job, lambda: rig.start(job))
    assert probe.found == []
    assert {"e1.dispatch", "e4.register_worker", "e4.close_worker", "e3.release", "e4.publish"} <= set(probe.seen)


@pytest.mark.parametrize("markers", [("oom",), ("no-such-marker",), ("exit 2",)])
def test_a_memory_kill_a_sandbox_error_and_a_run_that_ends(rig: Rig, probe: Probe, markers: tuple[str, ...]):
    job = rig.job("cpu_bound", "prog.c", text("prog.c", *markers))
    run_under(probe, job, lambda: rig.start(job))
    assert probe.found == [] and "e3.release" in probe.seen


def test_the_deadline_with_beats(rig: Rig, probe: Probe, clock: FakeClock):
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=4)

    def go() -> None:
        rig.start(job)
        for _ in range(2):
            clock.wait_for_waiters(3)
            clock.advance(2.0)

    run_under(probe, job, go)
    assert probe.found == [] and "e4.heartbeat" in probe.seen and "e3.release" in probe.seen


def test_three_failed_starts_and_the_pause(rig: Rig, probe: Probe):
    rig.runner.start_error = SandboxError("Docker does not answer")
    for _ in range(3):
        job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
        run_under(probe, job, lambda job=job: rig.start(job))
    assert probe.found == [] and {"e2.admission_state", "e2.pause_admission", "e3.release"} <= set(probe.seen)


def test_a_stop_that_cannot_be_confirmed_alerts_outside_any_lock(rig: Rig, probe: Probe, clock: FakeClock):
    rig.runner.stuck = True
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))

    def go() -> None:
        rig.start(job)
        assert rig.runner.removed.wait(10)
        clock.wait_for_waiters(1)
        clock.advance(rig.config.stop_confirm_timeout_s)

    run_under(probe, job, go)
    assert probe.found == [] and "e3.release" not in probe.seen
    assert [event["detail"].split(":")[0] for event in rig.db.stubs.hub.events
            if (event.get("type"), event.get("kind"), event.get("job_id")) == ("alert", "stop_not_confirmed", job.job_id)] == [
                "StopNotConfirmed"]


def test_a_probe_finds_a_call_made_under_a_lock(rig: Rig, probe: Probe, db: TempDb):
    """The probe itself: a call made while the job's row is locked is found."""
    job = rig.job("cpu_bound", "prog.c")
    probe.job_id = job.job_id
    with psycopg.connect(db.owner_url) as holder:
        holder.execute("SELECT 1 FROM jobs WHERE job_id = %s FOR UPDATE", (job.job_id,))
        Probed(rig.db.stubs.e4, "e4", probe).heartbeat(1)
        holder.rollback()
    assert probe.found == ["e4.heartbeat: the job's row is locked"]
