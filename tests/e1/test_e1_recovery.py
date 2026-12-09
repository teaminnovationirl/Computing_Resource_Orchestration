"""Slice E1-2, the reviewer's focus 2 as the owner approved it: a lost worker runs stop, confirm, release, requeue in
that order, and a second release gives ALREADY_RELEASED and changes nothing; requeue follows only a lost worker
(context section 9), while E1's own failures and a failed start end the job with no requeue (D-06, section 22 row 18).

E4's recover() (plan 10.6) comes with E4-5+6+7, so these tests play it with E1's stop(), E4's transition, the real
E3's release() and the real E2's requeue(), and check what E1 owes it: E1 touches nothing of an attempt that E4
owns (D-08), stop() returns only once no sandbox of the job is left, and release() cannot come before the stop.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import app.e3_allocation as e3
from app.common.clock import FakeClock
from app.common.db import tx
from app.common.errors import IllegalTransition
from app.common.types import AlreadyReleased, Released
from app.config import Config
from app.e1_execution.launcher import Eof
from app.e1_execution.sandbox import SandboxError
from app.e1_execution.worker import Line
from app.e2_scheduling import E2Service
from app.e4_monitoring.state import transition
from tests.e1.rig import Job, Rig, Scripted, text
from tests.helpers import TempDb, assert_invariants


def snapshot(rig: Rig) -> tuple[Any, ...]:
    """Every row a release writes: capacity, allocations, their audit, the history and the jobs."""
    return (rig.all("SELECT resource_id, allocated FROM resources ORDER BY 1"),
            rig.all("SELECT allocation_id, job_id, status FROM allocations ORDER BY 1"),
            rig.all("SELECT audit_id, action, outcome FROM allocation_audit ORDER BY 1"),
            rig.all("SELECT event_id, to_state::text FROM job_state_history ORDER BY 1"),
            rig.all("SELECT job_id, state::text, retry_count FROM jobs ORDER BY 1"))


def lost(db: TempDb, tmp_path: Path, clock: FakeClock, trigger: str) -> tuple[Rig, Job]:
    """A running job whose worker E4 has declared lost (the beat's False), or whose worker died (its output ended)."""
    data = tmp_path / "data"
    launcher = (lambda runner: Scripted(Line("compiled", ok=True), Eof())) if trigger == "died" else None
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock), launcher=launcher)
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 3", "echo"), inputs=(b"1\n",))
    if trigger == "lost":
        db.stubs.e4.alive = False
        rig.start(job)
        clock.wait_for_waiters(3)
        clock.advance(2.0)  # the first beat, answered False
    else:
        rig.start(job)
    rig.settle(job)
    return rig, job


@pytest.mark.parametrize("trigger", ["lost", "died"])
def test_a_lost_worker_runs_stop_confirm_release_requeue_in_that_order(db: TempDb, tmp_path: Path,
                                                                      clock: FakeClock, trigger: str):
    rig, job = lost(db, tmp_path, clock, trigger)
    # D-08: E4 owns the attempt; E1 has left the job running, its sandbox up and its allocation held.
    assert rig.state(job) == "running" and rig.holds(job) and rig.runner.list_sandboxes(job.job_id)
    assert rig.calls("e4.close_worker") == [] and rig.e1.supervised() == []
    with pytest.raises(IllegalTransition):
        e3.release(job.job_id)  # no release before the stop is confirmed (invariant 4, D-74)
    steps: list[tuple[Any, ...]] = []
    rig.e1.stop(job.job_id)  # message 9: returns only once no sandbox of the job is left
    steps.append(("stop", rig.runner.list_sandboxes(job.job_id), rig.attempts(job)[-1][3]))
    with tx("E4") as t:
        transition(t, job.job_id, "failed", "E4", "worker lost", expected="running")
    steps.append(("release", e3.release(job.job_id), rig.state(job)))
    steps.append(("requeue", rig.e2.requeue(job.job_id), rig.state(job)))
    assert [step[0] for step in steps] == ["stop", "release", "requeue"]
    assert steps[0][1:] == ([], "worker_lost")
    assert isinstance(steps[1][1], Released) and steps[1][2] == "released"
    assert steps[2][1:] == (True, "queued")
    before = snapshot(rig)
    assert isinstance(e3.release(job.job_id), AlreadyReleased) and snapshot(rig) == before
    assert (rig.payload(job) / "inputs" / "1.in").exists()  # kept for the requeued attempt (D-199)
    assert_invariants(settled=True)


@pytest.mark.parametrize("ending", ["deadline", "oom", "sandbox error", "failed start"])
def test_e1s_own_failures_never_requeue(rig: Rig, clock: FakeClock, ending: str):
    """Plan 9.5 and context section 9: time limit, memory limit and the sandbox's error fail the job, a failed start
    cancels it (D-06), each then released; none is requeued; a second release gives AlreadyReleased and changes
    nothing."""
    markers = {"deadline": ("sleep 100",), "oom": ("oom",), "sandbox error": ("no-such-marker",),
               "failed start": ("print 1",)}[ending]
    if ending == "failed start":
        rig.runner.start_error = SandboxError("no image")
    job = rig.job("code_run", "prog.c", text("prog.c", *markers), time_limit_s=2)
    rig.start(job)
    if ending == "deadline":
        clock.wait_for_waiters(3)
        clock.advance(2.0)
    rig.settle(job)
    assert rig.state(job) == "released" and rig.calls("e2.requeue") == []
    assert rig.reasons(job)[-2][0] == ("cancelled" if ending == "failed start" else "failed")
    before = snapshot(rig)
    assert isinstance(e3.release(job.job_id), AlreadyReleased) and snapshot(rig) == before
    assert_invariants(settled=True)


def test_the_recoverys_stop_has_no_grace_and_the_supervisors_keeps_its_own(rig: Rig, clock: FakeClock):
    """E1-3's design 6 (D-251 item 5, D-252 c): what E4 stops is a lost or silent attempt, whose result is never kept,
    so its sandbox is killed at once; the supervisor's own stop at a deadline keeps STOP_GRACE_S, 2 s (baseline)."""
    lost_job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=20)
    rig.start(lost_job)
    clock.wait_for_waiters(3)
    rig.e1.stop(lost_job.job_id)
    rig.settle(lost_job)
    late_job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=2)
    rig.start(late_job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)
    rig.settle(late_job)
    assert rig.runner.stops == [(f"job-{lost_job.job_id}-a1", 0.0), (f"job-{late_job.job_id}-a1", 2.0)]
    assert rig.reasons(late_job)[-2][0] == "failed"
    assert_invariants(settled=True)


def test_stop_of_a_job_whose_supervisor_still_runs_abandons_it(rig: Rig, clock: FakeClock):
    """stop() takes over a running attempt (E4's sweep found it silent while its supervisor waits): the supervisor
    ends without writing anything, the sandbox is gone, the attempt closes as worker_lost, its folder goes, and the
    job is E4's to fail."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=20)
    rig.start(job)
    clock.wait_for_waiters(3)
    rig.e1.stop(job.job_id)
    rig.settle(job)
    assert rig.runner.list_sandboxes(job.job_id) == [] and rig.e1.supervised() == []
    assert rig.attempts(job)[0][3] == "worker_lost" and rig.state(job) == "running"
    assert not rig.folder(job).exists() and rig.calls("e4.close_worker") == []
