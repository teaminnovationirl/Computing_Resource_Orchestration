"""Slice E2-7: the per-student limits of PRODUCT_SPEC section 15 (D-176, D-186), a submit's wait of at most 3 s for
E2's lock (D-195), a Submit replacing its student's queued Run in one transaction (D-186), the removal of a replaced
Run's inputs (D-199), and E2Port.admission_state() (D-196): the reviewer's items 1, 2 and 5 of the E2-7 plan.

The oracle is section 15: per student, a Run is accepted only while no code job is active, a Submit only while no
Submit is active, and one python_ml job at a time; active is queued, admitted, allocated or running; staff are not
limited; 409 {"error": "job <id> is still running", "job_id"}. Races use real threads on the pool's connections, a
Barrier and a gate on E2's lock that opens once every racer waits on it, 100 times each: every run reaches the check
under the lock, never only the one read before it.
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
from psycopg import errors

import app.e2_scheduling.service as service
from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import (AdmissionState, Committed, QueueEntry, RunInput, Snapshot, SubmitRequest, SubmitResult,
                              User)
from app.e2_scheduling import E2Service
from app.e2_scheduling.service import insert_job
from tests.helpers import (SMALL, OffsetClock, TempDb, assert_invariants, assert_queue_is_the_queued_rows, job_history,
                           job_state, logged, make_user, queue_entry)

Spool = Callable[[bytes], Path]
RUNS = 100
PY = b"print(input())\n"
C = b"int main(void) { return 0; }\n"
RUN = SubmitRequest("code_run", source_name="a.py")
SUBMIT = SubmitRequest("code_eval", problem_id=12, source_name="a.c")
ML = SubmitRequest("python_ml", source_name="train.py")
KINDS = {"two Runs": (RUN, PY), "two Submits": (SUBMIT, C), "two python_ml jobs": (ML, PY)}


def student() -> User:
    return User(make_user("student"), "student")


def payload_path(job_id: int) -> str:
    with tx("E2") as cur:
        row = cur.execute("SELECT payload_path FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None
    return row[0]


def job_count() -> int:
    with tx("E2") as cur:
        row = cur.execute("SELECT count(*) FROM jobs").fetchone()
    assert row is not None
    return row[0]


def wait_for_waiters(e2: E2Service, count: int, futures: Sequence[Any] = ()) -> None:
    """Return once count threads wait on E2's lock; fail if a racer ends first or 10 s pass."""
    deadline = time.monotonic() + 10
    while e2.lock.waiting < count:
        early = [future for future in futures if future.done()]
        assert not early, f"a racer ended before E2's lock opened: {[f.exception() or f.result() for f in early]}"
        assert time.monotonic() < deadline, f"{count} racers never waited on E2's lock"
        threading.Event().wait(0.001)


def race_at_e2s_lock(e2: E2Service, pool: ThreadPoolExecutor, calls: Sequence[Callable[[], Any]]) -> list[Any]:
    """Every call at once, released by one Barrier while this thread holds E2's lock, which it lets go once every
    racer waits on it; each outcome is the call's result or the exception it raised, in the order of calls."""
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> Any:
        barrier.wait(timeout=10)
        return call()

    e2.lock.acquire()
    try:
        futures = [pool.submit(run, call) for call in calls]
        wait_for_waiters(e2, len(calls), futures)
    finally:
        e2.lock.release()
    return [future.exception(timeout=30) or future.result() for future in futures]


# ---- reviewer item 1: one job, one 409 ----------------------------------------------------------------------------

