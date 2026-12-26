"""E4-5's sweep (plan 10.5, PRODUCT_SPEC section 20, decision 2, D-224): one thread ticks every sweep_s on the Clock
and marks silent workers lost; a tick that starts more than lost_after_s / 2 late, or fails, starts a quiet period of
lost_after_s; more than 3 losses within 10 s raise one workers_lost alert a window; the 30 s pass runs once the
sweep has run grace_s without a stall.

A FakeClock drives the thread: each step advances it and waits until the sweep waits again. Each docstring names
the bug the test catches.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from app.common.clock import FakeClock
from app.common.db import Tx
from app.common.types import Failing as FailingTurn
from app.config import Config
from app.e4_monitoring.liveness import ClockJumped, Liveness, LivenessSweep, Lost, open_liveness_pool
from tests.e4.workers import Pool, age, row_of, running_attempt
from tests.helpers import TempDb, assert_invariants, logged


@pytest.fixture
def lpool(db: TempDb) -> Iterator[Pool]:
    pool = open_liveness_pool(db.app_url)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@contextmanager
def sweeping(liveness: Liveness, clock: FakeClock, cfg: Config, *, grace_s: float = 180.0,
             on_pass: Callable[[], object] | None = None) -> Iterator[tuple[LivenessSweep, list[Lost], list[float]]]:
    """A sweep on the test's clock, its first tick due 1 s from now, waiting; stopped at the end."""
    lost: list[Lost] = []
    passes: list[float] = []
    sweep = LivenessSweep(liveness, clock, cfg, on_lost=lost.append,
                          on_pass=on_pass or (lambda: passes.append(clock.monotonic())), grace_s=grace_s,
                          first_tick=clock.monotonic() + 1.0)
    sweep.start()
    try:
        clock.wait_for_waiters(1)
        yield sweep, lost, passes
    finally:
        assert sweep.stop(10)


def step(clock: FakeClock, seconds: float = 1.0) -> None:
    """Move the clock, then wait until the sweep has ticked and waits again."""
    clock.advance(seconds)
    clock.wait_for_waiters(1)


def silent_worker(db: TempDb, liveness: Liveness) -> tuple[int, int]:
    """A running job's worker whose last beat is a minute old; returns (job_id, attempt_id)."""
    job, attempt = running_attempt()
    liveness.register_worker(attempt)
    age(db, attempt, 60.0)
    return job, attempt


def marked(lost: list[Lost]) -> list[tuple[int, int]]:
    return [(w.attempt_id, w.job_id) for w in lost]


def dropped() -> Exception:
    return psycopg.OperationalError("test: the sweep's statement failed")


class Failing(Liveness):
    """A Liveness whose next `fails` sweeps fail as a dropped connection does, or with the error that error makes."""

    def __init__(self, pool: Pool, clock: FakeClock, lost_after_s: float, fails: int,
                 error: Callable[[], Exception] = dropped) -> None:
        super().__init__(pool, clock, lost_after_s)
        self.fails = fails
        self.error = error

    def mark_lost(self) -> list[Lost]:
        if self.fails > 0:
            self.fails -= 1
            raise self.error()
        return super().mark_lost()


def test_a_late_tick_marks_nobody_for_6_s_then_marks(db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config,
                                                      json_log: Path):
    """Catches the stall guard off (section 20, decision 2): after the server stalled, live workers whose beats could
    not be recorded look silent, and the first tick would mark them all lost."""
    liveness = Liveness(lpool, clock, cfg.lost_after_s)
    job, attempt = silent_worker(db, liveness)
    with sweeping(liveness, clock, cfg) as (_, lost, _):
        step(clock, 4.5)  # the tick due at 1.0 starts at 4.5: 3.5 s late
        for _ in range(5):  # 5.5 to 9.5
            step(clock)
        assert lost == []
        step(clock)  # 10.5: lost_after_s after the stall
        assert marked(lost) == [(attempt, job)]
    assert [(r["reason"], r["late_s"]) for r in logged(json_log, "sweep_stalled")] == [("late", 3.5)]
    assert_invariants()


def test_a_tick_3_s_late_is_no_stall(db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config):
    """Catches decision 2's threshold misread as half of sweep_s (0.5 s): every hiccup of a second would add 6 s to
    a detection and break FR-12's 6 to 7 s. Late by exactly lost_after_s / 2 is no stall."""
    liveness = Liveness(lpool, clock, cfg.lost_after_s)
    job, attempt = silent_worker(db, liveness)
    with sweeping(liveness, clock, cfg) as (_, lost, _):
        step(clock, 4.0)  # due at 1.0, started at 4.0
        assert marked(lost) == [(attempt, job)]
    assert_invariants()


