"""Slice E1-2: the supervisor (plan 9.5 and 9.9), every row of its table but cancel (X-1), on the real database and E3,
FakeRunner, the thread launcher and a FakeClock.

The oracle is plan 9.5's table and order (stop and confirm before the terminal state, release after it, the timeout
flag before any kill, D-08's close_worker rule), context section 9's states, D-06 for a sandbox that cannot start,
PRODUCT_SPEC sections 2 and 12 (a Submit at its problem's memory) and 3 (python_ml's command).
"""
from __future__ import annotations

import errno
import io
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import PoolTimeout

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.types import Limits, Vector
from app.config import Config
from app.e1_execution import supervisor
from app.e1_execution.files import Files, RunFolder
from app.e1_execution.launcher import Eof, SubprocessLauncher, ThreadLauncher
from app.e1_execution.sandbox import SandboxError
from app.e1_execution.supervisor import Supervisor
from app.e1_execution.worker import Line
from app.e2_scheduling import E2Service
from app.e4_monitoring.state import transition
from tests.e1.rig import BACKOFF, DropTheDatabase, Job, OomOnKill, Rig, Scripted, fail_saves, text
from tests.helpers import TempDb, assert_invariants, logged

ACCEPTED = [b"%d\n" % n for n in range(1, 11)]  # problem cases: the input of case n is n


def sandboxes(rig: Rig, job: Job) -> list[str]:
    return rig.runner.list_sandboxes(job.job_id)


def e1_threads() -> list[str]:
    return sorted(thread.name for thread in threading.enumerate() if thread.name.startswith("e1-"))


def attempt_id(rig: Rig, job: Job) -> int:
    return rig.one("SELECT attempt_id FROM attempts WHERE job_id = %s ORDER BY attempt_no DESC LIMIT 1",
                   (job.job_id,))[0]


def watch(rig: Rig, job: Job) -> list[tuple[str, bool, bool]]:
    """Each job_state event of the job as it leaves, with whether its sandbox still exists and its allocation is
    still held at that moment: plan 9.5's order, seen from outside."""
    seen: list[tuple[str, bool, bool]] = []
    stub = rig.db.stubs.e4
    real = stub.publish

    def publish(event: dict[str, Any]) -> None:
        if event.get("type") == "job_state" and event.get("job_id") == job.job_id:
            seen.append((event["state"], bool(sandboxes(rig, job)), rig.holds(job)))
        real(event)

    stub.publish = publish  # type: ignore[method-assign]
    return seen


# ---- the happy path -------------------------------------------------------------------------------------

def test_a_submit_runs_every_case_and_completes_with_its_verdict(rig: Rig):
    problem = rig.problem(ACCEPTED)
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem)
    seen = watch(rig, job)
    rig.run(job)
    assert rig.state(job) == "released"
    assert rig.reasons(job)[-3:] == [("running", "E1", "sandbox started"), ("completed", "E1", "Accepted 10/10"),
                                     ("released", "E3", "release committed")]
    assert rig.attempts(job) == [(1, f"job-{job.job_id}-a1", True, "completed", "Accepted 10/10")]
    assert rig.results(job) == [(n, "AC", 0) for n in range(1, 11)]
    # Plan 9.5's order: running with its sandbox up; completed once the sandbox is gone, still holding its
    # allocation; released only after that.
    assert seen[-3:] == [("running", True, True), ("completed", False, True), ("released", False, False)]
    attempt = attempt_id(rig, job)
    assert rig.calls("e4.register_worker") == [(attempt,)] and rig.calls("e4.close_worker") == [(attempt,)]
    assert rig.e1.supervised() == [] and e1_threads() == []
    assert_invariants(settled=True)


def test_the_end_event_carries_the_verdict(rig: Rig):
    """Owner decision h of D-237. Catches a verdict that never reaches the page: E1's end move passes it to the
    job_state event, whose allow-list (section 19) the hub sends on."""
    problem = rig.problem(ACCEPTED)
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem)
    rig.run(job)
    ends = [event for event in rig.db.stubs.hub.events if event.get("type") == "job_state"
            and event.get("job_id") == job.job_id and event.get("state") == "completed"]
    assert [event.get("verdict") for event in ends] == ["Accepted 10/10"]


