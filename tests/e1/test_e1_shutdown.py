"""E1Service.shutdown() (plan 12.1's e1.shutdown(), slice C-1b): at the server's stop every supervisor is abandoned and
nothing is written (the job stays running, its attempt open, for the next start's reconciliation, plan 10.7), the
registry empties, dispatch() refuses from then on, and the wait is bounded: a thread worker beside FakeRunner ends only
once its sandbox stops, and the shutdown says so instead of waiting for it."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

import app.e1_execution.service as service_module
from app.common.clock import FakeClock
from app.common.types import Limits
from app.e1_execution.sandbox import SandboxSpec
from app.e1_execution.supervisor import Supervisor
from tests.e1.rig import SETTLE_S, Rig, Scripted, text
from tests.helpers import assert_invariants, logged

LIMITS = Limits(1000, 256, None, 28)


def test_a_running_attempt_is_abandoned_and_left_for_the_reconciliation(rig: Rig, clock: FakeClock,
                                                                       json_log: Path):
    """Catches a shutdown that writes an end (the supervisor saving a verdict, a release, a requeue), one that leaves
    the registry full, and one that waits without bound for a worker that cannot end yet."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=3)
    before = set(threading.enumerate())
    rig.start(job)
    clock.wait_for_waiters(3)  # running: the worker sleeps in its sandbox, the supervisor waits for its lines
    assert rig.e1.supervised() == [job.job_id] and rig.attempts(job)[0][2] is True
    started = time.monotonic()
    assert rig.e1.shutdown(0.5) is False  # the worker sleeps in its sandbox until the sandbox stops
    assert time.monotonic() - started < 5
    rig.settle(job)  # the supervisor's thread has ended
    assert rig.e1.supervised() == []
    assert rig.state(job) == "running" and [row[3] for row in rig.attempts(job)] == [None]
    [late] = logged(json_log, "e1_shutdown_timeout")
    assert (late["supervisors"], late["workers"]) == ([], [job.job_id])
    assert_invariants()
    workers = [thread for thread in threading.enumerate()
               if thread not in before and thread.name.startswith("e1-worker-")]
    assert len(workers) == 1 and workers[0].is_alive()
    rig.runner.stop(f"job-{job.job_id}-a1", 0)  # as the next start's reconciliation stops it
    workers[0].join(10)
    assert not workers[0].is_alive()


def test_a_shutdown_whose_workers_end_says_so(db, tmp_path: Path, clock, json_log: Path):
    rig = Rig(db, tmp_path / "data", clock, launcher=lambda runner: Scripted())
    job = rig.job("code_run", "prog.c", text("prog.c", "print 1"))
    rig.start(job)
    assert rig.e1.shutdown(5) is True
    rig.settle(job)
    assert [line["abandoned"] for line in logged(json_log, "e1_shutdown")] == [[job.job_id]]
    assert logged(json_log, "e1_shutdown_timeout") == []


def test_dispatch_refuses_after_the_shutdown_with_nothing_written(rig: Rig):
    """Catches an admission cycle that outlived its stop dispatching onto a stopped E1: the job stays allocated, for
    the next start's reconciliation, and no attempt is inserted."""
    job = rig.job("code_run", "prog.c", text("prog.c", "print 1"))
    assert rig.e1.shutdown(1) is True
    with pytest.raises(RuntimeError, match="E1 is shut down"):
        rig.dispatch(job, LIMITS)
    assert rig.attempts(job) == [] and rig.e1.supervised() == []


def test_a_shutdown_during_a_dispatch_starts_no_supervisor(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """Catches a supervisor started after the shutdown emptied the registry: it would run on with nobody to stop it,
    into closed pools. Its attempt stays open and not started, for the reconciliation."""
    job = rig.job("code_run", "prog.c", text("prog.c", "print 1"))
    insert = service_module._insert_attempt

    def insert_then_shut_down(job_id: int) -> tuple[int, int]:
        inserted = insert(job_id)
        rig.e1.shutdown(1)
        return inserted

    monkeypatch.setattr(service_module, "_insert_attempt", insert_then_shut_down)
    with pytest.raises(RuntimeError, match="E1 is shut down"):
        rig.dispatch(job, LIMITS)
    assert rig.e1.supervised() == []
    assert rig.attempts(job) == [(1, None, False, None, None)]


def test_a_shutdown_between_the_registry_and_the_start_begins_nothing(rig: Rig, json_log: Path,
                                                                      monkeypatch: pytest.MonkeyPatch):
    """Catches a supervisor that shutdown() abandoned before dispatch() started its thread and that runs anyway: with
    nothing left to wait for it, it would make the attempt's folder and lock the job row on pools being closed. It
    ends at once, its attempt open and not started, for the reconciliation."""
    job = rig.job("code_run", "prog.c", text("prog.c", "print 1"))
    start = Supervisor.start
    shut: list[bool] = []

    def shut_down_then_start(self: Supervisor) -> None:
        shut.append(rig.e1.shutdown(1))  # the supervisor is in the registry; its thread has not started
        start(self)

    monkeypatch.setattr(Supervisor, "start", shut_down_then_start)
    rig.start(job)  # E3's COMMIT dispatches it
    rig.settle(job)
    assert shut == [True] and rig.e1.supervised() == []
    assert [line["abandoned"] for line in logged(json_log, "e1_shutdown")] == [[job.job_id]]
    assert rig.state(job) == "allocated" and rig.attempts(job) == [(1, None, False, None, None)]
    assert not rig.folder(job).exists()


def test_a_sandbox_start_in_progress_does_not_stretch_the_shutdown(rig: Rig, json_log: Path,
                                                                   monkeypatch: pytest.MonkeyPatch):
    """Catches a shutdown whose bound starts only once every supervisor is abandoned: abandon() waits for the
    supervisor's phase lock, which a sandbox start holds for as long as the runner takes (E1-3's docker run, until its
    CLI's timeout). The shutdown gives up on it within its bound, and once the start returns the supervisor launches
    no worker; the job is left running, as a crash leaves it, for the reconciliation."""
    entered, release = threading.Event(), threading.Event()
    start = rig.runner.start

    def slow_start(spec: SandboxSpec) -> None:
        entered.set()
        release.wait(SETTLE_S)  # real seconds: a bound on a failing test
        start(spec)

    monkeypatch.setattr(rig.runner, "start", slow_start)
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"))
    before = set(threading.enumerate())
    rig.start(job)
    assert entered.wait(SETTLE_S)
    began = time.monotonic()
    assert rig.e1.shutdown(0.2) is False
    took = time.monotonic() - began
    release.set()
    rig.settle(job)
    assert took < SETTLE_S / 2, took  # waiting for the start would take SETTLE_S
    [late] = logged(json_log, "e1_shutdown_timeout")
    assert (late["starting"], late["supervisors"], late["workers"]) == ([job.job_id], [job.job_id], [])
    assert not [thread for thread in threading.enumerate()
                if thread not in before and thread.name.startswith("e1-worker-")]
    assert rig.state(job) == "running" and rig.e1.supervised() == []
