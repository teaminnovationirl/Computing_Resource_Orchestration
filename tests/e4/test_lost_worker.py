"""E4-5+6+7 end to end: E1's rig with the real E3, the real E2Service and the real E4 (Liveness behind E4Service, the
LivenessSweep, Recovery and its pass), wired as C-1 wires them.

The slow tests run on real threads and the RealClock and measure in database time: a worker killed right after a beat
is marked lost after 6 to 7 s of silence (FR-12), released within 2 s of failing (NFR-07) and requeued within 10 s of
that beat (NFR-08); a worker whose beats fail is never marked (Must 1). The others run the rig on a FakeClock and the
sweep on a FakeClock of its own: a claim E1 gives back after all 8 save tries failed (invariant 10, D-222), and a
worker E4 never registered (D-223, D-224). Each test ends with both invariant queries clean, and each docstring names
the bug the test catches.
"""
from __future__ import annotations

import queue
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final

import pytest

import app.e1_execution.supervisor as supervisor
from app.common.clock import Clock, FakeClock, RealClock
from app.common.db import Tx, tx
from app.config import Config
from app.e1_execution.launcher import Launcher, ThreadLauncher, Worker
from app.e2_scheduling import E2Service
from app.e4_monitoring.liveness import REGISTER, E4Service, Liveness, LivenessSweep, Lost, open_liveness_pool
from app.e4_monitoring.recovery import GRACE_S, REASON_LOST, REASON_STUCK, Recovery, RecoveryPass, recover
from tests.e1.rig import BACKOFF, DropTheDatabase, Job, Rig, Runner, fail_saves, text
from tests.e4.workers import LOST_AFTER_S, Pool, age, age_job, alerts, end_backend, row_of
from tests.helpers import TempDb, assert_invariants, logged

FR_12_MS: Final = (6000, 7000)  # a lost worker is marked after 6 to 7 s of silence
NFR_08_S: Final = 10.0  # its job is queued again within 10 s
NFR_07_S: Final = 2.0  # an ended job is released within 2 s
HALF_PERIOD_S: Final = 0.5  # the sweep's ticks half a period after the beat they measure from
BEAT_WAIT_S: Final = 10.0  # real seconds: bounds on a failing test, never pauses
LOSS_WAIT_S: Final = 15.0
FAILED_BEATS: Final = 4  # Must 1: 8 s of failing beats, one every 2 s
RECORDED_AGAIN_S: Final = 20.0  # the failing worker's next recorded beat comes 10 s after its last
PAST: Final = GRACE_S + 20  # seconds: older than the grace
ACCEPTED: Final = [b"%d\n" % n for n in range(1, 11)]
LOST_MOVES: Final = [("failed", "E4", REASON_LOST), ("released", "E3", "release committed"),
                     ("queued", "E2", "requeue 1 of 2")]


class Watched(Liveness):
    """Liveness that notes each beat it records (the row alive, its COMMIT returned) with the Clock's time then, and
    fails the next failing[attempt] beats of an attempt as a dropped connection does: the beat transaction's own
    backend is ended just before its UPDATE, so the UPDATE fails at once."""

    def __init__(self, pool: Pool, clock: Clock, owner_url: str) -> None:
        super().__init__(pool, clock, LOST_AFTER_S)
        self.clock = clock
        self.owner_url = owner_url
        self.recorded: queue.Queue[tuple[int, float]] = queue.Queue()
        self.failing: dict[int, int] = {}
        self._failing_lock = threading.Lock()

    def fail_next(self, attempt_id: int, beats: int) -> None:
        with self._failing_lock:
            self.failing[attempt_id] = beats

    def heartbeat(self, attempt_id: int) -> bool:
        alive = super().heartbeat(attempt_id)
        if alive and attempt_id not in self.held():  # a failed beat answers True too, and holds its worker
            self.recorded.put((attempt_id, self.clock.monotonic()))
        return alive

    def _beat(self, t: Tx, attempt_id: int) -> bool:
        with self._failing_lock:
            fail = self.failing.get(attempt_id, 0) > 0
            if fail:
                self.failing[attempt_id] -= 1
        if fail:
            end_backend(t, self.owner_url)
        return super()._beat(t, attempt_id)


class Kept:
    """The thread launcher, keeping each worker under its job's id (E1 writes the spec at runs/<job_id>/a<n>/)."""

    def __init__(self, inner: Launcher) -> None:
        self._inner = inner
        self.workers: dict[int, Worker] = {}

    def launch(self, spec: Path) -> Worker:
        worker = self._inner.launch(spec)
        self.workers[int(spec.parent.parent.name)] = worker
        return worker