def test_beats_every_2_s_reach_e4(rig: Rig, clock: FakeClock):
    """Plan 9.4: a beat every 2 s from the worker's own thread, each relayed to e4.heartbeat()."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 7"))
    rig.start(job)
    for step in (2.0, 2.0, 2.0, 1.0):
        clock.wait_for_waiters(3)  # the supervisor, the beat thread and the command's sleep
        clock.advance(step)
    rig.settle(job)
    assert rig.calls("e4.heartbeat") == [(attempt_id(rig, job),)] * 3
    assert rig.attempts(job)[0][3:] == ("completed", "Exited 0")


@pytest.mark.parametrize(("markers", "verdict", "results"), [
    (("compile-error line 3",), "Compilation Error", []),
    (("print-expected", "case 3 exit 1"), "Runtime Error 9/10", [(n, "RE" if n == 3 else "AC") for n in range(1, 11)]),
    (("print 0",), "Wrong Answer 0/10", [(n, "WA") for n in range(1, 11)]),
])
def test_a_verdict_completes_the_job(rig: Rig, markers: tuple[str, ...], verdict: str, results: list[tuple[int, str]]):
    """Plan 9.6: a compile error, a wrong answer and a runtime error are verdicts, and every case runs after a failed
    one (FR-09)."""
    problem = rig.problem(ACCEPTED)
    job = rig.job("code_eval", "prog.c", text("prog.c", *markers), problem_id=problem)
    rig.run(job)
    assert rig.attempts(job)[0][3:] == ("completed", verdict)
    assert [(n, v) for n, v, _ in rig.results(job)] == results
    assert rig.state(job) == "released"
    assert_invariants(settled=True)


def test_a_submit_runs_at_its_problems_memory(rig: Rig):
    """PRODUCT_SPEC section 2: a Submit's ram_mib is its problem's memory_limit_mib, and the JVM gets three quarters
    of it (D-85)."""
    problem = rig.problem([b"1\n"], memory_limit_mib=384)
    job = rig.job("code_eval", "Main.java", text("Main.java", "print-expected"), problem_id=problem,
                  vector=Vector(1000, 384))
    rig.run(job)
    assert rig.runner.specs[0].limits.ram_mib == 384
    runs = [call.argv for call in rig.runner.calls if call.argv[0] == "java" and "--dry-run" not in call.argv]
    assert runs == [["java", "-Xmx288m", "-Xss64m", "-XX:+UseSerialGC", "-cp", "/out", "Main"]]
    assert rig.attempts(job)[0][3:] == ("completed", "Accepted 1/1")


@pytest.mark.parametrize(("type_code", "argv"), [
    ("python_ml", ["python3", "-E", "-s", "-B", "-u", "/job/prog.py"]),
    ("cpu_bound", ["python3", "-I", "-B", "/job/prog.py"]),
])
def test_a_one_run_job_runs_once_and_exits(rig: Rig, type_code: str, argv: list[str]):
    """python_ml runs prog.py with -E -s -B -u, never -I (SUMMARY's E1-2 note); a benchmark type runs as a Run's
    language does; both end with "Exited <code>" (plan 9.6) and a result file of one item."""
    job = rig.job(type_code, "prog.py", text("prog.py", "print hi", "exit 3"))
    rig.run(job)
    assert rig.runner.calls[-1].argv == argv and rig.runner.calls[-1].stdin is None
    assert rig.attempts(job)[0][3:] == ("completed", "Exited 3")
    item, = rig.result(job)["runs"]
    assert (item["k"], item["exit_code"], item["stdout"]) == (1, 3, "hi\n")


# ---- failures -------------------------------------------------------------------------------------------

def test_the_deadline_fails_the_job_with_timeout(rig: Rig, clock: FakeClock):
    """Plan 9.5's deadline row: time_limit_s on the clock from the move to running; the job fails with timeout once
    the stop is confirmed, and only then is it released."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=2)  # the playground input: 5 s
    seen = watch(rig, job)
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)
    rig.settle(job)
    assert rig.attempts(job)[0][3:] == ("timeout", None)
    assert rig.reasons(job)[-2:] == [("failed", "E1", "time limit exceeded"), ("released", "E3", "release committed")]
    assert seen[-2:] == [("failed", False, True), ("released", False, False)]
    assert_invariants(settled=True)


def test_the_timeout_flag_is_set_before_anything_is_killed(db: TempDb, tmp_path: Path, clock: FakeClock):
    """Plan 9.5: the flag comes first, so what the worker says as it is killed (here a memory kill racing the
    deadline's kill: exit 137 alone cannot tell the two apart) never changes how the attempt ends. Catches the flag
    set after the kill."""
    rig = Rig(db, tmp_path / "data", clock, launcher=lambda runner: OomOnKill(ThreadLauncher(runner, clock)))
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=2)
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)
    rig.settle(job)
    assert rig.attempts(job)[0][3:] == ("timeout", None)
    assert rig.reasons(job)[-2] == ("failed", "E1", "time limit exceeded")


