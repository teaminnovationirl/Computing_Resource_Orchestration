"""E4-6's recovery (plan 10.6 and 10.9, D-222 to D-224, decisions 3 and 5 of the E4-5+6+7 plan): recover() stops and
confirms, ends the job as a lost worker, releases it and requeues it; Recovery runs one recover a job at a time on 4
threads and keeps one that raised for the next pass; the pass recovers ended jobs that still hold an allocation and
allocated or running jobs with no live worker, once the grace has passed.

The real E3 and E2 sit behind the ports. E1 is a stub whose stop closes the job's open attempt as E1's own does, and
each call to E1, E2 and E3 is recorded with the job's state at that moment. Times are moved back instead of slept (plan
15.6). Each docstring names the bug the test catches.
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

import psycopg
import pytest

import app.e3_allocation as e3
import app.e4_monitoring.recovery as recovery_module
from app.common.clock import FakeClock
from app.common.db import Engine, Tx, tx
from app.common.errors import StopNotConfirmed
from app.common.ports import Engines, engines, install
from app.config import Config
from app.e2_scheduling import E2Service
from app.e4_monitoring.liveness import PASS_S, Liveness, open_liveness_pool
from app.e4_monitoring.recovery import (GRACE_S, REASON_LEAK, REASON_LOST, REASON_STUCK, Recovery, RecoveryPass,
                                        recover)
from app.e4_monitoring.state import transition
from tests.e4.workers import (LOST_AFTER_S, Pool, age, age_job, alerts, alerts_and_ends, open_attempt, row_of,
                              running_attempt)
from tests.helpers import TempDb, advance, assert_invariants, job_history, job_state, logged, make_job
from tests.stubs import StubE1

RACES: Final = 100
ORDERED: Final = ("e1.stop", "e3.release", "e2.requeue")
PAST: Final = GRACE_S + 20  # seconds: older than the grace
CLOSE_ATTEMPTS: Final = ("UPDATE attempts SET ended_at = clock_timestamp(), "
                         "end_reason = CASE WHEN started_at IS NULL THEN 'not_started' ELSE 'worker_lost' END "
                         "WHERE job_id = %s AND ended_at IS NULL")


class StoppingE1(StubE1):
    """E1's stop as the database sees it (plan 9.7): stop_error refuses it with nothing written, as StubE1 does;
    otherwise the job's open attempt closes, as worker_lost or not_started. While gate is set to an Event, stop()
    waits for it after setting entered."""

    def __init__(self) -> None:
        super().__init__()
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def stop(self, job_id: int) -> None:
        super().stop(job_id)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(10), "StoppingE1: never let through"
        with tx("E1") as t:
            t.execute(CLOSE_ATTEMPTS, (job_id,))


@dataclass
class Ports:
    e1: StoppingE1
    e2: E2Service
    calls: list[tuple[str, str | None]] = field(default_factory=list)  # (engine.method, the job's state then)
    failures: dict[str, list[Exception]] = field(default_factory=dict)  # engine.method: errors its next calls raise

    def ordered(self) -> list[tuple[str, str | None]]:
        return [call for call in self.calls if call[0] in ORDERED]


class Recorded:
    """An engine whose calls are recorded in order, each with the state of the job it names (its first argument, when
    that is a job_id), and which raise first the errors a test queued for them."""

    def __init__(self, target: object, name: str, ports: Ports) -> None:
        self._target = target
        self._name = name
        self._ports = ports

    def __getattr__(self, method: str) -> Any:
        real = getattr(self._target, method)
        if not callable(real):
            return real
        name = f"{self._name}.{method}"

        def call(*args: Any) -> Any:
            job = args[0] if args and isinstance(args[0], int) else None
            self._ports.calls.append((name, None if job is None else job_state(job)))
            failures = self._ports.failures.get(name)
            if failures:
                raise failures.pop(0)
            return real(*args)

        return call


@pytest.fixture
def ports(db: TempDb, tmp_path: Path) -> Ports:
    made = Ports(StoppingE1(), E2Service(Config(data_dir=tmp_path)))
    install(Engines(e1=cast(Any, Recorded(made.e1, "e1", made)), e2=cast(Any, Recorded(made.e2, "e2", made)),
                    e3=cast(Any, Recorded(e3, "e3", made)), e4=db.stubs.e4))
    return made


@pytest.fixture
def recovery(ports: Ports) -> Iterator[Recovery]:
    made = Recovery()
    yield made
    assert made.shutdown(10)


@pytest.fixture
def lpool(db: TempDb) -> Iterator[Pool]:
    pool = open_liveness_pool(db.app_url)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def liveness(lpool: Pool) -> Liveness:
    return Liveness(lpool, FakeClock(), LOST_AFTER_S)


def retries_of(job_id: int) -> int:
    with tx("E2") as cur:
        row = cur.execute("SELECT retry_count FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None, f"no job {job_id}"
    return row[0]


def ended_holding() -> int:
    """A job E1 ended as completed whose release has not run: it still holds its allocation."""
    job_id = make_job("running")
    with tx("E1") as t:
        transition(t, job_id, "completed", "E1", "test: completed")
    return job_id


# ---- recover() ------------------------------------------------------------------------------------------------------

def test_recover_stops_first_then_fails_releases_and_requeues(db: TempDb, ports: Ports, json_log: Path):
    """Catches a release before the stop is confirmed (invariant 4: stop, confirm, release, requeue), a requeue before
    the release, and a lost worker's job ended by anyone but E4 or not requeued (FR-14)."""
    job = make_job("running")
    assert recover(job, REASON_LOST, 0) == "requeued"
    assert ports.ordered() == [("e1.stop", "running"), ("e3.release", "failed"), ("e2.requeue", "released")]
    assert job_history(job)[-3:] == [("running", "failed", "E4", REASON_LOST),
                                     ("failed", "released", "E3", "release committed"),
                                     ("released", "queued", "E2", "requeue 1 of 2")]
    assert job_state(job) == "queued" and retries_of(job) == 1
    [line] = logged(json_log, "recovered")
    assert (line["job_id"], line["outcome"], line["state"]) == (job, "requeued", "running")
    assert_invariants(settled=True)