def test_a_failed_tick_marks_nobody_for_6_s_logs_once_and_the_thread_goes_on(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path):
    """Catches a failed tick that ends the thread (nobody would be marked lost again), one logged at every tick, and
    one that does not start a quiet period: the database that failed the sweep failed the beats too. Two ticks fail,
    the second as the first's quiet period ends, so a failure logged again unchanged fails the test (E45-CR-1)."""
    liveness = Failing(lpool, clock, cfg.lost_after_s, fails=2)
    job, attempt = silent_worker(db, liveness)
    with sweeping(liveness, clock, cfg) as (sweep, lost, _):
        step(clock)  # 1.0: fails
        for _ in range(5):  # 2.0 to 6.0
            step(clock)
        assert lost == [] and sweep.is_alive()
        step(clock)  # 7.0: fails again
        assert lost == [] and liveness.fails == 0
        for _ in range(5):  # 8.0 to 12.0
            step(clock)
        assert lost == [] and sweep.is_alive()
        step(clock)  # 13.0
        assert marked(lost) == [(attempt, job)]
    assert len(logged(json_log, "sweep_tick_failed")) == 1
    assert [r["failed_ticks"] for r in logged(json_log, "sweep_tick_recovered")] == [2]
    assert [r["reason"] for r in logged(json_log, "sweep_stalled")] == ["failed"]
    assert_invariants()


def test_an_on_lost_that_raises_is_logged_once_and_the_sweep_goes_on_marking(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path):
    """Catches a raise from on_lost (recovery's submit) that ends the thread, so nobody would be marked lost again,
    and one logged at every worker (E45-CR-1). The row is lost either way, and the pass takes its job (D-224)."""
    liveness = Liveness(lpool, clock, cfg.lost_after_s)
    handed: list[Lost] = []

    def on_lost(worker: Lost) -> None:
        handed.append(worker)
        raise RuntimeError("test: recovery refused the worker")

    first_job, first = silent_worker(db, liveness)
    sweep = LivenessSweep(liveness, clock, cfg, on_lost=on_lost, on_pass=lambda: None, grace_s=180.0,
                          first_tick=clock.monotonic() + 1.0)
    sweep.start()
    try:
        clock.wait_for_waiters(1)
        step(clock)  # 1.0: the first is marked, and on_lost raises
        second_job, second = silent_worker(db, liveness)
        step(clock)  # 2.0: the second is marked, and on_lost raises the same way
        assert sweep.is_alive()
    finally:
        assert sweep.stop(10)
    assert marked(handed) == [(first, first_job), (second, second_job)]
    assert [(r["attempt_id"], r["job_id"]) for r in logged(json_log, "sweep_hand_failed")] == [(first, first_job)]
    assert_invariants()


class Ticks(Liveness):
    """A Liveness noting the clock's time at each sweep."""

    def __init__(self, pool: Pool, clock: FakeClock, lost_after_s: float) -> None:
        super().__init__(pool, clock, lost_after_s)
        self.clock = clock
        self.at: list[float] = []

    def mark_lost(self) -> list[Lost]:
        self.at.append(self.clock.monotonic())
        return super().mark_lost()


def test_a_tick_that_starts_late_is_followed_by_one_on_its_due_time(db: TempDb, lpool: Pool, clock: FakeClock,
                                                                    cfg: Config):
    """Catches ticks that drift (E45-CR-2): each is due a period after the last was due, so after a tick that starts
    0.5 s late (a slow statement before it) the next runs on time, not a period after the late one. A sweep that
    re-armed from each tick's start would find a worker that died meanwhile up to a period later."""
    liveness = Ticks(lpool, clock, cfg.lost_after_s)
    with sweeping(liveness, clock, cfg):
        step(clock, 1.5)  # the tick due at 1.0 starts at 1.5
        step(clock, 0.5)  # 2.0
        step(clock, 1.0)  # 3.0
    assert liveness.at == [1.5, 2.0, 3.0]
    assert_invariants()