@pytest.mark.parametrize(("markers", "end_reason", "reason"), [
    (("print before", "oom"), "memory_limit", "memory limit exceeded"),
    (("no-such-marker",), "crash", "sandbox error"),
])
def test_a_memory_kill_or_a_sandbox_error_fails_the_job(rig: Rig, markers: tuple[str, ...], end_reason: str,
                                                         reason: str):
    """Plan 9.5's oom and error rows: failed after the confirmed stop, then released, never a verdict."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", *markers))
    rig.run(job)
    assert rig.attempts(job)[0][3:] == (end_reason, None)
    assert rig.reasons(job)[-2:] == [("failed", "E1", reason), ("released", "E3", "release committed")]
    assert sandboxes(rig, job) == [] and rig.results(job) == []
    assert_invariants(settled=True)


def test_close_worker_false_leaves_the_state_alone(rig: Rig, clock: FakeClock):
    """D-08: E4 has claimed the attempt (the worker was marked lost), so the supervisor kills its worker and leaves
    the job, its sandbox and its allocation to E4's recover()."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 1"))
    rig.start(job)
    clock.wait_for_waiters(3)
    assert rig.db.stubs.e4.close_worker(attempt_id(rig, job))  # E4 owns the end now
    clock.advance(1.0)
    rig.settle(job)
    assert rig.state(job) == "running" and rig.holds(job) and sandboxes(rig, job) == [f"job-{job.job_id}-a1"]
    assert rig.attempts(job)[0][3] is None and rig.calls("e3.release") == []
    assert_invariants()


def test_a_worker_whose_output_ends_without_done_changes_nothing(db: TempDb, tmp_path: Path, clock: FakeClock):
    """Plan 9.5 step 4: E4 sees the silence after 6 s and owns the rest (FR-12)."""
    rig = Rig(db, tmp_path / "data", clock, launcher=lambda runner: Scripted(Line("compiled", ok=True), Eof()))
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert rig.state(job) == "running" and rig.holds(job) and sandboxes(rig, job) == [f"job-{job.job_id}-a1"]
    assert rig.attempts(job)[0][3] is None and rig.calls("e4.close_worker") == []
    assert_invariants()


def test_a_stop_that_cannot_be_confirmed_releases_nothing(rig: Rig, clock: FakeClock, json_log: Path):
    """Plan 9.5 and invariant 4: the allocation stays held, the job is neither ended nor requeued, staff are
    alerted."""
    rig.runner.stuck = True
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.start(job)
    assert rig.runner.removed.wait(10)  # the stop has begun (real seconds bound a failing test)
    clock.wait_for_waiters(1)  # the supervisor alone, confirming: the worker has ended
    clock.advance(rig.config.stop_confirm_timeout_s)
    rig.settle(job)
    assert rig.state(job) == "running" and rig.holds(job) and rig.calls("e3.release") == []
    [line] = logged(json_log, "stop_not_confirmed")
    assert {"type": "alert", "kind": "stop_not_confirmed", "job_id": job.job_id,
            "detail": f"StopNotConfirmed: {line['error']}"} in rig.db.stubs.hub.events
    assert line["level"] == "ERROR"


# ---- before the sandbox runs ----------------------------------------------------------------------------