@pytest.mark.parametrize("kind", list(KINDS))
def test_two_submits_by_one_student_at_once_give_one_job_and_one_409_naming_it(e2: E2Service, seeded: TempDb,
                                                                               spool: Spool, tmp_path: Path, kind: str):
    """Both pass the check read before the lock (neither is inserted yet), so the check under the lock decides: one
    job, and a 409 that names it. Catches a check made only before the lock (two jobs), and a 409 naming the wrong
    job. The refused upload went with its payload folder (D-195), so nothing is left in the spool."""
    req, source = KINDS[kind]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(RUNS):
            user = student()
            paths = [spool(source), spool(source)]
            outcomes = race_at_e2s_lock(e2, pool, [partial(e2.submit, user, req, path) for path in paths])
            [accepted] = [outcome for outcome in outcomes if isinstance(outcome, SubmitResult)]
            [refused] = [outcome for outcome in outcomes if isinstance(outcome, ApiError)]
            assert (refused.status, refused.error, refused.job_id) == (
                409, f"job {accepted.job_id} is still running", accepted.job_id)
    assert job_count() == RUNS
    assert len(list((tmp_path / "payloads").iterdir())) == RUNS
    assert list((tmp_path / "spool").iterdir()) == []
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants(settled=True)


def test_a_run_and_a_submit_at_once_end_one_of_two_ways(e2: E2Service, seeded: TempDb, spool: Spool):
    """The adaptation of item 1 for a mixed pair (D-186): a Submit is never refused because of its student's own
    Run. Run first: both are accepted and the Submit cancels the queued Run; Submit first: the Run gets 409 naming
    the Submit. Catches any third outcome, such as the Submit refused or both kept active."""
    seen: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(RUNS):
            user = student()
            run, submit = race_at_e2s_lock(e2, pool, [partial(e2.submit, user, RUN, spool(PY)),
                                                      partial(e2.submit, user, SUBMIT, spool(C))])
            assert isinstance(submit, SubmitResult) and job_state(submit.job_id) == "queued"
            if isinstance(run, SubmitResult):
                assert job_history(run.job_id)[-1] == ("queued", "cancelled", "E2", service.REPLACED)
                seen["Run first"] += 1
            else:
                assert isinstance(run, ApiError) and (run.status, run.job_id) == (409, submit.job_id)
                seen["Submit first"] += 1
    assert sum(seen.values()) == RUNS
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants(settled=True)


@pytest.mark.parametrize("user", [User("FAC001", "faculty"), User("ADM001", "administrator")],
                         ids=["faculty", "administrator"])
def test_staff_are_not_limited(e2: E2Service, seeded: TempDb, spool: Spool, user: User):
    """Section 15: faculty and administrators are not limited. Catches the role ignored."""
    for req, source in KINDS.values():
        for _ in range(2):
            assert e2.submit(user, req, spool(source)).state == "queued"
    assert job_count() == 6
    assert_invariants(settled=True)


def test_a_student_with_a_queued_submit_may_not_run_and_one_ml_job_blocks_the_next(e2: E2Service, seeded: TempDb,
                                                                                  spool: Spool):
    """The rest of section 15's table, one at a time: a Submit active refuses a Run and a Submit; a python_ml job
    active refuses another but no code job; each 409 comes before validation, so even a bad request gets it."""
    user = student()
    submit = e2.submit(user, SUBMIT, spool(C))
    for req in (RUN, SUBMIT, replace(RUN, source_name="a.h")):
        with pytest.raises(ApiError) as caught:
            e2.submit(user, req, spool(PY))
        assert (caught.value.status, caught.value.job_id) == (409, submit.job_id)
    ml = e2.submit(user, ML, spool(PY))
    with pytest.raises(ApiError) as caught:
        e2.submit(user, ML, spool(PY))
    assert (caught.value.status, caught.value.job_id) == (409, ml.job_id)
    assert_invariants(settled=True)


# ---- reviewer item 2: 503 after 3 s, 409 at once ----------------------------------------------------------------

