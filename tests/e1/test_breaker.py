"""Slice E1-2: the start-failure breaker of PRODUCT_SPEC section 20, with D-06 kept (section 22 row 18): a sandbox
that cannot start ends its job cancelled ("sandbox failed to start"), released, never requeued; after 3 start
failures within 60 s E1 pauses admission (reason "sandbox failing") and alerts staff; an administrator resumes.

The oracle is section 20 and the reviewer's focus 5: three start failures within 60 s pause admission once, and a
later success does not resume it by itself.
"""
from __future__ import annotations

import errno
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import AdmissionState, Limits
from app.config import Config
from app.e1_execution import supervisor as supervisor_module
from app.e1_execution.files import Files, RunFolder
from app.e1_execution.sandbox import SandboxError, SandboxSpec
from app.e1_execution.supervisor import ServerFaults, StartBreaker
from app.e2_scheduling import E2Service
from tests.e1.rig import Job, Rig, text
from tests.helpers import TempDb, assert_invariants, logged

RACES = 100


def test_three_failures_within_60_s_trip_once_and_hold_while_admission_is_paused(clock: FakeClock):
    """The owner's rule of 2026-12-01: tripped, a failure counts only once admission reads resumed, and then it is the
    first of a new window; between the trip and the pause no resume is read at all."""
    breaker = StartBreaker(clock)
    assert [breaker.failed(), breaker.failed()] == [False, False]
    clock.advance(59.9)
    assert breaker.failed() is True  # the third within 60 s
    assert [breaker.failed(False) for _ in range(3)] == [False] * 3  # the pause is still being made
    assert not breaker.tripped
    breaker.paused()
    assert breaker.tripped
    clock.advance(600.0)
    assert [breaker.failed(True) for _ in range(5)] == [False] * 5  # still paused: nothing counts
    assert breaker.failed(None) is False and breaker.tripped  # E2 could not say: it stays tripped
    assert breaker.failed(False) is False and not breaker.tripped  # resumed: the first of a new window
    assert [breaker.failed(), breaker.failed()] == [False, True]


def test_failures_more_than_60_s_apart_never_trip(clock: FakeClock):
    breaker = StartBreaker(clock)
    outcomes = []
    for _ in range(6):
        outcomes.append(breaker.failed())
        clock.advance(30.0)
    assert outcomes == [False] * 6


def test_a_start_that_succeeds_empties_the_window(clock: FakeClock):
    breaker = StartBreaker(clock)
    breaker.failed()
    breaker.failed()
    breaker.succeeded()
    assert [breaker.failed(), breaker.failed(), breaker.failed()] == [False, False, True]