def test_a_job_no_longer_allocated_is_not_started(rig: Rig):
    """Plan 9.5 step 1: a job that left allocated (here one never admitted) closes its attempt as not_started and
    starts nothing."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.dispatch(job, Limits(1000, 256, None, 28))
    rig.settle(job)
    assert rig.state(job) == "queued" and rig.attempts(job) == [(1, None, False, "not_started", None)]
    assert rig.runner.specs == [] and not rig.folder(job).exists()


# ---- unexpected faults (code review of E1-2) -----------------------------------------------------------

def test_a_bug_before_running_ends_the_job_as_the_servers_failure(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                                                   json_log: Path):
    """A fault that is no database error (a bug) once the sandbox has started: logged, alerted, the sandbox stopped,
    the job cancelled as the server's failure and released, so nothing holds its allocation until a restart
    (D-219)."""
    def broken(self: Supervisor) -> None:
        raise RuntimeError("a bug in the running transaction")

    monkeypatch.setattr(Supervisor, "_running_once", broken)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("cancelled", "E1", "the server failed to run the job"),
                                     ("released", "E3", "release committed")]
    assert rig.attempts(job)[0][3] == "crash" and sandboxes(rig, job) == []
    assert {"type": "alert", "kind": "supervisor_failed", "job_id": job.job_id,
            "detail": "RuntimeError: a bug in the running transaction"} in rig.db.stubs.hub.events
    assert logged(json_log, "supervisor_failed")[0]["level"] == "ERROR"
    assert_invariants(settled=True)


def test_a_worker_that_e4_never_registered_is_ended_by_e1(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """A bug, no database error, with no liveness row: E4's sweep can never find the job, so E1 ends it (D-219),
    without asking close_worker()."""
    def register_worker(attempt_id: int) -> None:
        raise RuntimeError("a bug in E4's register_worker")

    monkeypatch.setattr(rig.db.stubs.e4, "register_worker", register_worker)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("failed", "E1", "the server failed to run the job"),
                                     ("released", "E3", "release committed")]
    assert rig.calls("e4.close_worker") == [] and sandboxes(rig, job) == [] and e1_threads() == []
    assert_invariants(settled=True)


@pytest.mark.parametrize("fault_at", ["the running transaction", "register_worker"])
def test_a_dropped_connection_before_e4_registers_the_worker_waits_for_recovery(
        db: TempDb, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, json_log: Path, fault_at: str):
    """CLAUDE.md invariant 10 (the owner's rule of 2026-12-02, D-223): a database or connection error never fails or
    cancels a job. Before E4 registers the worker no sweep can find it, so the job waits for recovery: its sandbox
    stopped and confirmed, its attempt open and its allocation held, staff alerted. The connection drops in the
    running transaction (the server ends its backend, so the job stays allocated) or under E4's register_worker (the
    job is running, and E4's recover() requeues it once it finds it)."""
    data = tmp_path / "data"
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock))
    if fault_at == "register_worker":
        def register_worker(attempt_id: int) -> None:
            raise psycopg.OperationalError("server closed the connection unexpectedly")

        monkeypatch.setattr(db.stubs.e4, "register_worker", register_worker)
    else:
        monkeypatch.setattr(supervisor, "transition", DropTheDatabase(db.owner_url, "running", times=1))
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
    rig.run(job)
    running = fault_at == "register_worker"
    assert rig.state(job) == ("running" if running else "allocated") and rig.holds(job)
    assert rig.attempts(job) == [(1, f"job-{job.job_id}-a1" if running else None, running, None, None)]
    assert sandboxes(rig, job) == [] and e1_threads() == [] and rig.e1.supervised() == []
    assert [state for state, _, _ in rig.reasons(job) if state in ("cancelled", "failed")] == []
    assert {"type": "alert", "kind": "attempt_left_for_recovery", "job_id": job.job_id} in db.stubs.hub.events
    assert [(line["level"], line["job_id"]) for line in logged(json_log, "attempt_left_for_recovery")] == \
           [("ERROR", job.job_id)]
    assert_invariants()  # not settled: the job waits for recovery, its attempt open
    if running:
        assert rig.recover(job)  # E4's recover() once it finds the job (played)
        assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
        assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
        assert_invariants(settled=True)


def test_a_dropped_connection_in_a_registered_job_ends_in_a_requeue(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                                     monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """The owner's decision of 2026-12-01 (D-220): an unexpected server error in a job whose worker E4 registered (here
    the connection drops under E4's write of a beat) only alerts staff, and the supervisor touches the job no more; E4's
    sweep then treats it as a lost worker and requeues it (FR-14), so it ends in a requeue, never failed by E1."""
    data = tmp_path / "data"
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock))

    def heartbeat(attempt_id: int) -> bool:
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(db.stubs.e4, "heartbeat", heartbeat)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)  # the first beat, whose relay meets the dropped connection
    rig.settle(job)
    assert rig.state(job) == "running" and rig.holds(job) and sandboxes(rig, job)  # left to E4 as it was
    assert rig.reasons(job)[-1] == ("running", "E1", "sandbox started") and rig.calls("e4.close_worker") == []
    assert {"type": "alert", "kind": "supervisor_failed", "job_id": job.job_id,
            "detail": "OperationalError: server closed the connection unexpectedly"} in db.stubs.hub.events
    assert [line["job_id"] for line in logged(json_log, "attempt_left_to_e4")] == [job.job_id]
    assert rig.recover(job)  # E4's sweep: no beat came, so the worker is lost
    assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
    assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
    assert_invariants(settled=True)


def test_a_fault_after_the_claim_is_e1s_to_end(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """D-08: once close_worker() gave the attempt to its supervisor, E4's sweep no longer sees it, so E1 ends it as
    the server's failure, after the confirmed stop, and releases it."""
    def write_result(*args: object) -> None:
        raise RuntimeError("a fault after the claim")

    monkeypatch.setattr(supervisor, "write_result", write_result)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("failed", "E1", "the server failed to run the job"),
                                     ("released", "E3", "release committed")]
    assert rig.calls("e4.close_worker") == [(attempt_id(rig, job),)] and sandboxes(rig, job) == []
    assert_invariants(settled=True)