def test_a_submit_answers_503_after_3_s_while_a_409_answers_at_once(e2: E2Service, seeded: TempDb, spool: Spool,
                                                                    tmp_path: Path, json_log: Path):
    """Another thread holds E2's lock (a stalled cycle). A student with an active Run gets 409 at once, read before
    the lock; another student waits about 3 s, then gets 503 with Retry-After 2, and nothing of the request is left:
    no job, no payload folder, and the upload, already moved, went with its folder (D-195). Catches the check taken
    under the lock (the 409 would wait), a wait with no bound (the request thread is tied up), and a 503 that leaves
    a payload folder behind."""
    busy, other = student(), student()
    first = e2.submit(busy, RUN, spool(PY))
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with e2.lock:
            holding.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert holding.wait(10)
        sources = [spool(PY), spool(PY)]
        start = time.monotonic()
        with pytest.raises(ApiError) as conflict:
            e2.submit(busy, RUN, sources[0])
        conflict_s, start = time.monotonic() - start, time.monotonic()
        with pytest.raises(ApiError) as stalled:
            e2.submit(other, RUN, sources[1])
        stalled_s = time.monotonic() - start
    finally:
        release.set()
        holder.join(10)
    assert (conflict.value.status, conflict.value.job_id) == (409, first.job_id) and conflict_s < 1.0
    assert (stalled.value.status, stalled.value.retry_after_s) == (503, 2) and 2.9 <= stalled_s < 10
    assert job_count() == 1 and len(list((tmp_path / "payloads").iterdir())) == 1
    assert sources[0].exists() and not sources[1].exists()  # the 409 came before the move, the 503 after it
    [line] = [line for line in logged(json_log, "submit_refused") if line["status"] == 503]
    assert line["level"] == "WARNING" and line["waited_ms"] >= 2900
    assert_invariants(settled=True)


# ---- reviewer item 5: a Submit replaces its student's queued Run ------------------------------------------------

def test_a_submit_cancels_its_students_queued_run_and_queues_itself(e2: E2Service, seeded: TempDb, spool: Spool,
                                                                    tmp_path: Path, json_log: Path):
    """D-186: the Run is cancelled with the reason "replaced by a Submit" and the Submit queued; the Run leaves the
    queue before its event, and its event comes before the Submit's; after COMMIT its inputs and inputs.json are
    removed and its source stays (D-199); the submit line names the Run it replaced."""
    user = student()
    run = e2.submit(user, replace(RUN, inputs=(RunInput(spool(b"1\n")), RunInput(spool(b"2\n")))), spool(PY))
    folder = tmp_path / payload_path(run.job_id)
    assert sorted(path.name for path in folder.iterdir()) == ["inputs", "inputs.json", "prog.py"]
    events = len(seeded.stubs.hub.events)
    submit = e2.submit(user, SUBMIT, spool(C))
    assert job_history(run.job_id)[-1] == ("queued", "cancelled", "E2", "replaced by a Submit")
    assert job_state(submit.job_id) == "queued"
    assert [(event["job_id"], event["state"]) for event in seeded.stubs.hub.events[events:]] == [
        (run.job_id, "cancelled"), (submit.job_id, "queued")]
    assert [path.name for path in folder.iterdir()] == ["prog.py"]
    assert [line["replaced"] for line in logged(json_log, "submit")] == [[], [run.job_id]]
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants(settled=True)