def sweep_for(liveness: Liveness, recovery: Recovery, clock: Clock, config: Config, lost: queue.Queue[Lost], *,
              grace_s: float = GRACE_S, first_tick: float | None = None) -> LivenessSweep:
    """The sweep as C-1 wires it: each lost worker goes to recovery, then to lost; the pass is RecoveryPass's."""

    def on_lost(worker: Lost) -> None:
        recovery.on_lost(worker)
        lost.put(worker)

    return LivenessSweep(liveness, clock, config, on_lost=on_lost, on_pass=RecoveryPass(recovery, liveness).start,
                         grace_s=grace_s, first_tick=first_tick)


@pytest.fixture
def lpool(db: TempDb) -> Iterator[Pool]:
    pool = open_liveness_pool(db.app_url)
    try:
        yield pool
    finally:
        pool.close()


@dataclass
class World:
    """The rig on the RealClock with the real E4: Watched behind E4Service, recovery, and the sweeps a test starts."""
    rig: Rig
    liveness: Watched
    recovery: Recovery
    launcher: Kept
    lost: queue.Queue[Lost] = field(default_factory=queue.Queue[Lost])
    sweeps: list[LivenessSweep] = field(default_factory=list[LivenessSweep])
    jobs: list[Job] = field(default_factory=list[Job])

    def start(self, count: int) -> dict[int, Job]:
        """count jobs of a worker that sleeps, each admitted, allocated and dispatched; their first attempts by id."""
        started: dict[int, Job] = {}
        for _ in range(count):
            job = self.rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
            self.jobs.append(job)
            self.rig.start(job)
            started[self.rig.one("SELECT attempt_id FROM attempts WHERE job_id = %s", (job.job_id,))[0]] = job
        return started

    def next_beat(self, timeout: float = BEAT_WAIT_S) -> tuple[int, float]:
        """(attempt_id, when on the Clock) of the next beat recorded."""
        return self.liveness.recorded.get(timeout=timeout)

    def kill(self, job: Job) -> None:
        self.launcher.workers[job.job_id].kill()

    def sweep(self, first_tick: float | None = None) -> None:
        sweep = sweep_for(self.liveness, self.recovery, self.rig.clock, self.rig.config, self.lost,
                          first_tick=first_tick)
        self.sweeps.append(sweep)
        sweep.start()

    def stop(self) -> None:
        """Stop the sweeps, then let the recovery finish."""
        for sweep in self.sweeps:
            assert sweep.stop(5)
        assert self.recovery.wait_idle(10)


@pytest.fixture
def world(db: TempDb, tmp_path: Path, lpool: Pool) -> Iterator[World]:
    clock = RealClock()
    data = tmp_path / "data"
    liveness = Watched(lpool, clock, db.owner_url)
    launchers: list[Kept] = []

    def launcher(runner: Runner) -> Launcher:
        launchers.append(Kept(ThreadLauncher(runner, clock)))
        return launchers[-1]

    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock),
              e4=E4Service(liveness, db.stubs.hub.publish, db.stubs.hub.close_users), launcher=launcher)
    made = World(rig, liveness, Recovery(), launchers[-1])
    try:
        yield made
    finally:
        for sweep in made.sweeps:
            sweep.stop(5)
        made.recovery.shutdown(10)
        for job_id in rig.e1.supervised():  # a failed test leaves workers running: stop them before the database goes
            rig.e1.stop(job_id)
        for job in made.jobs:
            rig.settle(job)


def after_running(rig: Rig, job: Job) -> list[tuple[str, str, str, datetime]]:
    """(to_state, actor, reason, at) of each move of the job after it was last running."""
    return rig.all("SELECT to_state::text, actor, reason, at FROM job_state_history WHERE job_id = %s AND event_id > "
                   "(SELECT max(event_id) FROM job_state_history WHERE job_id = %s AND to_state = 'running') "
                   "ORDER BY event_id", (job.job_id, job.job_id))


def assert_requeued_in_time(rig: Rig, job: Job, attempt_id: int, reason: str = REASON_LOST) -> None:
    """The job failed by E4, released by E3 within NFR_07_S, and queued again by E2 within NFR_08_S of its worker's
    last beat, with one retry spent."""
    moves = after_running(rig, job)
    assert [move[:3] for move in moves] == [("failed", "E4", reason), *LOST_MOVES[1:]]
    failed, released, queued = (move[3] for move in moves)
    row = row_of(rig.db, attempt_id)
    assert row is not None and row[0] == "lost"
    assert (released - failed).total_seconds() < NFR_07_S
    assert (queued - row[1]).total_seconds() < NFR_08_S
    assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)