class AbandonOnClear(threading.Event):
    """The supervisor's wake-up event, whose first clear() lets stop() abandon the attempt just before it: the
    interleaving that lost abandon()'s wake-up."""

    def __init__(self, supervisor: Supervisor) -> None:
        super().__init__()
        self.supervisor = supervisor
        self.done = False

    def clear(self) -> None:
        if not self.done:
            self.done = True
            self.supervisor.abandon()  # sets this very event, which the clear below then clears
        super().clear()


def test_an_abandon_between_the_check_and_the_clear_is_not_lost(rig: Rig, clock: FakeClock):
    """Code review of E1-2: the supervisor looks at _abandoned again after it clears its wake-up, so it ends at once
    instead of waiting for a line or the clock."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
    rig.start(job)
    clock.wait_for_waiters(3)
    supervisor = rig.e1._supervisors[job.job_id]  # pyright: ignore[reportPrivateUsage]
    worker = supervisor._worker  # pyright: ignore[reportPrivateUsage]
    assert worker is not None
    waiting_on = worker.channel.arrived
    worker.channel.arrived = AbandonOnClear(supervisor)
    waiting_on.set()  # the supervisor wakes, finds nothing, and clears its new wake-up event
    assert supervisor.join(2.0)  # real seconds: without the second look it waits on the clock for ever
    rig.e1.stop(job.job_id)
    assert rig.attempts(job)[0][3] == "worker_lost" and sandboxes(rig, job) == []


# ---- the silent-failure review of E1-2 ----------------------------------------------------------------

def test_a_finish_whose_answer_was_lost_is_seen_at_the_next_try(rig: Rig, clock: FakeClock,
                                                                  monkeypatch: pytest.MonkeyPatch):
    """The end committed but its answer was lost: the next try finds it committed, so the verdict stands and the
    job is released."""
    real = Supervisor._finish_once  # pyright: ignore[reportPrivateUsage]
    lost = threading.Semaphore(0)

    def finish_once(self: Supervisor, outcome: Any) -> None:
        real(self, outcome)
        if not getattr(finish_once, "done", False):
            finish_once.done = True  # type: ignore[attr-defined]
            lost.release()
            raise psycopg.OperationalError("the connection dropped before COMMIT's answer came")

    monkeypatch.setattr(Supervisor, "_finish_once", finish_once)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "exit 4"))
    rig.start(job)
    assert lost.acquire(timeout=10)  # real seconds bound a failing test
    clock.wait_for_waiters(1)  # the supervisor alone, waiting to try again
    clock.advance(1.0)
    rig.settle(job)
    assert rig.reasons(job)[-2:] == [("completed", "E1", "Exited 4"), ("released", "E3", "release committed")]
    assert_invariants(settled=True)


# ---- the owner's decision of 2026-12-02 (D-222, D-223) -----------------------------------------------------------

@pytest.mark.parametrize("failed_saves", [3, 8])
def test_the_database_dropping_while_an_accepted_submits_end_is_saved_never_fails_it(
        db: TempDb, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, json_log: Path,
        failed_saves: int):
    """The owner's test (D-222): the database drops while an Accepted Submit's end is saved (the server ends the
    saving transaction's backend, so the test_results and the attempt's end it wrote roll back). Once the database
    returns, the job ends completed or requeued, never failed. Back within SAVE_RETRY_S (3 failed saves), the next
    try saves the end with its 10 results, once. Back only after the 8 tries of the 60 s, the claim goes back to E4
    (reopen_worker), staff are alerted, and E4's sweep recovers the worker as lost and requeues the job (FR-14)."""
    assert sum(BACKOFF) == supervisor.SAVE_RETRY_S
    data = tmp_path / "data"
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock))
    drop = DropTheDatabase(db.owner_url, "completed", times=failed_saves)
    monkeypatch.setattr(supervisor, "transition", drop)
    problem = rig.problem(ACCEPTED)
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem)
    rig.start(job)
    fail_saves(drop, clock, failed_saves)
    rig.settle(job)
    attempt = attempt_id(rig, job)
    assert [line["attempt"] for line in logged(json_log, "attempt_end_failed")] == list(range(1, failed_saves + 1))
    if failed_saves < len(BACKOFF) + 1:
        assert rig.reasons(job)[-2:] == [("completed", "E1", "Accepted 10/10"), ("released", "E3", "release committed")]
        assert rig.results(job) == [(n, "AC", 0) for n in range(1, 11)]
        assert rig.calls("e4.reopen_worker") == []
    else:
        assert rig.state(job) == "running" and rig.holds(job) and sandboxes(rig, job) == []
        assert rig.calls("e4.reopen_worker") == [(attempt,)] and rig.results(job) == []
        assert {"type": "alert", "kind": "attempt_given_back", "job_id": job.job_id} in db.stubs.hub.events
        assert rig.recover(job)  # E4's sweep: the worker's row is alive again and no beat comes, so it is lost
        assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
    assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
    assert_invariants(settled=True)