def test_a_stop_not_confirmed_releases_nothing_requeues_nothing_and_alerts(db: TempDb, ports: Ports,
                                                                          recovery: Recovery, json_log: Path):
    """Catches a release or a requeue after a stop that was not confirmed (plan 10.6, invariant 4): the job's
    processes may still run on what it holds."""
    job = make_job("running")
    ports.e1.stop_error = StopNotConfirmed(f"job {job}: a sandbox is left")
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    assert recovery.kept() == {job: (REASON_LOST, 0)}
    assert ports.ordered() == [("e1.stop", "running")]
    assert job_state(job) == "running" and retries_of(job) == 0
    assert alerts(db, "stop_not_confirmed") == [{"type": "alert", "kind": "stop_not_confirmed", "job_id": job,
                                                 "detail": f"StopNotConfirmed: job {job}: a sandbox is left"}]
    assert [r["job_id"] for r in logged(json_log, "stop_not_confirmed")] == [job]
    assert logged(json_log, "recovered") == []
    assert_invariants()


def test_the_third_loss_ends_the_job_released(db: TempDb, ports: Ports, json_log: Path):
    """Catches a job requeued past FR-14's 2 retries, and a third loss that leaves it anywhere but released."""
    job = make_job("running")
    assert recover(job, REASON_LOST, 0) == "requeued"
    advance(job, "running")
    assert recover(job, REASON_LOST, 1) == "requeued"
    advance(job, "running")
    assert recover(job, REASON_LOST, 2) == "retries_used_up"
    assert job_state(job) == "released" and retries_of(job) == 2
    assert [r["job_id"] for r in logged(json_log, "retries_used_up")] == [job]
    assert_invariants(settled=True)


def test_an_allocated_job_is_cancelled_as_not_started_and_requeued(db: TempDb, ports: Ports):
    """Catches an allocated job moved to failed (no such transition, context section 9) or cancelled without D-04's
    reason, and one left unrequeued: it never ran, so it runs again."""
    job = make_job("allocated")
    assert recover(job, REASON_STUCK, 0) == "requeued"
    assert ("allocated", "cancelled", "E4", f"not started: {REASON_STUCK}") in job_history(job)
    assert ports.ordered() == [("e1.stop", "allocated"), ("e3.release", "cancelled"), ("e2.requeue", "released")]
    assert job_state(job) == "queued" and retries_of(job) == 1
    assert_invariants(settled=True)


def test_a_job_e1_completed_is_released_and_never_requeued(db: TempDb, ports: Ports):
    """Catches plan 10.6's lost flag deciding the requeue, not the job's history (decision 3): the pass's recover of a
    stuck job whose end E1 saved late would run the job again."""
    job = ended_holding()
    assert recover(job, REASON_STUCK, 0) == "released"
    assert ports.ordered() == [("e1.stop", "completed"), ("e3.release", "completed")]
    assert job_state(job) == "released" and retries_of(job) == 0
    assert_invariants(settled=True)


def test_a_released_job_whose_last_end_is_e4s_is_requeued(db: TempDb, ports: Ports):
    """Catches a recover that stopped between its release and its requeue leaving the job released for good: its
    last end is E4's, a lost worker's, so it runs again (decision 3). A released job holds nothing to release."""
    job = make_job("running")
    with tx("E4") as t:
        transition(t, job, "failed", "E4", REASON_LOST)
    e3.release(job)
    ports.calls.clear()
    assert recover(job, REASON_LOST, 0) == "requeued"
    assert ports.ordered() == [("e1.stop", "released"), ("e2.requeue", "released")]
    assert job_state(job) == "queued" and retries_of(job) == 1
    assert_invariants(settled=True)


def test_a_recover_from_a_read_older_than_a_requeue_does_nothing(db: TempDb, ports: Ports, json_log: Path):
    """Catches a recover without its retry_count guard: one decided from a read made before the job was requeued
    would stop the job's next attempt and spend one of its retries."""
    job = make_job("running")
    assert recover(job, REASON_LOST, 0) == "requeued"
    advance(job, "running")
    ports.calls.clear()
    assert recover(job, REASON_LOST, 0) == "requeued_since"
    assert ports.ordered() == []
    assert job_state(job) == "running" and retries_of(job) == 1
    assert [r["outcome"] for r in logged(json_log, "recovered")] == ["requeued", "requeued_since"]
    assert_invariants()


# ---- Recovery -------------------------------------------------------------------------------------------------------

def test_a_worker_the_sweep_marks_lost_is_recovered_with_its_jobs_retry_count(db: TempDb, ports: Ports,
                                                                              recovery: Recovery, liveness: Liveness):
    """Catches a sweep that hands recovery a retry_count it did not read with its mark: the guard would refuse the
    job's second loss, or let an old loss stop a newer attempt."""
    job, attempt = running_attempt()
    for retries in (0, 1):
        liveness.register_worker(attempt)
        age(db, attempt, 10.0)
        [worker] = liveness.mark_lost()
        assert (worker.attempt_id, worker.job_id, worker.retries) == (attempt, job, retries)
        assert recovery.on_lost(worker) is True
        assert recovery.wait_idle(10)
        assert job_state(job) == "queued" and retries_of(job) == retries + 1
        advance(job, "running")
        attempt = open_attempt(job, retries + 2)
    assert_invariants()


def test_one_job_submitted_twice_at_once_is_recovered_once(db: TempDb, ports: Ports, recovery: Recovery):
    """Catches the in-flight check off: two recovers of one job at once would both stop it, and the second would
    requeue it or fail. 2 submits at a Barrier, 100 runs."""
    with ThreadPoolExecutor(2) as threads:
        for _ in range(RACES):
            job = make_job("running")
            ports.calls.clear()
            barrier = threading.Barrier(2)

            def submit(job: int = job, barrier: threading.Barrier = barrier) -> bool:
                barrier.wait(10)
                return recovery.submit(job, REASON_LOST, 0)

            answers = [f.result(10) for f in [threads.submit(submit) for _ in range(2)]]
            assert recovery.wait_idle(10)
            assert True in answers
            assert [name for name, _ in ports.ordered()] == list(ORDERED)
            assert job_state(job) == "queued" and retries_of(job) == 1
            assert recovery.kept() == {}
    assert_invariants(settled=True)