def assert_no_stall(json_log: Path) -> None:
    assert logged(json_log, "sweep_stalled") == [] and logged(json_log, "sweep_tick_failed") == []


# ---- item 3: FR-12, NFR-08 and NFR-07 on real threads -----------------------------------------------------------------

@pytest.mark.slow
def test_a_killed_worker_is_lost_after_6_to_7_s_released_at_once_and_requeued_within_10_s(world: World,
                                                                                          json_log: Path):
    """FR-12, NFR-07 and NFR-08: a worker killed right after a beat, the sweep's ticks half a period after that beat, is
    marked lost after 6.0 to 7.0 s of silence; E4 fails its job, E3 releases it within 2 s and E2 queues it again
    within 10 s of the beat. Catches a sweep that marks early or late, a recovery that waits for anything (the pass, a
    stop that is never confirmed), and a lost worker's job left holding its allocation."""
    [(attempt, job)] = world.start(1).items()
    beaten, beat_at = world.next_beat()
    assert beaten == attempt
    world.kill(job)
    world.sweep(first_tick=beat_at + HALF_PERIOD_S)
    worker = world.lost.get(timeout=LOSS_WAIT_S)
    assert (worker.attempt_id, worker.job_id, worker.retries) == (attempt, job.job_id, 0)
    assert FR_12_MS[0] < worker.silent_ms < FR_12_MS[1]
    assert world.recovery.wait_idle(NFR_08_S)
    world.stop()
    assert world.lost.empty()
    assert_requeued_in_time(world.rig, job, attempt)
    assert world.rig.attempts(job) == [(1, f"job-{job.job_id}-a1", True, "worker_lost", None)]
    assert_no_stall(json_log)
    world.rig.settle(job)
    assert_invariants(settled=True)


@pytest.mark.slow
def test_four_workers_killed_together_are_each_lost_after_6_s_and_requeued_within_10_s_with_one_alert(
        world: World, json_log: Path, monkeypatch: pytest.MonkeyPatch):
    """FR-12, NFR-08 and section 20 with 4 workers: each killed right after its first beat, none is marked before 6 s
    of silence, the 4 recoveries run together (their stops meet at a Barrier, so recoveries that run one at a time
    fail the test: plan 17.2's 4 executor threads, E45-CR-3), each job is queued again within 10 s of its beat, and
    one workers_lost alert fires (more than 3 losses within 10 s). Catches recoveries that queue behind one another,
    and a workers_lost alert missing or repeated."""
    together = threading.Barrier(4)
    stop = world.rig.runner.stop

    def stopping(name: str, grace_s: float) -> None:
        together.wait(BEAT_WAIT_S)  # BrokenBarrierError unless the 4 recoveries stop their sandboxes at once
        stop(name, grace_s)

    monkeypatch.setattr(world.rig.runner, "stop", stopping)
    world.sweep()
    started = world.start(4)
    killed: set[int] = set()
    while len(killed) < len(started):
        attempt, _ = world.next_beat()
        if attempt not in killed:
            world.kill(started[attempt])
            killed.add(attempt)
    losses = [world.lost.get(timeout=LOSS_WAIT_S) for _ in started]
    assert sorted(worker.attempt_id for worker in losses) == sorted(started)
    assert all(worker.silent_ms > FR_12_MS[0] for worker in losses)
    assert world.recovery.wait_idle(NFR_08_S)
    world.stop()
    for attempt, job in started.items():
        assert_requeued_in_time(world.rig, job, attempt)
    assert [alert["job_id"] for alert in alerts(world.rig.db, "workers_lost")] == [None]
    assert [line["count"] for line in logged(json_log, "workers_lost")] == [len(started)]
    assert_no_stall(json_log)
    for job in started.values():
        world.rig.settle(job)
    assert_invariants(settled=True)


# ---- Must 1 (the owner's review of 2026-12-04) --------------------------------------------------------------------------