def test_more_than_3_losses_within_10_s_raise_one_alert_a_window(db: TempDb, lpool: Pool, clock: FakeClock,
                                                                 cfg: Config, json_log: Path):
    """Catches the workers_lost alert off (section 20), raised at 3 losses, or raised again within its window."""
    liveness = Liveness(lpool, clock, cfg.lost_after_s)

    def alerts() -> list[dict[str, Any]]:
        return [e for e in db.stubs.hub.events if e.get("kind") == "workers_lost"]

    with sweeping(liveness, clock, cfg) as (_, lost, _):
        for _ in range(3):
            silent_worker(db, liveness)
        step(clock)  # 1.0: 3 lost
        assert len(lost) == 3 and alerts() == []
        silent_worker(db, liveness)
        step(clock)  # 2.0: the fourth within 10 s
        assert len(lost) == 4 and len(alerts()) == 1
        for _ in range(4):
            silent_worker(db, liveness)
        step(clock)  # 3.0: 8 within 10 s, the same window
        assert len(lost) == 8 and len(alerts()) == 1
        for _ in range(10):  # 4.0 to 13.0
            step(clock)
        for _ in range(4):
            silent_worker(db, liveness)
        step(clock)  # 14.0: 4 within the last 10 s, 12 s after the alert
        assert len(lost) == 12 and len(alerts()) == 2
    assert alerts()[0] == {"type": "alert", "kind": "workers_lost", "job_id": None,
                           "detail": "4 workers lost within 10 s"}
    assert len(logged(json_log, "workers_lost")) == 2
    assert_invariants()


def test_stop_ends_the_sweep_while_it_waits(db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config):
    """Catches stop() that leaves the thread waiting for its next tick, or answers True for a thread still alive."""
    sweep = LivenessSweep(Liveness(lpool, clock, cfg.lost_after_s), clock, cfg, on_lost=lambda _: None,
                          on_pass=lambda: None, grace_s=180.0)
    sweep.start()
    clock.wait_for_waiters(1)
    assert sweep.stop(5) is True
    assert not sweep.is_alive()
    assert_invariants()


def test_the_pass_runs_once_grace_s_passed_without_a_stall_then_every_30_s(db: TempDb, lpool: Pool,
                                                                         clock: FakeClock, cfg: Config):
    """Catches the pass run before the sweep has watched grace_s without a stall (decision 5: a database outage
    could turn a slow save into a takeover), or not every 30 s (D-224)."""
    with sweeping(Liveness(lpool, clock, cfg.lost_after_s), clock, cfg, grace_s=5.0) as (_, _, passes):
        for _ in range(4):  # 1.0 to 4.0
            step(clock)
        assert passes == []
        step(clock)  # 5.0
        assert passes == [5.0]
        for _ in range(30):  # 6.0 to 35.0
            step(clock)
        assert passes == [5.0, 35.0]
    assert_invariants()


def test_a_stall_starts_the_grace_of_the_pass_again(db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config):
    """Catches a pass whose grace runs from the sweep's start whatever happened since: right after a stall, a slow
    save would look stuck."""
    with sweeping(Liveness(lpool, clock, cfg.lost_after_s), clock, cfg, grace_s=5.0) as (_, _, passes):
        step(clock, 4.5)  # a stall at 4.5
        for _ in range(4):  # 5.5 to 8.5
            step(clock)
        assert passes == []
        step(clock)  # 9.5: 5 s without a stall
        assert passes == [9.5]
    assert_invariants()


def test_a_pass_that_raises_is_logged_once_and_the_sweep_goes_on(db: TempDb, lpool: Pool, clock: FakeClock,
                                                                 cfg: Config, json_log: Path):
    """Catches a failing pass that ends the sweep's thread, or one logged at every pass."""
    liveness = Liveness(lpool, clock, cfg.lost_after_s)
    calls: list[float] = []

    def failing_pass() -> None:
        calls.append(clock.monotonic())
        raise RuntimeError("test: the pass failed")

    with sweeping(liveness, clock, cfg, grace_s=1.0, on_pass=failing_pass) as (sweep, lost, _):
        for _ in range(31):  # 1.0 to 31.0
            step(clock)
        assert calls == [1.0, 31.0] and sweep.is_alive()
        job, attempt = silent_worker(db, liveness)
        step(clock)  # 32.0
        assert marked(lost) == [(attempt, job)]
    assert len(logged(json_log, "sweep_pass_failed")) == 1
    assert_invariants()


def test_a_tick_that_meets_a_bug_is_a_failed_tick_and_the_thread_goes_on(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path):
    """Catches the sweep's catch narrowed to database errors (E45-SF-3): a bug in mark_lost (a TypeError) would end the
    thread, and nobody would be marked lost again. It is a failed tick like any other: logged, a quiet period, then
    marking again."""
    liveness = Failing(lpool, clock, cfg.lost_after_s, fails=1, error=lambda: TypeError("test: a bug in the sweep"))
    job, attempt = silent_worker(db, liveness)
    with sweeping(liveness, clock, cfg) as (sweep, lost, _):
        for _ in range(6):  # 1.0: fails; 2.0 to 6.0: quiet
            step(clock)
        assert lost == [] and sweep.is_alive()
        step(clock)  # 7.0: the quiet period is over
        assert marked(lost) == [(attempt, job)]
    assert len(logged(json_log, "sweep_tick_failed")) == 1
    assert_invariants()