def failing_at_once(clock: FakeClock, racers: int) -> list[bool]:
    """failed() of one breaker from racers threads released by one Barrier."""
    breaker = StartBreaker(clock)
    barrier = threading.Barrier(racers)
    outcomes: list[bool] = []
    lock = threading.Lock()

    def fail() -> None:
        barrier.wait(timeout=10)
        tripped = breaker.failed()
        with lock:
            outcomes.append(tripped)

    threads = [threading.Thread(target=fail) for _ in range(racers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return sorted(outcomes)


def test_failures_at_once_trip_exactly_once(clock: FakeClock):
    """Four supervisors whose starts fail at the same moment, 100 times: one pause each time."""
    for _ in range(RACES):
        assert failing_at_once(clock, 4) == [False, False, False, True]


@pytest.fixture
def real_e2(db: TempDb, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> tuple[Rig, E2Service,
                                                                                                    list[str]]:
    """The rig with the real E2, whose admission state the breaker reads, and the reason of each pause it gets."""
    data = tmp_path / "data"
    e2 = E2Service(Config(data_dir=data), clock)
    rig = Rig(db, data, clock, e2=e2)
    pauses: list[str] = []
    real = e2.pause_admission

    def pause_admission(reason: str) -> None:
        pauses.append(reason)
        real(reason)

    monkeypatch.setattr(e2, "pause_admission", pause_admission)
    return rig, e2, pauses


def admit_while_open(rig: Rig, e2: E2Service, most: int = 10) -> list[Job]:
    """The admission loop's part, played: a job is admitted, and fails to start, only while admission is open."""
    jobs: list[Job] = []
    while not e2.admission_state().paused and len(jobs) < most:
        job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
        rig.run(job)
        jobs.append(job)
    return jobs


def test_three_start_failures_pause_admission_once_and_a_success_does_not_resume_it(
        real_e2: tuple[Rig, E2Service, list[str]], json_log: Path):
    """Focus 5, through the supervisor: each failed start is cancelled, released and never requeued (D-06); the third
    pauses admission once, after the COMMIT that cancelled its job, and alerts staff; a fourth, allocated before the
    pause, pauses nothing more; a start that then succeeds resumes nothing."""
    rig, e2, pauses = real_e2
    rig.runner.start_error = SandboxError("Docker does not answer")
    jobs = admit_while_open(rig, e2)
    assert len(jobs) == 3 and pauses == ["sandbox failing"] and rig.state(jobs[2]) == "released"
    late = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(late)  # allocated before the pause, failing after it
    for job in [*jobs, late]:
        assert rig.reasons(job)[-2:] == [("cancelled", "E1", "sandbox failed to start"),
                                         ("released", "E3", "release committed")]
        assert rig.attempts(job) == [(1, None, False, "crash", None)]
    alerts = [event for event in rig.db.stubs.hub.events if event.get("type") == "alert"]
    assert alerts == [{"type": "alert", "kind": "sandbox_failing", "job_id": jobs[2].job_id,
                       "detail": "SandboxError: Docker does not answer"}]
    assert [line["level"] for line in logged(json_log, "sandbox_failing")] == ["ERROR"]
    rig.runner.start_error = None
    ok = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(ok)
    assert rig.attempts(ok)[0][3:] == ("completed", "Exited 0")
    assert e2.admission_state().paused and pauses == ["sandbox failing"]
    assert_invariants(settled=True)


def test_a_resume_10_s_after_a_pause_with_the_sandbox_still_failing_pauses_again(
        real_e2: tuple[Rig, E2Service, list[str]], clock: FakeClock):
    """The owner's rule of 2026-12-01: after an administrator's resume, at most 3 more jobs fail to start before
    admission pauses again. Catches a breaker that holds for a time instead of reading the resume."""
    rig, e2, pauses = real_e2
    rig.runner.start_error = SandboxError("Docker does not answer")
    assert len(admit_while_open(rig, e2)) == 3
    clock.advance(10.0)
    e2.resume_admission()
    again = admit_while_open(rig, e2)
    assert len(again) == 3 and e2.admission_state().paused and pauses == ["sandbox failing"] * 2
    assert all(rig.reasons(job)[-2][2] == "sandbox failed to start" for job in again)
    assert_invariants(settled=True)


def test_a_resume_with_a_working_sandbox_is_not_paused_by_failures_from_before_it(
        real_e2: tuple[Rig, E2Service, list[str]], clock: FakeClock):
    """The window restarts empty at the first failure after the resume: two failures while paused and one after the
    resume (jobs allocated before the pause) are no three within 60 s."""
    rig, e2, pauses = real_e2
    rig.runner.start_error = SandboxError("Docker does not answer")
    assert len(admit_while_open(rig, e2)) == 3
    for _ in range(2):
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))  # while paused: not counted
    clock.advance(10.0)
    e2.resume_admission()
    rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))  # after the resume: the first of a window
    rig.runner.start_error = None
    for job in admit_while_open(rig, e2, most=3):
        assert rig.attempts(job)[0][3:] == ("completed", "Exited 0")
    assert not e2.admission_state().paused and pauses == ["sandbox failing"]
    assert_invariants(settled=True)


def test_whether_programs_can_start_is_said_in_the_runners_own_words(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """D-360: what the server's start asks, for the administrator who resumes. Catches the reason swallowed (the page
    could only say 'no'), a runner's error that becomes a 500, and Docker asked while a transaction holds locks."""
    rig.e1.check_sandboxes()  # FakeRunner is always ready
    with tx("E1"), pytest.raises(RuntimeError, match="open transaction"):
        rig.e1.check_sandboxes()

    def missing() -> dict[str, Any]:
        raise SandboxError("the image judge-c:1 is not there: build it")

    monkeypatch.setattr(rig.runner, "check", missing)
    with pytest.raises(ApiError) as refused:
        rig.e1.check_sandboxes()
    assert (refused.value.status, refused.value.error) == (409, "the image judge-c:1 is not there: build it")


def test_admission_already_paused_is_not_paused_again(rig: Rig):
    """Paused by an administrator or the health guard: the breaker alerts but leaves the pause and its reason."""
    rig.db.stubs.e2.admission = AdmissionState(True, "host unhealthy", "fcfs", None, None, None)
    rig.runner.start_error = SandboxError("Docker does not answer")
    for _ in range(3):
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))
    assert rig.calls("e2.pause_admission") == []
    assert [event["kind"] for event in rig.db.stubs.hub.events if event.get("type") == "alert"] == ["sandbox_failing"]