@pytest.mark.parametrize("reason", ["400", "409 under the lock", "503", "database error before COMMIT"])
def test_a_submit_refused_for_any_reason_leaves_the_run_queued_with_its_inputs(
        e2: E2Service, seeded: TempDb, spool: Spool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str):
    """Reviewer item 5: whatever refuses the Submit, the Run is still queued, still in E2's queue, and keeps its inputs.
    The database error comes after the cancel's writes, so that row catches the cancel committed on its own, a queue
    removal that runs although the transaction rolled back, and inputs removed before COMMIT; the 409 under the lock
    comes before the cancel, and the 400 and the 503 before the transaction (code review of E2-7)."""
    user = student()
    run = e2.submit(user, replace(RUN, inputs=(RunInput(spool(b"1\n")),)), spool(PY))
    folder = tmp_path / payload_path(run.job_id)
    if reason == "400":
        with pytest.raises(ApiError) as caught:
            e2.submit(user, replace(SUBMIT, source_name="a.h"), spool(C))
        assert caught.value.status == 400
    elif reason == "database error before COMMIT":
        def fail(*_args: Any) -> Any:
            raise errors.CheckViolation("the insert fails after the cancel")

        monkeypatch.setattr(service, "insert_job", fail)
        with pytest.raises(errors.CheckViolation):
            e2.submit(user, SUBMIT, spool(C))
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            e2.lock.acquire()
            try:
                future = pool.submit(e2.submit, user, SUBMIT, spool(C))
                wait_for_waiters(e2, 1, [future])
                if reason == "409 under the lock":  # another Submit of this student became active meanwhile
                    with tx("E2") as cur:
                        other, _ = insert_job(cur, user.user_id, replace(SUBMIT, cpu_millicores=1000, ram_mib=256,
                                                                         vram_mib=0, time_limit_s=5), 2, "payloads/x", "c")
                    e2.queue.push(queue_entry(other))
                    expected = 409
                else:
                    future.exception(timeout=10)  # the 3 s pass while this thread holds the lock
                    expected = 503
            finally:
                e2.lock.release()
            refused = future.exception(timeout=10)
        assert isinstance(refused, ApiError) and refused.status == expected
    assert job_state(run.job_id) == "queued" and run.job_id in e2.queue
    assert sorted(path.name for path in folder.iterdir()) == ["inputs", "inputs.json", "prog.py"]
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants(settled=True)


SMALL_RUN = replace(RUN, cpu_millicores=100)  # fits the stub's 500 free millicores; a Submit's 1,000 does not
SNAPSHOT = Snapshot(cpu_free=500, ram_free=117964, gpu_free={})


@pytest.mark.parametrize("cycle_first", [True, False], ids=["cycle first", "submit first"])
def test_each_order_of_a_submit_and_an_admission_cycle(e2_stubbed: E2Service, seeded: TempDb, spool: Spool,
                                                       cycle_first: bool):
    """Both outcomes of item 5, each proven every run: the cycle first admits the Run, and the Submit goes beside it
    (a Run past queued is not cancelled); the Submit first cancels the Run, and the cycle cannot admit the Submit,
    which does not fit, so it stays queued."""
    e2, e3 = e2_stubbed, seeded.stubs.e3
    e3.snapshot_value = SNAPSHOT
    e3.allocate_results[:] = [Committed(1, None)]
    user = student()
    run = e2.submit(user, SMALL_RUN, spool(PY))
    if cycle_first:
        e2.run_cycle()
        submit = e2.submit(user, SUBMIT, spool(C))
    else:
        submit = e2.submit(user, SUBMIT, spool(C))
        e2.run_cycle()
    assert (job_state(run.job_id), job_state(submit.job_id)) == ("admitted" if cycle_first else "cancelled", "queued")
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants()


def test_a_submit_racing_the_admission_cycle_ends_one_of_two_ways(e2_stubbed: E2Service, seeded: TempDb,
                                                                  spool: Spool):
    """Reviewer item 5, raced 100 times: the cycle and the Submit both wait on E2's lock and take it in either order.
    Either the Run ends cancelled and the Submit is queued, or the Run is admitted and the Submit is queued beside it;
    after each run E2's map, heap and FIFO hold exactly the queued rows. Catches a Run cancelled after its admission,
    a Submit refused, and a queue left out of step with the database."""
    e2, e3 = e2_stubbed, seeded.stubs.e3
    e3.snapshot_value = SNAPSHOT
    seen: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for n in range(RUNS):
            user = student()
            run = e2.submit(user, SMALL_RUN, spool(PY))
            e3.allocate_results[:] = [Committed(n + 1, None)]
            submit, cycled = race_at_e2s_lock(e2, pool, [partial(e2.submit, user, SUBMIT, spool(C)), e2.run_cycle])
            assert isinstance(submit, SubmitResult) and cycled is None and job_state(submit.job_id) == "queued"
            state = job_state(run.job_id)
            assert state in ("admitted", "cancelled"), state
            seen["cycle first" if state == "admitted" else "Submit first"] += 1
            assert_queue_is_the_queued_rows(e2.queue)
            assert e2.cancel_queued(submit.job_id, "test")  # an empty queue for the next run
    assert sum(seen.values()) == RUNS
    assert_invariants()