def test_a_job_whose_end_e4_cannot_take_back_waits_for_recovery(rig: Rig, clock: FakeClock,
                                                                monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """D-222: the database is still down when the claim goes back after SAVE_RETRY_S, so E4 cannot take it either:
    the job waits, running with its allocation, its attempt open and its results on disk, for the reconciliation at
    startup; staff are alerted; never failed by E1."""
    drop = DropTheDatabase(rig.db.owner_url, "completed", times=len(BACKOFF) + 1)
    monkeypatch.setattr(supervisor, "transition", drop)

    def reopen_worker(attempt_id: int) -> bool:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(rig.db.stubs.e4, "reopen_worker", reopen_worker)
    problem = rig.problem(ACCEPTED)
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem)
    rig.start(job)
    fail_saves(drop, clock, len(BACKOFF) + 1)
    rig.settle(job)
    assert rig.state(job) == "running" and rig.holds(job) and sandboxes(rig, job) == []
    assert rig.attempts(job)[0][3] is None and (rig.folder(job) / "cases.json").is_file()
    assert {"type": "alert", "kind": "attempt_left_for_recovery", "job_id": job.job_id} in rig.db.stubs.hub.events
    assert [(line["level"], line["claimed"]) for line in logged(json_log, "attempt_left_for_recovery")] == \
           [("ERROR", True)]
    assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
    assert_invariants(settled=True)


@pytest.mark.parametrize("closed", [True, False])
def test_a_close_worker_that_raised_gives_the_claim_back(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                         monkeypatch: pytest.MonkeyPatch, json_log: Path,
                                                         closed: bool):
    """D-222: when close_worker() raises, whether it closed the worker's row is unknown (its answer lost after the
    write, or no write at all). The supervisor gives the claim back: a closed row is reopened (attempt_given_back),
    one still alive is left as it is, so E4's sweep recovers the worker either way and requeues the job."""
    data = tmp_path / "data"
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock))
    stub = db.stubs.e4
    real = stub.close_worker

    def close_worker(attempt_id: int) -> bool:
        if closed:
            real(attempt_id)  # the row is closed; the connection loses the answer
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(stub, "close_worker", close_worker)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert rig.state(job) == "running" and rig.holds(job)
    assert rig.calls("e4.reopen_worker") == [(attempt_id(rig, job),)]
    given_back = {"type": "alert", "kind": "attempt_given_back", "job_id": job.job_id} in db.stubs.hub.events
    assert given_back is closed
    assert [line["job_id"] for line in logged(json_log, "attempt_left_to_e4")] == ([] if closed else [job.job_id])
    assert rig.recover(job)
    assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
    assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
    assert_invariants(settled=True)