def test_a_recover_that_raises_is_kept_and_done_at_the_next_pass(db: TempDb, ports: Ports, recovery: Recovery,
                                                                 liveness: Liveness, json_log: Path):
    """Catches a recover that raised and is dropped (decision 5): the job would stay failed with its allocation, or
    released and never requeued, until a restart."""
    job = make_job("running")
    ports.failures["e3.release"] = [psycopg.OperationalError("test: the release's connection dropped")]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    assert job_state(job) == "failed" and recovery.kept() == {job: (REASON_LOST, 0)}
    assert [r["job_id"] for r in logged(json_log, "recover_failed")] == [job]
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 1
    assert recovery.kept() == {} and not recovery.in_flight(job)
    assert_invariants(settled=True)


def test_a_kept_released_job_whose_stop_is_not_confirmed_once_is_requeued_at_a_later_pass(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches a kept recover dropped when its stop is not confirmed (E46-CR-1): a job E4 failed and released, whose
    requeue raised, is found by no pass query (released jobs are read only at startup), so it would wait, released
    with a retry left, for the next restart. Its stop not confirmed is alerted, and the job is queued at the first
    pass whose stop is."""
    job = make_job("running")
    ports.failures["e2.requeue"] = [psycopg.OperationalError("test: the requeue's connection dropped")]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    assert job_state(job) == "released" and recovery.kept() == {job: (REASON_LOST, 0)}
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {job}: the runner cannot list its sandboxes")]
    run = RecoveryPass(recovery, liveness)
    run.run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "released" and recovery.kept() == {job: (REASON_LOST, 0)}
    run.run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 1 and recovery.kept() == {}
    assert [a["job_id"] for a in alerts(db, "stop_not_confirmed")] == [job]
    assert [r["job_id"] for r in logged(json_log, "recover_failed")] == [job]
    assert_invariants(settled=True)


# ---- the pass -------------------------------------------------------------------------------------------------------

def test_the_pass_releases_a_leak_past_the_grace_and_leaves_one_within_it(db: TempDb, ports: Ports,
                                                                          recovery: Recovery, liveness: Liveness,
                                                                          json_log: Path):
    """Catches a pass that leaves an old leak holding its allocation for good (D-224), takes a fresh end whose release
    E1 is still running, or decides the requeue by its own reason (plan 10.6's lost flag): a leak whose end is E4's,
    left by a recover that stopped after its move, is a lost worker's and runs again (decision 3)."""
    old, new = ended_holding(), ended_holding()
    own = make_job("running")
    with tx("E4") as t:
        transition(t, own, "failed", "E4", REASON_LOST)
    for job in (old, own):
        age_job(db, job, PAST)
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    assert (job_state(old), job_state(new), job_state(own)) == ("released", "completed", "queued")
    assert retries_of(old) == 0 and retries_of(own) == 1
    assert alerts(db, "allocation_leak") == [{"type": "alert", "kind": "allocation_leak", "job_id": job}
                                             for job in sorted([old, own])]
    assert [r["job_id"] for r in logged(json_log, "allocation_leak")] == sorted([old, own])
    assert_invariants()


def test_the_pass_recovers_each_kind_of_stuck_job_and_leaves_alive_rows_to_the_sweep(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches a pass that misses one of D-224's stuck kinds (a worker never registered, D-223; a claim given back
    that E4 could not take, D-222; an allocation never dispatched, D-72; a lost worker whose recover stopped short),
    one that takes a worker whose row is alive (the sweep's: its beats may be in flight), or one that takes a job
    within the grace."""
    unregistered, _ = running_attempt()
    closed, closed_attempt = running_attempt()
    liveness.register_worker(closed_attempt)
    assert liveness.close_worker(closed_attempt)
    undispatched = make_job("allocated")
    lost, lost_attempt = running_attempt()
    liveness.register_worker(lost_attempt)
    alive, alive_attempt = running_attempt()
    liveness.register_worker(alive_attempt)
    fresh, _ = running_attempt()
    for attempt, status in ((closed_attempt, "closed"), (lost_attempt, "lost"), (alive_attempt, "alive")):
        age(db, attempt, PAST, status)
    for job in (unregistered, closed, undispatched, lost, alive):
        age_job(db, job, PAST)
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    states = {job: job_state(job) for job in (unregistered, closed, undispatched, lost, alive, fresh)}
    assert states == {unregistered: "queued", closed: "queued", undispatched: "queued", lost: "queued",
                      alive: "running", fresh: "running"}
    assert (row_of(db, closed_attempt) or ("none",))[0] == "lost"
    assert (row_of(db, alive_attempt) or ("none",))[0] == "alive"
    assert sorted(a["job_id"] for a in alerts(db, "job_stuck")) == sorted([unregistered, closed, undispatched, lost])
    assert sorted(r["job_id"] for r in logged(json_log, "job_stuck")) == sorted([unregistered, closed, undispatched,
                                                                                 lost])
    assert_invariants(settled=True)


def test_the_pass_alerts_each_job_once_while_it_stays_stuck(db: TempDb, ports: Ports, recovery: Recovery,
                                                            liveness: Liveness):
    """Catches job_stuck and allocation_leak raised at every pass, every 30 s, for a job that cannot be recovered."""
    stuck, _ = running_attempt()
    leak = ended_holding()
    for job in (stuck, leak):
        age_job(db, job, PAST)
    ports.e1.stop_error = StopNotConfirmed("test: a sandbox is left")
    run = RecoveryPass(recovery, liveness)
    for _ in range(3):
        run.run()
        assert recovery.wait_idle(10)
    assert [a["job_id"] for a in alerts(db, "job_stuck")] == [stuck]
    assert [a["job_id"] for a in alerts(db, "allocation_leak")] == [leak]
    assert (job_state(stuck), job_state(leak)) == ("running", "completed")
    assert_invariants()


def test_the_pass_leaves_a_job_whose_recover_is_in_flight(db: TempDb, ports: Ports, recovery: Recovery,
                                                          liveness: Liveness):
    """Catches a pass that ignores the recovers in flight: it would alert a job being recovered and start a second
    recover of it."""
    job, _ = running_attempt()
    age_job(db, job, PAST)
    ports.e1.gate = threading.Event()
    assert recovery.submit(job, REASON_LOST, 0)
    assert ports.e1.entered.wait(10)
    RecoveryPass(recovery, liveness).run()
    assert alerts(db, "job_stuck") == []
    ports.e1.gate.set()
    assert recovery.wait_idle(10)
    assert [name for name, _ in ports.ordered()] == list(ORDERED)
    assert job_state(job) == "queued"
    assert_invariants()


def test_taking_a_closed_row_against_reopen_worker_has_one_winner(db: TempDb, liveness: Liveness):
    """Catches a take without status = 'closed' (D-08): a give-back and the pass would both own the attempt's end.
    take_closed and reopen_worker at a Barrier, 100 runs."""
    _, attempt = running_attempt()
    liveness.register_worker(attempt)
    wins = {"take": 0, "reopen": 0}
    with ThreadPoolExecutor(2) as threads:
        for _ in range(RACES):
            age(db, attempt, 0.0, "closed")
            barrier = threading.Barrier(2)

            def take(barrier: threading.Barrier = barrier) -> bool:
                barrier.wait(10)
                return liveness.take_closed(attempt)

            def reopen(barrier: threading.Barrier = barrier) -> bool:
                barrier.wait(10)
                return liveness.reopen_worker(attempt)

            took, reopened = (f.result(10) for f in [threads.submit(take), threads.submit(reopen)])
            assert took != reopened
            assert (row_of(db, attempt) or ("none",))[0] == ("lost" if took else "alive")
            wins["take" if took else "reopen"] += 1
    assert sum(wins.values()) == RACES
    assert_invariants()


def test_start_runs_one_pass_at_a_time_on_the_executor_and_logs_a_failing_one_once(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches a pass run on the sweep's thread (its reads may wait 30 s for a connection, and the sweep must not
    block), two passes at once, and a failing pass logged every 30 s or never."""
    entered, let_go = threading.Event(), threading.Event()
    threads_seen: list[str] = []

    class Held(RecoveryPass):
        def run(self) -> None:
            threads_seen.append(threading.current_thread().name)
            entered.set()
            assert let_go.wait(10)
            raise RuntimeError("test: the pass failed")

    held = Held(recovery, liveness)
    assert held.start() is True
    assert entered.wait(10)
    assert held.start() is False
    let_go.set()
    assert recovery.wait_idle(10)
    assert held.start() is True
    assert recovery.wait_idle(10)
    assert len(threads_seen) == 2 and all(name.startswith("e4-recovery") for name in threads_seen)
    assert len(logged(json_log, "recovery_pass_failed")) == 1
    assert_invariants()


# ---- review pass 2: the pass's protections, its bookkeeping and its costs (E46-CR-2 to E46-CR-4) --------------------

class GivesBack(Liveness):
    """A Liveness whose take_closed meets E1's give-back first: reopen_worker runs just before the take, as when E1's
    last save try fails between the pass's read and its take (D-08)."""

    def __init__(self, pool: Pool) -> None:
        super().__init__(pool, FakeClock(), LOST_AFTER_S)
        self.given_back: list[int] = []

    def take_closed(self, attempt_id: int) -> bool:
        if self.reopen_worker(attempt_id):
            self.given_back.append(attempt_id)
        return super().take_closed(attempt_id)


def test_the_pass_leaves_a_job_whose_open_attempt_beat_within_the_grace(db: TempDb, ports: Ports,
                                                                       recovery: Recovery, liveness: Liveness):
    """Catches the grace measured from the job's last state change alone, and a stuck query that reads ended attempts
    (E46-CR-2): a requeued job, running on its second attempt for longer than the grace, whose worker E1 has just
    claimed (its row closed, its last beat recent), while attempt 1's lost row is old. Taking it would abandon E1's
    save of a healthy attempt and spend a retry."""
    job, first = running_attempt()
    liveness.register_worker(first)
    age(db, first, PAST, "lost")  # as the sweep marks it
    assert recover(job, REASON_LOST, 0) == "requeued"
    advance(job, "running")
    second = open_attempt(job, 2)
    liveness.register_worker(second)
    assert liveness.close_worker(second)
    age_job(db, job, PAST)
    ports.calls.clear()
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "running" and (row_of(db, second) or ("none",))[0] == "closed"
    assert alerts(db, "job_stuck") == [] and ports.ordered() == []
    assert_invariants()


def test_the_pass_leaves_a_closed_row_e1_gave_back_before_its_take(db: TempDb, ports: Ports, recovery: Recovery,
                                                                  lpool: Pool):
    """Catches a pass that ignores take_closed's answer (E46-CR-2, D-08): E1 gave its claim back between the pass's
    read and its take, so the row is alive again and the sweep's; the pass neither alerts nor recovers the job."""
    liveness = GivesBack(lpool)
    job, attempt = running_attempt()
    liveness.register_worker(attempt)
    assert liveness.close_worker(attempt)
    age(db, attempt, PAST, "closed")
    age_job(db, job, PAST)
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    assert liveness.given_back == [attempt]
    assert job_state(job) == "running" and (row_of(db, attempt) or ("none",))[0] == "alive"
    assert alerts(db, "job_stuck") == [] and ports.ordered() == []
    assert_invariants()


def test_a_job_stuck_again_after_its_recovery_is_alerted_again(db: TempDb, ports: Ports, recovery: Recovery,
                                                               liveness: Liveness):
    """Catches the pass's alerted set never pruned (E46-CR-3, D-157): it would grow with every job ever alerted, and a
    job stuck again after its requeue would never be alerted again."""
    job, _ = running_attempt()
    age_job(db, job, PAST)
    run = RecoveryPass(recovery, liveness)
    run.run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued"
    run.run()  # the job is not found, so its alert is forgotten
    assert recovery.wait_idle(10)
    advance(job, "running")
    open_attempt(job, 2)
    age_job(db, job, PAST)
    run.run()
    assert recovery.wait_idle(10)
    assert [a["job_id"] for a in alerts(db, "job_stuck")] == [job, job]
    assert job_state(job) == "queued" and retries_of(job) == 2
    assert_invariants(settled=True)


def test_a_recover_that_raises_the_same_way_again_is_logged_once(db: TempDb, ports: Ports, recovery: Recovery,
                                                                 liveness: Liveness, json_log: Path):
    """Catches recover_failed logged with its traceback at every try (E46-CR-3): a failure that lasts would log one a
    job every 30 s. A failure that changes is logged again."""
    job = make_job("running")
    dropped = psycopg.OperationalError("test: the release's connection dropped")
    ports.failures["e3.release"] = [dropped, dropped, psycopg.errors.QueryCanceled("test: the release was cancelled")]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    run = RecoveryPass(recovery, liveness)
    for _ in range(3):
        run.run()
        assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 1 and recovery.kept() == {}
    assert [r["job_id"] for r in logged(json_log, "recover_failed")] == [job, job]
    assert_invariants(settled=True)


def test_shutdown_waits_for_the_recover_in_flight_and_drops_the_one_not_started(db: TempDb, ports: Ports,
                                                                              json_log: Path):
    """Catches a shutdown that still runs recovers not yet started (E46-CR-3, the Step 3 ruling): the one not started
    is left as it is, for the next pass or the reconciliation at the next start, and nothing is taken after it."""
    before = set(threading.enumerate())
    recovery = Recovery(threads=1)
    first, second = make_job("running"), make_job("running")
    ports.e1.gate = threading.Event()
    assert recovery.submit(first, REASON_LOST, 0) and recovery.submit(second, REASON_LOST, 0)
    assert ports.e1.entered.wait(10)
    assert recovery.shutdown(0.2) is False
    assert recovery.submit(first + second, REASON_LOST, 0) is False
    assert [r["in_flight"] for r in logged(json_log, "recovery_shutdown_timeout")] == [[first, second]]
    ports.e1.gate.set()
    for thread in set(threading.enumerate()) - before:
        if thread.name.startswith("e4-recovery"):
            thread.join(10)
            assert not thread.is_alive()
    assert (job_state(first), job_state(second)) == ("queued", "running")
    assert [name for name, _ in ports.calls].count("e1.stop") == 1
    assert_invariants()


@dataclass
class Counted:
    """Each transaction recovery.py ran: its engine, and how many statements ran in it."""
    transactions: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])


class CountingTx:
    def __init__(self, t: Tx, statements: list[int]) -> None:
        self._t = t
        self._statements = statements

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._statements[0] += 1
        return self._t.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._t, name)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counted:
    made = Counted()
    real = recovery_module.tx

    @contextmanager
    def counting(engine: Engine, **kwargs: Any) -> Iterator[Any]:
        statements = [0]
        with real(engine, **kwargs) as t:
            yield CountingTx(t, statements)
        made.transactions.append((engine, statements[0]))

    monkeypatch.setattr(recovery_module, "tx", counting)
    return made