def test_a_broken_problem_does_not_pause_admission(rig: Rig, json_log: Path):
    """Code review of E1-2: a case file missing (a problem's own data, FileNotFoundError) fails each Submit to that
    problem with an ERROR line and an alert for that job, and counts for the breaker no more than a bad payload."""
    problem = rig.problem([b"1\n", b"2\n"])
    (rig.data / "problems" / str(problem) / "02.out").unlink()
    jobs = [rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem) for _ in range(3)]
    for job in jobs:
        rig.run(job)
        assert rig.reasons(job)[-2:] == [("cancelled", "E1", "the job's files could not be prepared"),
                                         ("released", "E3", "release committed")]
    assert rig.calls("e2.pause_admission") == [] and logged(json_log, "sandbox_start_failed") == []
    refused = logged(json_log, "job_files_refused")
    assert [line["job_id"] for line in refused] == [job.job_id for job in jobs]
    assert "FileNotFoundError" in refused[0]["traceback"]  # the stack reaches staff, not only the error's text
    assert [event["kind"] for event in rig.db.stubs.hub.events if event.get("type") == "alert"] == [
        "job_files_refused"] * 3
    assert all(event["detail"].startswith("FileNotFoundError: ") and "02.out" in event["detail"]
               for event in rig.db.stubs.hub.events if event.get("type") == "alert")


def test_a_disk_that_fails_every_job_counts(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """A disk that is full fails every job's preparation alike: that pauses admission, as a sandbox that cannot
    start does."""
    def new_run(self: Files, job_id: int, attempt_no: int) -> RunFolder:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Files, "new_run", new_run)
    for _ in range(3):
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))
    assert rig.calls("e2.pause_admission") == [("sandbox failing",)]


def test_a_problem_folder_that_cannot_be_read_does_not_pause_admission(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """The silent-failure review of E1-2: one problem's folder with the wrong owner (EACCES) is that problem's, not
    every job's: it is refused per job, and admission stays open."""
    def case(self: Files, case_no: int, input_path: str, expected_path: str) -> object:
        raise PermissionError(errno.EACCES, "Permission denied", input_path)

    monkeypatch.setattr(Files, "case", case)
    problem = rig.problem([b"1\n"])
    for _ in range(3):
        rig.run(rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=problem))
    assert rig.calls("e2.pause_admission") == []


def test_a_full_disk_when_the_spec_is_written_pauses_admission(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """ENOSPC is every job's, wherever it is met."""
    real_open = open

    def full(path: Any, mode: str = "r", *args: Any, **rest: Any) -> Any:
        if Path(path).name == "spec.json":
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        return real_open(path, mode, *args, **rest)

    monkeypatch.setattr(supervisor_module, "open", full, raising=False)
    for _ in range(3):
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))
    assert rig.calls("e2.pause_admission") == [("sandbox failing",)]


def test_a_start_that_times_out_is_a_failed_start(rig: Rig):
    """Whatever the runner raises at start, a hung Docker command's timeout included, counts for the breaker."""
    rig.runner.start_error = subprocess.TimeoutExpired(["docker", "run"], 30)
    for _ in range(3):
        job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
        rig.run(job)
        assert rig.reasons(job)[-2][2] == "sandbox failed to start"
    assert rig.calls("e2.pause_admission") == [("sandbox failing",)]