def _caused_by(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(("error", "found"), [
    (psycopg.OperationalError("server closed the connection unexpectedly"), True),
    (PoolTimeout("couldn't get a connection after 30.00 sec"), True),
    (psycopg.errors.AdminShutdown("terminating connection due to administrator command"), True),
    (_caused_by(RuntimeError("tx(E1): a statement failed"), psycopg.OperationalError("lost")), True),
    (RuntimeError("a bug"), False),
    (OSError(errno.ENOSPC, "No space left on device"), False),
    (_caused_by(RuntimeError("a bug"), KeyError("raised from another bug")), False),
])
def test_database_fault_is_a_psycopg_error_or_raised_from_one(error: BaseException, found: bool):
    """The test of CLAUDE.md invariant 10 (D-223): which faults never fail or cancel a job."""
    assert supervisor.database_fault(error) is found


def test_database_fault_ends_on_a_cause_that_loops():
    error = RuntimeError("its own cause")
    error.__cause__ = error
    assert supervisor.database_fault(error) is False


def test_a_finish_refused_by_another_engines_move_is_alerted(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """Only another engine's move can take the job out of running under E1's claim: staff are alerted, the attempt
    closes and its folder goes, and E1 releases nothing of a job it no longer owns."""
    real = Supervisor._finish_once  # pyright: ignore[reportPrivateUsage]

    def finish_once(self: Supervisor, outcome: Any) -> None:
        with tx("E4") as t:
            transition(t, self.job_id, "failed", "E4", "moved by another engine", expected="running")
        real(self, outcome)

    monkeypatch.setattr(Supervisor, "_finish_once", finish_once)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert {"type": "alert", "kind": "attempt_end_refused", "job_id": job.job_id} in rig.db.stubs.hub.events
    assert rig.attempts(job)[0][3] == "crash" and not rig.folder(job).exists()
    assert rig.state(job) == "failed" and rig.holds(job)  # the mover's to release


def test_a_supervisor_that_cannot_start_ends_its_attempt_at_dispatch(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                                                       json_log: Path):
    """No thread left to start: dispatch ends the attempt itself, alerted, cancelled and released, and leaves nothing
    in E1's registry for a later stop() to trip over."""
    def start(self: Supervisor) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(Supervisor, "start", start)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.start(job)
    assert rig.reasons(job)[-2:] == [("cancelled", "E1", "the server failed to run the job"),
                                     ("released", "E3", "release committed")]
    assert rig.attempts(job) == [(1, None, False, "crash", None)] and rig.e1.supervised() == []
    assert {"type": "alert", "kind": "dispatch_failed", "job_id": job.job_id} in rig.db.stubs.hub.events
    assert logged(json_log, "dispatch_failed")[0]["level"] == "ERROR"
    rig.e1.stop(job.job_id)  # E4's recover() of such a job finds nothing to stop
    assert_invariants(settled=True)


@pytest.mark.parametrize(("how", "kind"), [("the database is down", "attempt_left_for_recovery"),
                                           ("the job was moved", "attempt_end_refused")])
def test_a_job_whose_supervisor_and_whose_cancel_fail_is_not_called_cancelled(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                                                             how: str, kind: str):
    """The silent failure review, pass 2, finding 6. Catches staff told that a job has to be sent again before it is
    cancelled: when it cannot be, Recovery runs it again by itself."""
    def start(self: Supervisor) -> None:
        raise RuntimeError("can't start new thread")

    def cancel(self: Supervisor, _reason: str, _end_reason: str) -> None:
        if kind == "attempt_left_for_recovery":
            raise psycopg.OperationalError(how)

    monkeypatch.setattr(Supervisor, "start", start)
    monkeypatch.setattr(Supervisor, "_cancel", cancel)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.start(job)
    assert [event["kind"] for event in rig.db.stubs.hub.events if event.get("type") == "alert"] == [kind]


def test_a_runner_that_cannot_tell_never_confirms_a_stop(rig: Rig, json_log: Path):
    """Whatever a runner raises while listing its sandboxes is no confirmation (invariant 4): stop_not_confirmed,
    alerted, nothing released."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.runner.list_error = OSError("docker did not answer")
    rig.run(job)
    assert rig.state(job) == "running" and rig.holds(job)
    [line] = logged(json_log, "stop_not_confirmed")
    assert {"type": "alert", "kind": "stop_not_confirmed", "job_id": job.job_id,
            "detail": f"StopNotConfirmed: {line['error']}"} in rig.db.stubs.hub.events
    assert "OSError" in line["error"]


DYING_CHILD = "import sys\nprint('{\"t\": \"beat\"}', flush=True)\nsys.exit(3)\n"


def test_a_worker_that_dies_is_logged_with_its_exit_code(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                         json_log: Path):
    """A child whose output ends without done (it crashed) is E4's to recover (FR-12), and its exit code reaches the
    log at once."""
    rig = Rig(db, tmp_path / "data", clock,
              launcher=lambda runner: SubprocessLauncher([sys.executable, "-c", DYING_CHILD]))
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    line, = logged(json_log, "worker_died")
    assert (line["level"], line["job_id"], line["exit_code"]) == ("ERROR", job.job_id, 3)
    assert rig.state(job) == "running"


def test_a_folder_that_new_run_half_made_is_removed(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    real = Files.new_run

    def new_run(self: Files, job_id: int, attempt_no: int) -> RunFolder:
        real(self, job_id, attempt_no)
        raise OSError(errno.EACCES, "out/ could not be made writable")

    monkeypatch.setattr(Files, "new_run", new_run)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert not rig.folder(job).exists() and rig.attempts(job)[0][3] == "crash"


def test_a_python_ml_archive_waits_for_e1_3b(rig: Rig):
    """The owner's move of payload.zip to E1-3, which E1-3b builds (D-262): until then the job ends before start,
    cancelled with its reason, released, and its archive removed."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as made:
        made.writestr("main.py", "print(1)\n")
    job = rig.job("python_ml", "payload.zip")
    (rig.payload(job) / "payload.zip").write_bytes(archive.getvalue())
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("cancelled", "E1", "python_ml archives run from E1-3b on"),
                                     ("released", "E3", "release committed")]
    assert rig.attempts(job) == [(1, None, False, "not_started", None)]
    assert not (rig.payload(job) / "payload.zip").exists() and rig.runner.specs == []
    assert_invariants(settled=True)


def test_a_python_ml_job_on_a_runner_without_ml_ends_before_any_sandbox(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """Design 9 (D-268): DockerRunner says runs_ml False until E1-3b's ML image, and a python_ml job then ends before
    any sandbox, cancelled with ML_LATER, released, its payload removed (uncounted: test_breaker.py); on a runner that
    runs ML it runs (test_a_one_run_job_runs_once_and_exits)."""
    monkeypatch.setattr(rig.runner, "runs_ml", False)
    job = rig.job("python_ml", "prog.py", text("prog.py", "print hi"))
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("cancelled", "E1", "python_ml jobs run from slice E1-3b on, in the ML image"),
                                     ("released", "E3", "release committed")]
    assert rig.attempts(job) == [(1, None, False, "not_started", None)]
    assert rig.runner.specs == [] and not (rig.payload(job) / "prog.py").exists()
    assert_invariants(settled=True)


# ---- the ends that count as the server's fault (C-1c, jobs_failing) -----------------------------------------------------

def test_the_ends_by_the_servers_fault_are_counted_and_a_good_end_starts_again(rig: Rig,
                                                                              monkeypatch: pytest.MonkeyPatch):
    """Catches an end of the server's left out of the count: a sandbox that does not start, one that breaks, a bug in the
    supervisor and a supervisor that has no thread. A job's own bad files count for nothing and end no row; a program that
    ran is a good end, a memory kill too."""
    def one(*markers: str) -> tuple[int, int]:
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", *markers)))
        return rig.e1.faults()

    def broken(self: Supervisor) -> None:
        raise RuntimeError("test: a bug")

    with monkeypatch.context() as patch:
        patch.setattr(rig.runner, "start_error", SandboxError("test: Docker does not answer"))
        assert one("print 1") == (1, 1)
    assert one("no-such-marker") == (2, 2)
    with monkeypatch.context() as patch:
        patch.setattr(Supervisor, "_running_once", broken)
        assert one("print 1") == (3, 3)
    with monkeypatch.context() as patch:
        patch.setattr(Supervisor, "start", broken)
        rig.start(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))
    assert rig.e1.faults() == (4, 4)
    missing = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    (rig.payload(missing) / "prog.c").unlink()
    rig.run(missing)
    assert rig.e1.faults() == (4, 4) and rig.reasons(missing)[-2][0] == "cancelled"
    assert one("oom") == (0, 0)
    assert one("no-such-marker") == (1, 1)
    assert one("print 1") == (0, 0)
    assert_invariants(settled=True)