class Submits:
    """A stand-in for Recovery under the pass: it notes each submit and runs none, so only the pass's work counts."""

    def __init__(self) -> None:
        self.submitted: list[tuple[int, str]] = []

    def in_flight(self, job_id: int) -> bool:
        return False

    def submit(self, job_id: int, reason: str, retries: int) -> bool:
        self.submitted.append((job_id, reason))
        return True

    def retry_kept(self) -> int:
        return 0


class Takes(Liveness):
    """A Liveness noting each take of the pass."""

    def __init__(self, pool: Pool) -> None:
        super().__init__(pool, FakeClock(), LOST_AFTER_S)
        self.takes: list[int] = []

    def take_closed(self, attempt_id: int) -> bool:
        self.takes.append(attempt_id)
        return super().take_closed(attempt_id)


def test_a_pass_reads_once_however_many_jobs_it_finds_and_a_recover_runs_two_e4_transactions(
        db: TempDb, ports: Ports, lpool: Pool, counted: Counted):
    """Counts the expensive operations (D-156, E46-CR-4): a pass reads in one transaction of 2 statements however many
    jobs it finds, takes each closed row once and submits each job once, so it runs no query a job; a recover runs 2
    E4 transactions (its retry_count read and its end) beside one stop, one release and one requeue."""
    liveness = Takes(lpool)
    stuck = [running_attempt() for _ in range(3)]
    _, closed = stuck[0]
    liveness.register_worker(closed)
    assert liveness.close_worker(closed)
    age(db, closed, PAST, "closed")
    leaks = [ended_holding() for _ in range(2)]
    for job in [job for job, _ in stuck] + leaks:
        age_job(db, job, PAST)
    submits = Submits()
    RecoveryPass(cast(Recovery, submits), liveness).run()
    assert counted.transactions == [("E4", 2)]
    assert liveness.takes == [closed]
    assert sorted(submits.submitted) == sorted([(job, REASON_STUCK) for job, _ in stuck] +
                                               [(job, REASON_LEAK) for job in leaks])
    counted.transactions.clear()
    assert recover(stuck[1][0], REASON_STUCK, 0) == "requeued"
    assert [engine for engine, _ in counted.transactions] == ["E4", "E4"]
    assert [name for name, _ in ports.ordered()] == list(ORDERED)
    assert_invariants()