def test_a_pause_that_cannot_be_made_is_alerted_as_such_and_tried_again(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                                                       json_log: Path):
    """The silent-failure review of E1-2: staff learn that admission is still open, and the next failure tries the
    pause again at once instead of counting three more."""
    tried: list[str] = []

    def pause_admission(reason: str) -> None:
        tried.append(reason)
        if len(tried) == 1:
            raise RuntimeError("E2 does not answer")

    monkeypatch.setattr(rig.db.stubs.e2, "pause_admission", pause_admission)
    rig.runner.start_error = SandboxError("Docker does not answer")
    for _ in range(4):
        rig.run(rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")))
    assert tried == ["sandbox failing", "sandbox failing"]
    assert [event["kind"] for event in rig.db.stubs.hub.events if event.get("type") == "alert"] == [
        "admission_pause_failed", "sandbox_failing"]
    assert [event["detail"] for event in rig.db.stubs.hub.events if event.get("type") == "alert"] == [
        "SandboxError: Docker does not answer; RuntimeError: E2 does not answer", "SandboxError: Docker does not answer"]
    assert logged(json_log, "admission_pause_failed")[0]["level"] == "ERROR"


def test_a_pause_by_a_full_disk_names_the_disk(real_e2: tuple[Rig, E2Service, list[str]],
                                               monkeypatch: pytest.MonkeyPatch):
    """C-1c's code review, pass 2, finding 1. Catches staff sent to Docker, which answers, while the disk is full."""
    rig, e2, _ = real_e2

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(rig.e1._ctx.files, "new_run", full)
    admit_while_open(rig, e2)
    [alert] = [event for event in rig.db.stubs.hub.events if event.get("kind") == "sandbox_failing"]
    assert "No space left on device" in alert["detail"]


def test_archives_waiting_for_e1_3b_are_no_start_failures(rig: Rig):
    """The payload.zip move: three such jobs end before start, and admission stays open."""
    for _ in range(3):
        job = rig.job("python_ml", "payload.zip")
        rig.run(job)
        assert rig.reasons(job)[-2][2] == "python_ml archives run from E1-3b on"
    assert rig.calls("e2.pause_admission") == []


def test_ml_jobs_on_a_runner_without_ml_are_no_start_failures(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """Design 9 (D-268): three python_ml jobs on a runner with runs_ml False end before start, and admission stays
    open."""
    monkeypatch.setattr(rig.runner, "runs_ml", False)
    for _ in range(3):
        job = rig.job("python_ml", "prog.py", text("prog.py", "print 1"))
        rig.run(job)
        assert rig.reasons(job)[-2][2] == "python_ml jobs run from slice E1-3b on, in the ML image"
    assert rig.calls("e2.pause_admission") == []


def test_a_stop_that_cannot_be_confirmed_still_counts(rig: Rig, clock: FakeClock, json_log: Path):
    """Docker down is when the breaker is needed most: when even the stop of a failed start cannot be confirmed,
    the failure counts and the pause still goes, at once; the job keeps its allocation (invariant 4)."""
    rig.runner.start_error = SandboxError("Docker does not answer")
    rig.runner.stuck = True
    jobs = [rig.job("cpu_bound", "prog.c", text("prog.c", "print 1")) for _ in range(3)]
    for job in jobs:
        rig.runner.specs.append(fake_spec(rig, job))  # a container that list_sandboxes keeps naming
        rig.start(job)
        clock.wait_for_waiters(1)
        clock.advance(rig.config.stop_confirm_timeout_s)
        rig.settle(job)
        assert rig.state(job) == "allocated" and rig.holds(job)
    assert rig.calls("e2.pause_admission") == [("sandbox failing",)]
    assert len(logged(json_log, "stop_not_confirmed")) == 3


def fake_spec(rig: Rig, job: Job) -> SandboxSpec:
    return SandboxSpec(f"job-{job.job_id}-a1", Limits(1000, 256, None, 28), rig.data, rig.data,
                       {"orch.job_id": str(job.job_id)})


# ---- ServerFaults: what C-1c's jobs_failing reads ---------------------------------------------------------------------

def test_faults_in_a_row_count_attempts_and_users_and_a_good_end_ends_the_row():
    """Catches the server's own failures seen only as each student's bad luck (the incident-thinker's first finding), and
    one student's program that breaks its own sandbox taken for them: the row counts the users too."""
    faults = ServerFaults()
    assert faults.in_a_row() == (0, 0)
    for user in ("a", "b", "c"):
        faults.ended(user, by_server=True)
    assert faults.in_a_row() == (3, 3)
    faults.ended("d", by_server=False)
    assert faults.in_a_row() == (0, 0)
    for _ in range(10):
        faults.ended("a", by_server=True)
    assert faults.in_a_row() == (10, 1)


def test_ends_at_once_are_each_counted_once():
    """Supervisors end attempts on threads of their own: 8 at once, 100 times. It cannot show a missing lock: CPython 3.13
    changes threads only at calls and loops, and none falls inside these steps (tried in C-1c, with short_turns too)."""
    for _ in range(RACES):
        faults, barrier = ServerFaults(), threading.Barrier(8)

        def end(n: int, faults: ServerFaults = faults, barrier: threading.Barrier = barrier) -> None:
            barrier.wait(timeout=10)
            for _ in range(5):
                faults.ended(f"u{n}", by_server=True)

        threads = [threading.Thread(target=end, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert faults.in_a_row() == (40, 8)
