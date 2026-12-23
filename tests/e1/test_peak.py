"""Slice C-3 (D-317): attempts.peak_ram_mib, the highest measured memory among the runs or cases of an attempt that
ended completed, written by the UPDATE that ends it, at most the booked memory; empty for every other ending."""
from __future__ import annotations

import pytest

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.types import Vector
from app.e1_execution.sandbox import ExecResult
from app.e1_execution.supervisor import stored_peak
from app.e4_monitoring.state import transition
from tests.e1.rig import Job, Rig, text
from tests.helpers import assert_invariants

FALSE_PEAK = 1 << 20  # MiB, what a program that writes its own measurement could claim (D-265)


def ending(rig: Rig, job: Job) -> tuple[str | None, str | None, int | None]:
    """(end_reason, verdict, peak_ram_mib) of the job's one attempt."""
    [row] = rig.all("SELECT end_reason, verdict, peak_ram_mib FROM attempts WHERE job_id = %s", (job.job_id,))
    return row


def result(peak: int | None) -> ExecResult:
    return ExecResult(0, 5, False, False, False, False, peak)


@pytest.mark.parametrize(("peaks", "booked", "stored"), [
    ([], 256, None), ([None], 256, None), ([None, 12, None], 256, 12), ([10, 35, 20], 256, 35), ([0], 256, 0),
    ([256], 256, 256), ([257], 256, 256), ([FALSE_PEAK, 3], 256, 256)])
def test_the_stored_peak_is_the_highest_measured_at_most_the_booking(peaks: list[int | None], booked: int,
                                                                      stored: int | None):
    assert stored_peak([result(peak) for peak in peaks], booked) == stored


def test_a_run_that_timed_out_has_no_measured_peak():
    """The kill ends the measuring too, so what is read then is the program's own number (security pass of C-3): a
    program that writes one and loops past its limit must not have it stored as measured."""
    late = ExecResult(-9, 5000, True, False, False, False, 200)
    assert stored_peak([late], 256) is None
    assert stored_peak([result(12), late], 256) == 12


def test_a_run_of_three_inputs_stores_the_highest_peak(rig: Rig):
    job = rig.job("code_run", "prog.c", text("prog.c", "case 1 peak 10", "case 2 peak 35", "case 3 peak 20"),
                  inputs=[b"a", b"b", b"c"])
    rig.run(job)
    assert [item["peak_ram_mib"] for item in rig.result(job)["runs"]] == [10, 35, 20]
    assert ending(rig, job) == ("completed", "Ran 3", 35)
    assert_invariants(settled=True)


def test_a_submit_stores_the_highest_peak_of_its_cases(rig: Rig):
    problem = rig.problem([b"1\n", b"2\n", b"3\n"])
    job = rig.job("code_eval", "prog.c", text("prog.c", "peak 10", "case 2 peak 35", "case 2 exit 1"),
                  problem_id=problem)
    rig.run(job)
    assert ending(rig, job) == ("completed", "Wrong Answer 0/3", 35)


@pytest.mark.parametrize("type_code", ["cpu_bound", "python_ml"])
def test_a_one_run_job_stores_its_own_peak(rig: Rig, type_code: str):
    job = rig.job(type_code, "prog.py", text("prog.py", "peak 44", "exit 3"))
    rig.run(job)
    assert ending(rig, job) == ("completed", "Exited 3", 44)


def test_a_false_peak_is_stored_as_the_booking(rig: Rig):
    """The program's own user writes the measurement (D-265): catches a claim of 1 TiB in the log."""
    job = rig.job("code_run", "prog.c", text("prog.c", f"peak {FALSE_PEAK}"), vector=Vector(1000, 256))
    rig.run(job)
    assert ending(rig, job) == ("completed", "Ran 1", 256)


@pytest.mark.parametrize(("markers", "expected"), [
    (("peak 9", "oom"), ("memory_limit", None, None)),
    (("no-such-marker",), ("crash", None, None)),
    (("compile-error line 3", "peak 9"), ("completed", "Compilation Error", None)),
    (("print 1",), ("completed", "Ran 1", None)),  # nothing measured it
])
def test_an_ending_without_a_measured_run_stores_none(rig: Rig, markers: tuple[str, ...],
                                                      expected: tuple[str | None, ...]):
    job = rig.job("code_run", "prog.c", text("prog.c", *markers))
    rig.run(job)
    assert ending(rig, job) == expected


def test_a_job_that_hits_its_deadline_stores_none(rig: Rig, clock: FakeClock):
    """Input 1 was measured before the deadline: the attempt did not complete, so its peak would be a part's."""
    job = rig.job("code_run", "prog.c", text("prog.c", "case 1 peak 9", "case 2 sleep 100"), inputs=[b"a", b"b"],
                  time_limit_s=2)
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)
    rig.settle(job)
    assert ending(rig, job) == ("timeout", None, None)


def test_a_cancelled_job_and_a_lost_worker_store_none(rig: Rig, clock: FakeClock):
    cancelled = rig.job("code_run", "prog.c", text("prog.c", "peak 9"))
    with tx("E2") as t:
        transition(t, cancelled.job_id, "cancelled", "E2", "cancelled by a test", expected="queued")
    assert rig.all("SELECT peak_ram_mib FROM attempts WHERE job_id = %s", (cancelled.job_id,)) == []
    lost = rig.job("cpu_bound", "prog.c", text("prog.c", "peak 9", "sleep 5"))
    rig.start(lost)
    clock.wait_for_waiters(3)
    assert rig.recover(lost)
    rig.settle(lost)
    assert ending(rig, lost) == ("worker_lost", None, None)