# ---- E2Port.admission_state() ---------------------------------------------------------------------------------

def test_admission_state_answers_while_another_thread_holds_e2s_lock(e2_stubbed: E2Service, seeded: TempDb,
                                                                     db_clock: OffsetClock):
    """D-196: the admin status and C-1's watchdog read how long E2's lock has been held and how long ago the last cycle
    ended, without the lock, so they answer while a cycle is stuck. Catches admission_state() taking the lock (it
    would not answer within 1 s) and ages read from the wall clock instead of E2's."""
    e2 = e2_stubbed
    assert e2.admission_state() == AdmissionState(False, None, "fcfs", None, None, None)
    e2.pause_admission("host health")
    e2.set_policy("need")
    e2.run_cycle()
    db_clock.advance(5)
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with e2.lock:
            holding.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert holding.wait(10)
        db_clock.advance(7)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                state = pool.submit(e2.admission_state).result(timeout=1)
            finally:
                release.set()  # before the pool waits for its worker, so a failure costs 1 s, not 30
    finally:
        release.set()
        holder.join(10)
    assert state == AdmissionState(True, "host health", "need", None, 7.0, 12.0, held_recent_s=7.0,
                                   waited_recent_s=0.0, queued=0)
    assert e2.admission_state().lock_held_s is None


def from_another_thread(call: Callable[[], Any]) -> Any:
    """call's result from a thread of its own, within 1 s: a call that waits for E2's lock fails the test."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(call).result(timeout=1)


def test_the_queued_count_is_read_without_e2s_lock(e2_stubbed: E2Service):
    """Catches the count taken with len(queue), which waits for E2's lock: the watchdog would hang with the stalled cycle
    it is there to report (C-1c, planted bug 8)."""
    at = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    for job_id in (1042, 1043, 1044):
        e2_stubbed.queue.push(QueueEntry(job_id, "01FE24BCS901", 3, at, SMALL))
    e2_stubbed.lock.acquire()
    try:
        during = from_another_thread(e2_stubbed.admission_state)
    finally:
        e2_stubbed.lock.release()
    e2_stubbed.queue.remove(1043)
    assert (during.queued, during.lock_held_s, e2_stubbed.admission_state().queued) == (3, 0.0, 2)


def test_a_long_hold_and_a_long_wait_are_seen_for_10_s_after_they_end(e2_stubbed: E2Service, db_clock: OffsetClock):
    """Catches a hold or a wait that begins and ends between two looks of the watchdog, or a wait that a submit gives up
    after 3 s: read only while they last, both would be missed (C-1c). One of 1 s or less is none."""
    e2 = e2_stubbed

    def recent() -> tuple[float, float]:
        state = e2.admission_state()
        return state.held_recent_s, state.waited_recent_s

    def held_for(seconds: float, *, waited: float | None = None) -> None:
        """Hold E2's lock for seconds, while a submit asks for it waited seconds before the end."""
        e2.lock.acquire()
        db_clock.advance(seconds - (waited or 0.0))
        waiter = threading.Thread(target=lambda: e2.lock.acquire(timeout=10) and e2.lock.release())
        try:
            if waited is not None:
                waiter.start()
                wait_for_waiters(e2, 1)
                db_clock.advance(waited)
            during.append(recent())
        finally:
            e2.lock.release()
        if waited is not None:
            waiter.join(10)
            assert not waiter.is_alive()

    during: list[tuple[float, float]] = []
    held_for(1.0, waited=1.0)
    assert (during.pop(), recent()) == ((1.0, 1.0), (0.0, 0.0))
    held_for(6.0, waited=2.5)
    assert (during.pop(), recent()) == ((6.0, 2.5), (6.0, 2.5))
    db_clock.advance(9.0)
    held_for(3.0)
    assert during.pop() == (3.0, 0.0), "12 s after its end the first hold is still shown"
    db_clock.advance(9.9)
    assert recent() == (3.0, 0.0)
    db_clock.advance(0.2)
    assert recent() == (0.0, 0.0)


