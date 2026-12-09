"""E1Service.shutdown() (plan 12.1's e1.shutdown(), slice C-1b): at the server's stop every supervisor is abandoned and
nothing is written (the job stays running, its attempt open, for the next start's reconciliation, plan 10.7), the
registry empties, dispatch() refuses from then on, and the wait is bounded: a thread worker beside FakeRunner ends only
once its sandbox stops, and the shutdown says so instead of waiting for it. Since E13-CR-6 (the owner's answer of
2026-12-08, which replaces plan 12.1's "containers keep running") every sandbox of this server is killed at once and
removed within the same bound, so the next start's reconciliation finds none to stop."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

import app.e1_execution.service as service_module
from app.common.clock import FakeClock
from app.common.types import Limits
from app.e1_execution.sandbox import SandboxError, SandboxSpec
from app.e1_execution.supervisor import Supervisor
from tests.e1.rig import SETTLE_S, Rig, Scripted, text
from tests.helpers import assert_invariants, logged

LIMITS = Limits(1000, 256, None, 28)


def leftover(rig: Rig, job_id: int) -> str:
    """A sandbox of this server that no supervisor runs, as a recovery that could not finish leaves one."""
    name = f"job-{job_id}-a1"
    folder, out = rig.data / "payloads" / name, rig.data / "runs" / name
    folder.mkdir(parents=True)
    out.mkdir(parents=True)
    rig.runner.start(SandboxSpec(name, LIMITS, folder, out, {"orch.job_id": str(job_id), "orch.attempt_id": "1"}))
    return name


def new_workers(before: set[threading.Thread]) -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("e1-worker-")]


def test_a_running_attempt_is_abandoned_its_sandbox_killed_and_nothing_written(rig: Rig, clock: FakeClock,
                                                                             json_log: Path):
    """E13-CR-6, the owner's answer of 2026-12-08: within its bound the shutdown kills at once (grace 0) and removes
    every sandbox of this server, the supervised ones and the others (here one a recovery left), and writes nothing:
    the job stays running, its attempt open, for the next start's reconciliation. The thread worker ends with its
    sandbox. Catches a shutdown that leaves a sandbox running (a spinning Run kept its CPU until the next start), one
    that gives a grace, one that writes an end (the supervisor saving a verdict, a release, a requeue), and one that
    leaves the registry full."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=3)
    before = set(threading.enumerate())
    rig.start(job)
    clock.wait_for_waiters(3)  # running: the worker sleeps in its sandbox, the supervisor waits for its lines
    assert rig.e1.supervised() == [job.job_id] and rig.attempts(job)[0][2] is True
    names = [f"job-{job.job_id}-a1", leftover(rig, job.job_id + 1)]
    started = time.monotonic()
    assert rig.e1.shutdown(5) is True
    assert time.monotonic() - started < 5
    rig.settle(job)  # the supervisor's thread has ended
    assert rig.e1.supervised() == [] and rig.runner.list_sandboxes() == []
    assert rig.runner.stops == [(name, 0.0) for name in names]
    assert rig.state(job) == "running" and [row[3] for row in rig.attempts(job)] == [None]
    [shut] = logged(json_log, "e1_shutdown")
    assert (shut["abandoned"], shut["removed"]) == ([job.job_id], names)
    assert logged(json_log, "e1_shutdown_timeout") == [] and logged(json_log, "sandboxes_left") == []
    assert new_workers(before) == []  # it ended with its sandbox
    assert_invariants()


def test_a_sandbox_the_runner_cannot_stop_is_named_and_the_shutdown_keeps_its_bound(rig: Rig, clock: FakeClock,
                                                                                   json_log: Path):
    """E13-CR-6: a sandbox whose stop fails is left for the next start and named with the runner's error, and the
    others still go; its thread worker, which ends only with its sandbox, cannot end, and the shutdown says so within
    its bound instead of waiting for it. Catches a kill that ends at the first failure, one that hides a failure, and
    a shutdown that waits without bound for a worker that cannot end yet."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=3)
    before = set(threading.enumerate())
    rig.start(job)
    clock.wait_for_waiters(3)
    stuck = f"job-{job.job_id}-a1"
    other = leftover(rig, job.job_id + 1)
    rig.runner.stop_errors[stuck] = SandboxError(f"{stuck} could not be killed: Cannot kill container")
    started = time.monotonic()
    assert rig.e1.shutdown(0.5) is False
    assert time.monotonic() - started < 5
    rig.settle(job)
    assert rig.runner.list_sandboxes() == [stuck]
    [left] = logged(json_log, "sandboxes_left")
    assert left["level"] == "WARNING" and left["names"] == [stuck]
    assert left["errors"] == [f"{stuck} could not be killed: Cannot kill container"]
    [late] = logged(json_log, "e1_shutdown_timeout")
    assert (late["supervisors"], late["workers"], late["removed"]) == ([], [job.job_id], [other])
    assert rig.state(job) == "running" and [row[3] for row in rig.attempts(job)] == [None]
    assert_invariants()
    [worker] = new_workers(before)
    assert worker.is_alive()
    del rig.runner.stop_errors[stuck]
    rig.runner.stop(stuck, 0)  # as the next start's reconciliation stops it
    worker.join(SETTLE_S)
    assert not worker.is_alive()


def test_a_kill_that_hangs_does_not_stretch_the_shutdown(rig: Rig, json_log: Path, monkeypatch: pytest.MonkeyPatch):
    """E13-CR-6: the kill is done within the shutdown's existing bound (E1_STOP_S at the server's stop). Catches a kill
    made on the shutdown's own thread, where a runner call that hangs (a docker CLI waits until its DOCKER_CALL_S)
    would hold the server's stop as long: the shutdown gives up on it within its bound and names what is left."""
    entered, release = threading.Event(), threading.Event()
    stop = rig.runner.stop

    def hung_stop(name: str, grace_s: float) -> None:
        entered.set()
        release.wait(SETTLE_S)  # real seconds: a bound on a failing test
        stop(name, grace_s)

    monkeypatch.setattr(rig.runner, "stop", hung_stop)
    name = leftover(rig, 7)
    began = time.monotonic()
    assert rig.e1.shutdown(0.2) is False
    took = time.monotonic() - began
    release.set()
    assert entered.is_set() and took < SETTLE_S / 2, took
    [left] = logged(json_log, "sandboxes_left")
    assert (left["names"], left["errors"]) == ([name], [])


def test_a_runner_that_cannot_list_its_sandboxes_is_named(rig: Rig, json_log: Path):
    """E13-CR-6: when the runner cannot list them, which sandboxes are left is unknown (null), and its error is named;
    the next start's sandboxes step lists them again."""
    rig.runner.list_error = SandboxError("docker cannot list the boxes: Cannot connect to the Docker daemon")
    assert rig.e1.shutdown(1) is False
    [left] = logged(json_log, "sandboxes_left")
    assert (left["names"], left["errors"]) == (None, ["docker cannot list the boxes: Cannot connect to the Docker daemon"])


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