@pytest.mark.slow
def test_a_worker_whose_beats_fail_for_8_s_is_never_marked_while_a_killed_one_beside_it_is(world: World,
                                                                                         json_log: Path):
    """Must 1: a beat that fails still proves its worker alive. One worker's next 4 beats fail as a dropped
    connection does (8 s of beats) while the sweep's statements succeed: its silence passes 6 s, yet it is never
    marked lost and its job keeps running. A worker beside it, killed right after a beat, is marked lost after 6.0 to
    7.0 s of silence. No tick is late or fails, so the stall guard plays no part. Catches a failed beat that does not
    hold its worker, and a hold that keeps every worker instead of its own."""
    started = world.start(2)
    (failing, failing_job), (killed, killed_job) = started.items()
    silent_from: datetime | None = None
    while silent_from is None or not world.sweeps:
        attempt, when = world.next_beat()
        if attempt == failing and silent_from is None:
            world.liveness.fail_next(failing, FAILED_BEATS)
            row = row_of(world.rig.db, failing)
            assert row is not None
            silent_from = row[1]
        elif attempt == killed and not world.sweeps:
            world.kill(killed_job)
            world.sweep(first_tick=when + HALF_PERIOD_S)
    while world.next_beat(RECORDED_AGAIN_S)[0] != failing:  # the first beat recorded after the failures
        pass
    worker = world.lost.get(timeout=LOSS_WAIT_S)
    assert (worker.attempt_id, worker.job_id) == (killed, killed_job.job_id)
    assert FR_12_MS[0] < worker.silent_ms < FR_12_MS[1]
    assert world.recovery.wait_idle(NFR_08_S)
    world.stop()
    assert world.lost.empty() and world.liveness.failing[failing] == 0
    row = row_of(world.rig.db, failing)
    assert row is not None and row[0] == "alive"
    assert (row[1] - silent_from).total_seconds() > FAILED_BEATS * world.rig.config.heartbeat_s
    assert world.rig.state(failing_job) == "running"
    assert [line["attempt_id"] for line in logged(json_log, "heartbeat_failed")] == [failing]
    assert_no_stall(json_log)
    assert_requeued_in_time(world.rig, killed_job, killed)
    age(world.rig.db, failing, 60.0, "lost")  # the test is over: the worker that lived goes as a lost one would
    assert recover(failing_job.job_id, REASON_LOST, 0) == "requeued"
    for job in started.values():
        world.rig.settle(job)
    assert_invariants(settled=True)


# ---- item 2 and D-224, the sweep on a FakeClock of its own ------------------------------------------------------------

class Reopens(Liveness):
    """Liveness noting each reopen_worker: the row before, the answer, the row after."""

    def __init__(self, pool: Pool, clock: Clock, db: TempDb) -> None:
        super().__init__(pool, clock, LOST_AFTER_S)
        self.db = db
        self.reopened: list[tuple[tuple[str, datetime] | None, bool, tuple[str, datetime] | None]] = []

    def reopen_worker(self, attempt_id: int) -> bool:
        before = row_of(self.db, attempt_id)
        answer = super().reopen_worker(attempt_id)
        self.reopened.append((before, answer, row_of(self.db, attempt_id)))
        return answer


class RegisterDrops(Liveness):
    """Liveness whose register_worker meets a dropped connection: its transaction's backend is ended before the
    INSERT, so the INSERT fails at once (D-223)."""

    def __init__(self, pool: Pool, clock: Clock, owner_url: str) -> None:
        super().__init__(pool, clock, LOST_AFTER_S)
        self.pool = pool
        self.owner_url = owner_url

    def register_worker(self, attempt_id: int) -> None:
        with tx("E4", pool=self.pool) as t:
            end_backend(t, self.owner_url)
            t.execute(REGISTER, {"a": attempt_id})


@contextmanager
def sweeping(liveness: Liveness, recovery: Recovery, config: Config, *,
             grace_s: float = GRACE_S) -> Iterator[tuple[FakeClock, queue.Queue[Lost]]]:
    """The sweep as C-1 wires it on a FakeClock of its own, waiting for its first tick; stopped at the end."""
    clock = FakeClock()
    lost: queue.Queue[Lost] = queue.Queue()
    sweep = sweep_for(liveness, recovery, clock, config, lost, grace_s=grace_s)
    sweep.start()
    try:
        clock.wait_for_waiters(1)
        yield clock, lost
    finally:
        assert sweep.stop(10)


def tick(clock: FakeClock) -> None:
    """One tick: the clock moves a period, and the sweep has ticked once it waits again."""
    clock.advance(1.0)
    clock.wait_for_waiters(1)