def test_e2s_lock_keeps_64_long_holds_at_most(e2_stubbed: E2Service, db_clock: OffsetClock):
    """Catches a list of holds that grows with every use of the lock (D-157)."""
    for _ in range(100):
        with e2_stubbed.lock:
            db_clock.advance(0.5)
    assert len(e2_stubbed.lock._holds) == 0
    for _ in range(100):
        with e2_stubbed.lock:
            db_clock.advance(2.0)
    assert len(e2_stubbed.lock._holds) == 64 and e2_stubbed.lock.recent(10.0) == (2.0, 0.0)


def test_a_role_that_is_not_staff_is_limited(e2: E2Service, seeded: TempDb, spool: Spool):
    """Security review of E2-7: the limits apply to every role but faculty and administrators, so a role E4 might add
    one day fails closed instead of open. Catches a check written as role == "student"."""
    other = User(make_user("student"), cast(Any, "guest"))
    first = e2.submit(other, RUN, spool(PY))
    with pytest.raises(ApiError) as caught:
        e2.submit(other, RUN, spool(PY))
    assert (caught.value.status, caught.value.job_id) == (409, first.job_id)
    assert_invariants(settled=True)


def test_past_the_waiter_cap_a_submit_answers_503_at_once(e2: E2Service, seeded: TempDb, spool: Spool,
                                                          monkeypatch: pytest.MonkeyPatch):
    """Security review of E2-7: the 3 s bound limits how long a request thread waits for E2's lock, the cap how many
    wait at once, so a stalled cycle cannot hold the server's 40 request threads. With the cap at 2 and two submits
    waiting, a third answers 503 at once; the two then go through once the lock is free."""
    monkeypatch.setattr(service, "SUBMIT_WAITERS_MAX", 2)
    users = [student() for _ in range(3)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        e2.lock.acquire()
        try:
            futures = [pool.submit(e2.submit, user, RUN, spool(PY)) for user in users[:2]]
            wait_for_waiters(e2, 2, futures)
            start = time.monotonic()
            with pytest.raises(ApiError) as caught:
                e2.submit(users[2], RUN, spool(PY))
            elapsed = time.monotonic() - start
        finally:
            e2.lock.release()
        results = [future.result(timeout=30) for future in futures]
    assert (caught.value.status, caught.value.retry_after_s) == (503, 2) and elapsed < 1.0
    assert [result.state for result in results] == ["queued", "queued"]
    assert_invariants(settled=True)


# ---- the owner's decisions of 2026-12-01: benchmark types for staff (D-207), active_job() (D-208) ----------------

BENCHMARK = SubmitRequest("cpu_bound", 1000, 512, 0, 5, source_name="prog.c")


@pytest.mark.parametrize("type_code", ["cpu_bound", "mem_bound", "gpu_bound", "mixed"])
def test_students_are_refused_the_benchmark_types_with_403(e2: E2Service, seeded: TempDb, spool: Spool,
                                                           tmp_path: Path, type_code: str):
    """D-207, a deviation from FR-02: a student's benchmark job could take the whole server for up to 30 minutes outside
    the per-student limits, so students get 403 before anything is read, validated or moved; any role but faculty and
    administrator gets it, so a new role fails closed; faculty and administrators keep the types for the KPI runs.
    Catches the rule left out, a check written as role == "student", the check made after validation (a broken
    request would get its 400 instead), and a refusal that consumes or moves the upload (code review of the follow-up)."""
    req = replace(BENCHMARK, workload_type=type_code)
    for user, request in ((student(), req), (User(make_user("student"), cast(Any, "guest")), req),
                          (student(), replace(req, time_limit_s=601, source_name="prog.h"))):
        path = spool(C)
        with pytest.raises(ApiError) as caught:
            e2.submit(user, request, path)
        assert (caught.value.status, caught.value.field, caught.value.error) == (
            403, "workload_type", "is for faculty and administrators only")
        assert path.read_bytes() == C
    assert not (tmp_path / "payloads").exists() and job_count() == 0
    for staff in (User("FAC001", "faculty"), User("ADM001", "administrator")):
        assert e2.submit(staff, req, spool(C)).state == "queued"
    assert_invariants(settled=True)


def test_active_job_names_the_job_a_new_one_would_collide_with(e2: E2Service, seeded: TempDb, spool: Spool):
    """D-208: the read E4 makes before it reads an upload byte, the same as submit()'s before E2's lock: a Run collides
    with any active code job, a Submit with an active Submit only (it replaces or goes beside a Run, D-186), python_ml
    with python_ml; staff, the benchmark types and unknown types collide with nothing. Each answer is the job_id that
    submit()'s 409 names."""
    user = student()
    assert [e2.active_job(user, kind) for kind in ("code_run", "code_eval", "python_ml")] == [None, None, None]
    run = e2.submit(user, RUN, spool(PY))
    assert [e2.active_job(user, kind) for kind in ("code_run", "code_eval", "python_ml")] == [run.job_id, None, None]
    submit = e2.submit(user, SUBMIT, spool(C))  # replaces the queued Run
    ml = e2.submit(user, ML, spool(PY))
    assert [e2.active_job(user, kind) for kind in ("code_run", "code_eval", "python_ml")] == [
        submit.job_id, submit.job_id, ml.job_id]
    for kind in ("code_run", "python_ml"):
        with pytest.raises(ApiError) as caught:
            e2.submit(user, RUN if kind == "code_run" else ML, spool(PY))
        assert caught.value.job_id == e2.active_job(user, kind)
    assert [e2.active_job(user, kind) for kind in ("cpu_bound", "no_such_type")] == [None, None]
    # the same user_id, which holds active jobs, under other roles: staff collide with nothing, a new role fails closed
    for role in ("faculty", "administrator"):
        assert e2.active_job(User(user.user_id, cast(Any, role)), "code_run") is None
    assert e2.active_job(User(user.user_id, cast(Any, "guest")), "code_run") == submit.job_id
    assert_invariants(settled=True)


def test_active_job_answers_while_e2s_lock_is_held_and_writes_nothing(e2: E2Service, seeded: TempDb, spool: Spool):
    """D-208: read-only, never E2's lock, so E4's check before the upload never waits behind a stalled cycle. Catches
    the read taken under the lock (no answer within 1 s) and a read that writes."""
    user = student()
    run = e2.submit(user, RUN, spool(PY))
    with tx("E2") as cur:
        before = cur.execute("SELECT (SELECT count(*) FROM jobs), (SELECT max(event_id) FROM job_state_history)").fetchone()
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with e2.lock:
            holding.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert holding.wait(10)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                answer = pool.submit(e2.active_job, user, "code_run").result(timeout=1)
            finally:
                release.set()  # before the pool waits for its worker, so a failure costs 1 s, not 30
    finally:
        release.set()
        holder.join(10)
    assert answer == run.job_id
    with tx("E2") as cur:
        assert cur.execute("SELECT (SELECT count(*) FROM jobs), (SELECT max(event_id) FROM job_state_history)").fetchone() == before
    assert_invariants(settled=True)