def test_a_workers_lost_alert_the_hub_refuses_is_logged_and_the_sweep_goes_on(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches the workers_lost alert's publish unguarded (E45-SF-3): a hub that raises would end the sweep's thread,
    and nobody would be marked lost again. The ERROR line stands, the refused alert is logged, the sweep goes on."""
    recorded = db.stubs.hub.publish
    refused: list[dict[str, Any]] = []

    def refuse(event: dict[str, Any]) -> None:
        if event.get("kind") == "workers_lost":
            refused.append(event)
            raise RuntimeError("test: the hub refused the alert")
        recorded(event)

    monkeypatch.setattr(db.stubs.hub, "publish", refuse)
    liveness = Liveness(lpool, clock, cfg.lost_after_s)
    with sweeping(liveness, clock, cfg) as (sweep, lost, _):
        for _ in range(4):
            silent_worker(db, liveness)
        step(clock)  # 1.0: 4 lost, the alert refused
        assert len(lost) == 4 and len(refused) == 1 and sweep.is_alive()
        job, attempt = silent_worker(db, liveness)
        step(clock)  # 2.0
        assert marked(lost[4:]) == [(attempt, job)]
    assert len(logged(json_log, "workers_lost")) == 1
    assert len(logged(json_log, "workers_lost_alert_failed")) == 1
    assert_invariants()


def test_stop_answers_false_while_a_tick_runs_on_and_true_once_it_has_ended(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path):
    """Catches stop() answering True for a thread still alive (E45-SF-3): C-1 would close the liveness pool under a
    tick in progress. A pass that does not return holds the tick: stop() answers False and logs it, then True once
    the tick has ended."""
    entered = threading.Event()
    release = threading.Event()

    def held_pass() -> None:
        entered.set()
        assert release.wait(10), "the pass was never released"

    sweep = LivenessSweep(Liveness(lpool, clock, cfg.lost_after_s), clock, cfg, on_lost=lambda _: None,
                          on_pass=held_pass, grace_s=0.0, first_tick=clock.monotonic() + 1.0)
    sweep.start()
    clock.wait_for_waiters(1)
    clock.advance(1.0)
    assert entered.wait(10)
    try:
        assert sweep.stop(0.1) is False
        assert sweep.is_alive()
    finally:
        release.set()
    assert sweep.stop(5) is True
    assert [r["timeout_s"] for r in logged(json_log, "liveness_sweep_stop_timeout")] == [0.1]
    assert_invariants()


# ---- the owner's answers of 2026-12-05: a jump of the database's clock ----------------------------------------------

class Jumping(Liveness):
    """A Liveness whose sweep reads the database's clock skew_s off the real one, as after a jump of the database
    host's clock. Rows keep what the test writes: a beat on the jumped clock is a last beat moved forward."""

    def __init__(self, pool: Pool, clock: FakeClock, lost_after_s: float) -> None:
        super().__init__(pool, clock, lost_after_s)
        self.skew_s = 0.0

    def _db_now(self, t: Tx) -> tuple[datetime, float]:
        db_now, mono = super()._db_now(t)
        return db_now + timedelta(seconds=self.skew_s), mono


def test_a_forward_jump_of_the_database_clock_is_a_stall_that_marks_no_live_worker(
        db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config, json_log: Path):
    """Catches the database's clock trusted across a jump (the owner's answers of 2026-12-05): the sweep measures
    silence on that clock, so a forward jump of over 4 s (WSL2 or Docker Desktop after the host sleeps) would mark
    every live worker lost at once, each spending a retry. The jump is a stall: nobody is marked for lost_after_s,
    then a worker that really died is."""
    liveness = Jumping(lpool, clock, cfg.lost_after_s)
    _, live = running_attempt()
    dead_job, dead = running_attempt()
    for attempt in (live, dead):
        liveness.register_worker(attempt)
    with sweeping(liveness, clock, cfg) as (_, lost, _):
        step(clock)  # 1.0: the first reading of the database's clock
        age(db, live, 1.5)  # its last beat 1.5 s ago, between two beats
        age(db, dead, 3.0)  # killed 3 s ago
        liveness.skew_s = 5.0
        step(clock)  # 2.0: the database's clock is 5 s ahead
        step(clock)  # 3.0: the live worker's next beat is not in yet
        assert lost == []
        for _ in range(5):  # 4.0 to 8.0, the live worker beating on the jumped clock
            age(db, live, -5.0)
            step(clock)
        assert marked(lost) == [(dead, dead_job)]
    row = row_of(db, live)
    assert row is not None and row[0] == "alive"
    assert [(r["reason"], round(r["jump_s"])) for r in logged(json_log, "sweep_stalled")] == [("clock_jump", 5)]
    assert_invariants()


def test_a_backward_jump_of_the_database_clock_is_a_stall_too(db: TempDb, lpool: Pool, clock: FakeClock,
                                                              cfg: Config, json_log: Path):
    """Catches a jump taken only forward (the owner's answers of 2026-12-05: forward or back): a clock that stepped
    back is no more to be trusted on the next tick, so a worker silent across the step is marked only once
    lost_after_s has passed on the new clock."""
    liveness = Jumping(lpool, clock, cfg.lost_after_s)
    job, attempt = running_attempt()
    liveness.register_worker(attempt)
    with sweeping(liveness, clock, cfg) as (_, lost, _):
        step(clock)  # 1.0: the first reading
        age(db, attempt, 12.0)
        liveness.skew_s = -5.0
        step(clock)  # 2.0: the database's clock is 5 s behind, and the worker looks silent for 7 s
        for _ in range(5):  # 3.0 to 7.0
            step(clock)
        assert lost == []
        step(clock)  # 8.0
        assert marked(lost) == [(attempt, job)]
    assert [(r["reason"], round(r["jump_s"])) for r in logged(json_log, "sweep_stalled")] == [("clock_jump", -5)]
    assert_invariants()


# ---- what C-1c's watchdog reads -------------------------------------------------------------------------------------

def test_a_failure_of_the_sweep_that_comes_and_goes_is_still_seen(db: TempDb, lpool: Pool, clock: FakeClock,
                                                                  cfg: Config):
    """Catches a failure that one good sweep hides from the watchdog: failing() keeps when a tick last failed, and says
    whether a sweep has succeeded since. The quiet ticks after a failure are no success."""
    liveness = Failing(lpool, clock, cfg.lost_after_s, fails=1)
    with sweeping(liveness, clock, cfg) as (sweep, _, _):
        assert sweep.failing() is None
        step(clock)  # 1.0: fails
        assert sweep.failing() == FailingTurn(1.0, True)
        for _ in range(5):  # 2.0 to 6.0: quiet
            step(clock)
        assert sweep.failing() == FailingTurn(1.0, True)
        step(clock)  # 7.0: a good sweep
        assert sweep.failing() == FailingTurn(1.0, False)
        liveness.fails = 1
        step(clock)  # 8.0: fails again
        assert sweep.failing() == FailingTurn(8.0, True)
    assert_invariants()


@pytest.mark.parametrize("why", ["late", "failed", "clock_jump"])
def test_last_look_moves_only_with_a_sweep_that_looked(db: TempDb, lpool: Pool, clock: FakeClock, cfg: Config,
                                                       json_log: Path, why: str):
    """Catches the watchdog told of a sweep that ticks on and never looks: always late, always failing, or meeting a
    clock that jumps, it marks nobody lost, and a dead worker's job keeps its CPU and memory. calm_since() is the last
    stall's time, which the recovery pass waits from."""
    liveness = Failing(lpool, clock, cfg.lost_after_s, fails=0,
                       error=dropped if why == "failed" else lambda: ClockJumped(5.0))
    with sweeping(liveness, clock, cfg) as (sweep, _, _):
        assert (sweep.last_look(), sweep.calm_since()) == (0.0, 0.0)
        step(clock)  # 1.0
        assert (sweep.last_look(), sweep.calm_since()) == (1.0, 0.0)
        for _ in range(3):
            stalled = clock.monotonic() + (4.5 if why == "late" else 1.0)
            liveness.fails = 0 if why == "late" else 1
            step(clock, 4.5 if why == "late" else 1.0)
            assert (sweep.last_look(), sweep.calm_since()) == (1.0, stalled)
            for _ in range(5):  # quiet: nobody is looked at
                step(clock)
        assert sweep.last_look() == 1.0
        step(clock)  # 6 s after the last stall: a good sweep
        assert sweep.last_look() == clock.monotonic()
    assert [r["reason"] for r in logged(json_log, "sweep_stalled")][:1] == [why]
    assert_invariants()