# ---- review pass 5: what a failing recover or pass logs, and alerts the hub refuses (E46-SF-1, E46-SF-3) ------------

def test_a_failure_that_comes_back_after_an_unconfirmed_stop_is_logged_again(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches an unconfirmed stop that leaves the job's last failure in place (E46-SF-1): a recover that raised, then
    met an unconfirmed stop, then raises the same way at every pass would never be logged again, and the log would
    read as if the unconfirmed stop were the last problem."""
    job = make_job("running")
    dropped = psycopg.OperationalError("test: the release's connection dropped")
    ports.failures["e3.release"] = [dropped]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {job}: a sandbox is left")]
    ports.failures["e3.release"] = [dropped]
    run = RecoveryPass(recovery, liveness)
    for _ in range(3):  # the stop not confirmed; the release dropped again; then done
        run.run()
        assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 1 and recovery.kept() == {}
    assert [r["job_id"] for r in logged(json_log, "recover_failed")] == [job, job]
    assert [a["job_id"] for a in alerts(db, "stop_not_confirmed")] == [job]
    assert_invariants(settled=True)


def test_a_pass_that_fails_again_after_one_that_passed_is_logged_again(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches the pass's last failure kept after a pass that succeeded (E46-SF-3): a pass that fails, passes, then
    fails the same way would not be logged the second time."""
    outcomes: list[Exception | None] = [RuntimeError("test: the pass failed"), None,
                                        RuntimeError("test: the pass failed")]

    class Flaky(RecoveryPass):
        def run(self) -> None:
            error = outcomes.pop(0)
            if error is not None:
                raise error

    flaky = Flaky(recovery, liveness)
    for _ in range(3):
        assert flaky.start() is True
        assert recovery.wait_idle(10)
    assert outcomes == []
    assert len(logged(json_log, "recovery_pass_failed")) == 2
    assert_invariants()


def test_a_job_whose_kept_recover_succeeded_is_logged_again_when_its_next_loss_fails_the_same_way(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches a job's last failure kept after its recover succeeded (E46-SF-3, D-157): the entry would outlive the
    job's recovery, and the job's next loss, failing the same way, would not be logged."""
    job = make_job("running")
    dropped = psycopg.OperationalError("test: the release's connection dropped")
    ports.failures["e3.release"] = [dropped]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    run = RecoveryPass(recovery, liveness)
    run.run()  # the kept recover, done
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 1 and recovery.kept() == {}
    advance(job, "running")
    ports.failures["e3.release"] = [dropped]
    assert recovery.submit(job, REASON_LOST, 1)
    assert recovery.wait_idle(10)
    assert [r["job_id"] for r in logged(json_log, "recover_failed")] == [job, job]
    run.run()
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and retries_of(job) == 2 and recovery.kept() == {}
    assert_invariants(settled=True)


def test_alerts_the_hub_refuses_are_logged_and_recovery_goes_on(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path,
        monkeypatch: pytest.MonkeyPatch):
    """Catches _alert unguarded (E46-SF-3): a publish that raises would end a recover before its outcome, and abort the
    pass right after marking the job alerted, so that job's alert would be lost and the jobs after it left to later
    passes. Each refused alert is logged (alert_failed), the ERROR line before it stands, and the work goes on."""
    recorded = db.stubs.hub.publish

    def refuse(event: dict[str, Any]) -> None:
        if event.get("type") == "alert":
            raise RuntimeError("test: the hub refused the alert")
        recorded(event)

    monkeypatch.setattr(db.stubs.hub, "publish", refuse)
    refused = make_job("running")
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {refused}: a sandbox is left")]
    assert recovery.submit(refused, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    first, _ = running_attempt()
    second, _ = running_attempt()
    for job in (first, second):
        age_job(db, job, PAST)
    RecoveryPass(recovery, liveness).run()
    assert recovery.wait_idle(10)
    assert {job: job_state(job) for job in (first, second)} == {first: "queued", second: "queued"}
    assert [(r["kind"], r["job_id"]) for r in logged(json_log, "alert_failed")] == [
        ("stop_not_confirmed", refused), ("job_stuck", first), ("job_stuck", second)]
    assert [r["job_id"] for r in logged(json_log, "job_stuck")] == [first, second]
    assert_invariants(settled=True)


# ---- the owner's answers of 2026-12-05: a job's alerts while its recover keeps failing --------------------------------

def test_a_sandbox_that_never_stops_is_alerted_and_logged_once_over_several_passes(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches stop_not_confirmed alerted, or logged, at every try: the pass tries a kept recover every 30 s, so one
    sandbox that never stops would raise about 120 alerts an hour. The tries go on, with nothing released or
    requeued, and the job stays kept."""
    job = make_job("running")
    ports.e1.stop_error = StopNotConfirmed(f"test: job {job}: a sandbox is left")
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    run = RecoveryPass(recovery, liveness)
    for _ in range(3):
        run.run()
        assert recovery.wait_idle(10)
    assert ports.ordered() == [("e1.stop", "running")] * 4
    assert job_state(job) == "running" and recovery.kept() == {job: (REASON_LOST, 0)}
    assert alerts(db, "stop_not_confirmed") == [{"type": "alert", "kind": "stop_not_confirmed", "job_id": job,
                                                 "detail": f"StopNotConfirmed: test: job {job}: a sandbox is left"}]
    assert [r["job_id"] for r in logged(json_log, "stop_not_confirmed")] == [job]
    assert_invariants()


def test_a_job_whose_stop_fails_again_after_its_recovery_is_alerted_again(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path):
    """Catches a job's stop_not_confirmed mark kept after its recover finished (D-157): the mark would outlive the
    job's recovery, and the job's next loss whose stop is not confirmed would not be alerted."""
    job = make_job("running")
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {job}: a sandbox is left")]
    assert recovery.submit(job, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    RecoveryPass(recovery, liveness).run()  # the stop confirmed this time: the job requeued
    assert recovery.wait_idle(10)
    assert job_state(job) == "queued" and recovery.kept() == {}
    advance(job, "running")
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {job}: a sandbox is left")]
    assert recovery.submit(job, REASON_LOST, 1)
    assert recovery.wait_idle(10)
    assert [a["job_id"] for a in alerts(db, "stop_not_confirmed")] == [job, job]
    assert [r["job_id"] for r in logged(json_log, "stop_not_confirmed")] == [job, job]
    assert_invariants()


@contextmanager
def clocked(clock: FakeClock) -> Iterator[Recovery]:
    """A Recovery on the test's clock, shut down at the end."""
    made = Recovery(clock=clock)
    try:
        yield made
    finally:
        assert made.shutdown(10)


def test_a_recover_that_keeps_raising_is_alerted_once_after_60_s(db: TempDb, ports: Ports, liveness: Liveness,
                                                                 json_log: Path):
    """Catches recover_failing never raised, raised before 60 s, or raised at every try after them: a recover that
    raises at every pass (here a requeue that always fails, after the release) is retried in silence, and its
    released job is in no pass query, so no other alert ever names it. The ERROR line of the failure stays once per
    change."""
    clock = FakeClock()
    dropped = psycopg.OperationalError("test: the requeue's connection dropped")
    with clocked(clock) as recovery:
        job = make_job("running")
        ports.failures["e2.requeue"] = [dropped] * 4  # at 0, 30, 60 and 90 s; done at 120 s
        assert recovery.submit(job, REASON_LOST, 0)
        assert recovery.wait_idle(10)
        run = RecoveryPass(recovery, liveness)
        seen = [len(alerts(db, "recover_failing"))]
        for _ in range(4):
            clock.advance(PASS_S)
            run.run()
            assert recovery.wait_idle(10)
            seen.append(len(alerts(db, "recover_failing")))
        assert seen == [0, 0, 1, 1, 1]
        assert alerts(db, "recover_failing") == [{"type": "alert", "kind": "recover_failing", "job_id": job,
                                                  "detail": f"OperationalError: {dropped}"}]
        assert [(r["job_id"], r["failing_s"]) for r in logged(json_log, "recover_failing")] == [(job, 60.0)]
        failed = logged(json_log, "recover_failed")
        assert [r["job_id"] for r in failed] == [job] and "e2.requeue(job_id)" in failed[0]["traceback"]
        assert job_state(job) == "queued" and retries_of(job) == 1 and recovery.kept() == {}
    assert_invariants(settled=True)


def test_a_job_whose_recover_fails_again_after_its_recovery_waits_60_s_again_for_its_alert(
        db: TempDb, ports: Ports, liveness: Liveness):
    """Catches a job's first failing time or recover_failing mark kept after its recover finished (D-157): the job's
    next loss would be alerted at its first raise, or never."""
    clock = FakeClock()
    dropped = psycopg.OperationalError("test: the requeue's connection dropped")
    with clocked(clock) as recovery:
        job = make_job("running")
        ports.failures["e2.requeue"] = [dropped] * 3  # at 0, 30 and 60 s (alerted); done at 90 s
        assert recovery.submit(job, REASON_LOST, 0)
        assert recovery.wait_idle(10)
        run = RecoveryPass(recovery, liveness)
        for _ in range(3):
            clock.advance(PASS_S)
            run.run()
            assert recovery.wait_idle(10)
        assert job_state(job) == "queued" and recovery.kept() == {}
        assert len(alerts(db, "recover_failing")) == 1
        advance(job, "running")
        ports.failures["e2.requeue"] = [dropped] * 3  # its next loss: at 120, 150 and 180 s; done at 210 s
        clock.advance(PASS_S)
        assert recovery.submit(job, REASON_LOST, 1)
        assert recovery.wait_idle(10)
        seen = [len(alerts(db, "recover_failing"))]
        for _ in range(3):
            clock.advance(PASS_S)
            run.run()
            assert recovery.wait_idle(10)
            seen.append(len(alerts(db, "recover_failing")))
        assert seen == [1, 1, 2, 2]
        assert job_state(job) == "queued" and retries_of(job) == 2 and recovery.kept() == {}
    assert_invariants(settled=True)


# ---- what C-1c's watchdog reads -------------------------------------------------------------------------------------

def test_a_pass_counts_once_it_has_ended_and_failures_count_in_a_row(db: TempDb, ports: Ports, liveness: Liveness):
    """Catches a pass that counts when it is handed over (planted bug 3): one that hangs would look well for ever. A pass
    that failed has ended too, and failed_passes() counts them in a row, which a good one ends."""
    clock = FakeClock()
    entered, let_go = threading.Event(), threading.Event()
    outcomes: list[Exception | None] = [None, RuntimeError("test"), RuntimeError("test"), None, RuntimeError("test")]

    class Held(RecoveryPass):
        def run(self) -> None:
            entered.set()
            assert let_go.wait(10)
            error = outcomes.pop(0)
            if error is not None:
                raise error

    with clocked(clock) as recovery:
        held = Held(recovery, liveness)
        assert held.start() and entered.wait(10)
        clock.advance(5.0)
        assert recovery.pass_ran_at() is None
        let_go.set()
        assert recovery.wait_idle(10)
        seen = [(recovery.pass_ran_at(), recovery.failed_passes())]
        for _ in range(4):
            clock.advance(PASS_S)
            assert held.start() and recovery.wait_idle(10)
            seen.append((recovery.pass_ran_at(), recovery.failed_passes()))
        assert seen == [(5.0, 0), (35.0, 1), (65.0, 2), (95.0, 0), (125.0, 1)]
    assert_invariants()


def test_the_longest_recover_counts_from_when_it_began(db: TempDb, ports: Ports):
    """Catches a recover that hangs unseen while its job keeps its CPU and memory (the incident-thinker's sixth finding),
    and one that only waited for a thread shown as stuck: the time counts from when it began, not from when it was handed
    over, and its entry goes with it (D-157). closed says that recovery takes nothing any more."""
    clock = FakeClock()
    first_gate, second_gate = threading.Event(), threading.Event()
    recovery = Recovery(threads=1, clock=clock)
    first, second = make_job("running"), make_job("running")
    try:
        assert recovery.longest_recover() is None and not recovery.closed
        ports.e1.gate = first_gate
        assert recovery.submit(first, REASON_LOST, 0) and ports.e1.entered.wait(10)
        ports.e1.entered.clear()
        ports.e1.gate = second_gate
        assert recovery.submit(second, REASON_LOST, 0)
        clock.advance(30.0)
        assert recovery.longest_recover() == (first, 0.0)
        first_gate.set()
        assert ports.e1.entered.wait(10)
        clock.advance(7.0)
        assert recovery.longest_recover() == (second, 30.0)
    finally:
        first_gate.set()
        second_gate.set()
        assert recovery.shutdown(10)
    assert recovery.longest_recover() is None and recovery.closed
    assert_invariants(settled=True)


# ---- the end of a job's alert (slice C-1c) --------------------------------------------------------------------------

def test_a_recover_that_returns_ends_the_alerts_of_its_job(db: TempDb, ports: Ports, liveness: Liveness):
    """Catches an alert that says for ever that a program could not be stopped, or that a lost job cannot be put back,
    though its recover has returned since; and an end said while the recover still fails. The end is said for
    stop_not_confirmed also when Recovery itself never raised it: E1's supervisor raises it too."""
    clock = FakeClock()
    kinds = ("stop_not_confirmed", "recover_failing")
    with clocked(clock) as recovery:
        job, other = make_job("running"), make_job("running")
        ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {job}: a sandbox is left")]
        ports.failures["e2.requeue"] = [psycopg.OperationalError("test: the connection dropped")] * 3
        assert recovery.submit(job, REASON_LOST, 0)
        assert recovery.wait_idle(10)
        run = RecoveryPass(recovery, liveness)
        for _ in range(3):  # its requeue fails at 30, 60 and 90 s, the last 60 s after the first
            clock.advance(PASS_S)
            run.run()
            assert recovery.wait_idle(10)
        assert alerts_and_ends(db, *kinds) == [("alert", "stop_not_confirmed", job), ("alert", "recover_failing", job)]
        clock.advance(PASS_S)
        run.run()
        assert recovery.wait_idle(10)
        assert job_state(job) == "queued"
        assert sorted(alerts_and_ends(db, *kinds)[2:]) == [("alert_over", "recover_failing", job),
                                                           ("alert_over", "stop_not_confirmed", job)]
        assert recovery.submit(other, REASON_LOST, 0)
        assert recovery.wait_idle(10)
        assert ("alert_over", "stop_not_confirmed", other) in alerts_and_ends(db, *kinds)
    assert_invariants(settled=True)


def test_a_recover_that_does_nothing_ends_only_recoverys_own_alert(db: TempDb, ports: Ports, recovery: Recovery):
    """C-1c's code review, pass 2, finding 8. Catches "over" said of a program that may still run: the job was requeued
    since, its new attempt could not be stopped, and E1 said so; a recover from before stops nothing."""
    job = make_job("running")
    assert recover(job, REASON_LOST, 0) == "requeued"
    advance(job, "running")
    ports.calls.clear()
    assert recovery.submit(job, REASON_LOST, 0) and recovery.wait_idle(10)
    assert ports.ordered() == []
    assert alerts_and_ends(db, "stop_not_confirmed") == []
    assert_invariants()


def test_a_stop_that_was_confirmed_ends_the_alert_although_the_requeues_answer_was_lost(
        db: TempDb, ports: Ports, recovery: Recovery, monkeypatch: pytest.MonkeyPatch):
    """The silent failure review, pass 2, finding 3. Catches E1's alert that holds until a restart: the recover stopped the
    program and requeued the job, but the COMMIT's answer was lost, so its next try finds the job requeued since."""
    job = make_job("running")
    requeue = engines().e2.requeue

    def lost(job_id: int) -> bool:
        requeue(job_id)
        raise psycopg.OperationalError("test: the answer was lost")

    monkeypatch.setattr(engines().e2, "requeue", lost)
    assert recovery.submit(job, REASON_LOST, 0) and recovery.wait_idle(10)
    assert (job_state(job), retries_of(job)) == ("queued", 1)
    assert alerts_and_ends(db, "stop_not_confirmed") == []
    assert recovery.retry_kept() == 1 and recovery.wait_idle(10)
    assert recovery.kept() == {}
    assert alerts_and_ends(db, "stop_not_confirmed") == [("alert_over", "stop_not_confirmed", job)]
    assert_invariants(settled=True)


def test_a_job_whose_recover_is_kept_is_still_stuck(db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness):
    """The silent failure review, pass 2, finding 4. Catches "over" said of a job that still holds its CPU and memory: the
    recover ended it, so the pass finds it no more, but its release fails."""
    job, _ = running_attempt()
    age_job(db, job, PAST)
    ports.failures["e3.release"] = [psycopg.OperationalError("test: the connection dropped")] * 2
    run = RecoveryPass(recovery, liveness)
    for _ in range(2):
        run.run()
        assert recovery.wait_idle(10)
    assert job_state(job) == "failed" and job in recovery.kept()
    assert alerts_and_ends(db, "job_stuck") == [("alert", "job_stuck", job)]
    for _ in range(2):  # the first settles it, the second finds nothing left
        run.run()
        assert recovery.wait_idle(10)
    assert alerts_and_ends(db, "job_stuck") == [("alert", "job_stuck", job), ("alert_over", "job_stuck", job)]
    assert_invariants(settled=True)


def test_a_pass_that_no_longer_finds_a_job_ends_its_alert(db: TempDb, ports: Ports, recovery: Recovery,
                                                          liveness: Liveness):
    """Catches allocation_leak and job_stuck that hold for ever once the pass has settled the job, one that ends while
    the pass still finds the job, and an end said again at every pass."""
    stuck, _ = running_attempt()
    leak = ended_holding()
    for job in (stuck, leak):
        age_job(db, job, PAST)
    raised = [("alert", "allocation_leak", leak), ("alert", "job_stuck", stuck)]
    ports.failures["e1.stop"] = [StopNotConfirmed("test: a sandbox is left")] * 2
    run = RecoveryPass(recovery, liveness)
    run.run()
    assert recovery.wait_idle(10)
    run.run()  # still found, and recovered this time
    assert recovery.wait_idle(10)
    assert (job_state(stuck), job_state(leak)) == ("queued", "released")
    assert alerts_and_ends(db, "allocation_leak", "job_stuck") == raised
    for _ in range(2):
        run.run()
        assert recovery.wait_idle(10)
    assert alerts_and_ends(db, "allocation_leak", "job_stuck") == [
        *raised, ("alert_over", "allocation_leak", leak), ("alert_over", "job_stuck", stuck)]
    assert_invariants(settled=True)


def test_ends_the_hub_refuses_are_logged_and_recovery_goes_on(
        db: TempDb, ports: Ports, recovery: Recovery, liveness: Liveness, json_log: Path,
        monkeypatch: pytest.MonkeyPatch):
    """Catches an end published unguarded: a board that raises would make a recover that did all its work count as
    failed and run again, and end the pass before it tries the kept recovers."""
    def refuse(event: dict[str, Any]) -> None:
        if event.get("type") == "alert_over":
            raise RuntimeError("test: the board raised")

    leak, kept = ended_holding(), make_job("running")
    age_job(db, leak, PAST)
    monkeypatch.setattr(db.stubs.hub, "publish", refuse)
    run = RecoveryPass(recovery, liveness)
    run.run()
    assert recovery.wait_idle(10)
    assert job_state(leak) == "released" and recovery.kept() == {}
    ports.failures["e1.stop"] = [StopNotConfirmed(f"test: job {kept}: a sandbox is left")]
    assert recovery.submit(kept, REASON_LOST, 0)
    assert recovery.wait_idle(10)
    run.run()  # the leak's end is refused, and the kept recover still runs
    assert recovery.wait_idle(10)
    assert job_state(kept) == "queued" and recovery.kept() == {}
    assert ("allocation_leak", leak) in [(r["kind"], r["job_id"]) for r in logged(json_log, "alert_failed")]
    assert logged(json_log, "recover_failed") == [] and logged(json_log, "recovery_pass_failed") == []
    assert_invariants(settled=True)