def test_a_time_limit_is_a_good_end(rig: Rig, clock: FakeClock):
    """Catches a class whose programs all loop taken for a server that fails (jobs_failing's closest normal event)."""
    rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "no-such-marker")))
    assert rig.e1.faults() == (1, 1)
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=2)
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)
    rig.settle(job)
    assert rig.attempts(job)[0][3:] == ("timeout", None) and rig.e1.faults() == (0, 0)


def test_a_lost_worker_counts_and_the_last_servers_attempts_do_not(db: TempDb, tmp_path: Path, clock: FakeClock):
    """Catches programs that all die with their worker seen by nobody, and a restart in a full lab that looks like one:
    the reconciliation stops the attempts that the last server left open before this one has dispatched any, and
    server_restarted already tells of them."""
    launcher = lambda runner: Scripted(Line("compiled", ok=True), Eof())  # noqa: E731 (a worker that dies at once)
    old = Rig(db, tmp_path / "data", clock, launcher=launcher)
    left = [old.job("cpu_bound", "prog.c", text("prog.c", "print 1")) for _ in range(3)]
    for job in left:
        old.run(job)
    new = Rig(db, tmp_path / "data", clock, launcher=launcher)
    for job in left:
        new.e1.stop(job.job_id)
    assert new.e1.faults() == (0, 0)
    lost = new.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    new.run(lost)
    assert new.e1.faults() == (0, 0)  # E4 has not found it yet
    new.e1.stop(lost.job_id)
    assert new.e1.faults() == (1, 1)
    new.e1.stop(lost.job_id)  # nothing is open any more
    assert new.e1.faults() == (1, 1)