def test_a_claim_given_back_after_all_8_save_tries_failed_is_recovered_as_a_lost_worker(
        db: TempDb, tmp_path: Path, lpool: Pool, monkeypatch: pytest.MonkeyPatch):
    """Invariant 10 (D-222) with the real E4: the database drops at all 8 tries of an Accepted Submit's save, so E1
    gives its claim back; the real reopen_worker sets the row alive again with its old last beat; once that beat is
    6 s old, one tick marks the worker lost, and recover() fails the job as E4 and requeues it: queued with one retry
    spent, never failed by E1. Catches a reopen that moves last_beat_at (the worker would look alive) or leaves the
    row closed (no tick finds it), and a recovery that fails the job without requeueing it."""
    clock = FakeClock()
    data = tmp_path / "data"
    liveness = Reopens(lpool, clock, db)
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock),
              e4=E4Service(liveness, db.stubs.hub.publish, db.stubs.hub.close_users))
    recovery = Recovery()
    drop = DropTheDatabase(db.owner_url, "completed", times=len(BACKOFF) + 1)
    monkeypatch.setattr(supervisor, "transition", drop)
    job = rig.job("code_eval", "prog.c", text("prog.c", "print-expected"), problem_id=rig.problem(ACCEPTED))
    rig.start(job)
    fail_saves(drop, clock, len(BACKOFF) + 1)
    rig.settle(job)
    attempt: int = rig.one("SELECT attempt_id FROM attempts WHERE job_id = %s", (job.job_id,))[0]
    [(before, answer, after)] = liveness.reopened
    assert before is not None and before[0] == "closed" and answer and after == ("alive", before[1])
    assert rig.state(job) == "running" and rig.holds(job)
    assert [alert["job_id"] for alert in alerts(db, "attempt_given_back")] == [job.job_id]
    age(db, attempt, 10.0)
    with sweeping(liveness, recovery, rig.config) as (sweep_clock, lost):
        tick(sweep_clock)
        assert recovery.wait_idle(10)
    worker = lost.get_nowait()
    assert (worker.attempt_id, worker.job_id, worker.retries) == (attempt, job.job_id, 0) and lost.empty()
    assert [move[:3] for move in after_running(rig, job)] == LOST_MOVES
    assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
    assert rig.attempts(job) == [(1, f"job-{job.job_id}-a1", True, "worker_lost", None)]
    assert ("failed", "E1") not in [(state, actor) for state, actor, _ in rig.reasons(job)]
    assert recovery.shutdown(10)
    assert_invariants(settled=True)


def test_a_worker_e4_never_registered_is_recovered_by_the_pass_while_the_server_runs(
        db: TempDb, tmp_path: Path, lpool: Pool, json_log: Path):
    """D-223 and D-224: the connection drops under register_worker, so no row exists and no tick can find the worker;
    E1 leaves the job running with its attempt open (attempt_left_for_recovery). Once the grace has passed, the pass
    (the sweep runs it once it has run its own grace) alerts job_stuck once, fails the job as E4, releases it and
    requeues it, with no restart. Catches a pass that looks only at rows that exist, a pass the sweep never runs, and a
    job left running until the next start."""
    clock = FakeClock()
    data = tmp_path / "data"
    liveness = RegisterDrops(lpool, clock, db.owner_url)
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock),
              e4=E4Service(liveness, db.stubs.hub.publish, db.stubs.hub.close_users))
    recovery = Recovery()
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 100"))
    rig.run(job)
    attempt: int = rig.one("SELECT attempt_id FROM attempts WHERE job_id = %s", (job.job_id,))[0]
    assert rig.state(job) == "running" and rig.holds(job) and row_of(db, attempt) is None
    assert [alert["job_id"] for alert in alerts(db, "attempt_left_for_recovery")] == [job.job_id]
    age_job(db, job.job_id, PAST)
    with sweeping(liveness, recovery, rig.config, grace_s=1.0) as (sweep_clock, lost):
        tick(sweep_clock)  # nobody to mark; the sweep has run its grace, so the pass runs
        assert recovery.wait_idle(10)
    assert lost.empty()
    assert [move[:3] for move in after_running(rig, job)] == [("failed", "E4", REASON_STUCK), *LOST_MOVES[1:]]
    assert rig.one("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job.job_id,)) == ("queued", 1)
    assert [alert["job_id"] for alert in alerts(db, "job_stuck")] == [job.job_id]
    assert [(line["job_id"], line["outcome"]) for line in logged(json_log, "recovered")] == [(job.job_id, "requeued")]
    assert recovery.shutdown(10)
    assert_invariants(settled=True)
