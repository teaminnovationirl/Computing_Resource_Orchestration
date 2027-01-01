"""E4's liveness (plan 10.5, slice E4-5; PRODUCT_SPEC section 20; D-222 to D-224; the owner's Must 1 and second
review of 2026-12-04).

E1's supervisor registers a worker once its attempt runs, records a beat for each beat line the worker prints,
closes the row when it claims the attempt's end and reopens it when it gives that end back (D-222). The sweep marks
lost every worker silent for lost_after_s, exactly once, and hands each to recovery (FR-12, FR-14). Whoever moves a
row from alive first owns the attempt's end (D-08): close_worker for E1, the sweep for E4.

All of it runs on a pool of its own (decision 7): 2 connections, at most 1 s of wait for one, a statement_timeout of
2 s and an idle_in_transaction_session_timeout of 5 s, so beats get through while requests hold the main pool, and a
hung beat neither waits long nor keeps its row locked.

A beat is proof the worker lived even when the database could not record it (Must 1). The sweep leaves a worker
alone while a beat of its is in flight, for IN_FLIGHT_HOLD_S at most (a beat can hang past any server timeout: a
commit stuck on the disk flush, a dead connection), and for lost_after_s after a beat failed; a recorded beat ends
the hold. A dead worker sends no beats, so it is still found on time.
"""
from __future__ import annotations

import threading
from collections import Counter, deque
from collections.abc import Callable, Collection
from datetime import datetime
from typing import Any, Final, NamedTuple

import psycopg
from psycopg.rows import TupleRow
from psycopg_pool import ConnectionPool

from app.common.clock import Clock, RealClock
from app.common.db import Tx, assert_outside_tx, open_pool, tx
from app.common.logging import log
from app.common.ports import engines
from app.common.types import Failing
from app.config import Config

POOL_SIZE: Final = 2  # decision 7
POOL_WAIT_S: Final = 1.0  # decision 7: at most 1 s of wait for a connection
STATEMENT_TIMEOUT_MS: Final = 2000  # decision 7
IDLE_TX_TIMEOUT_MS: Final = 5000  # a proposal (the owner's second review): each liveness transaction is one statement
IN_FLIGHT_HOLD_S: Final = 30.0  # a proposal (the owner's second review)
FAILED_LOG_S: Final = 60.0  # decision 1: heartbeat_failed at most once a minute, with a count
DETAIL_MAX: Final = 200  # a proposal (E45-SF-2): the first line of the error's text, at most this long
PASS_S: Final = 30.0  # D-224: the recovery pass every 30 s
LOSSES_ALERTED: Final = 3  # section 20: an alert when more than 3 workers are lost
LOSSES_WINDOW_S: Final = 10.0  # section 20: within 10 s, at most once a window
CLOCK_JUMP_S: Final = 2.0  # a proposal (the owner's answers of 2026-12-05): above any gap a pool wait or a
# slow answer leaves (the real clock is read after the database's), below the 3 s that can make a live worker
# look silent for lost_after_s; section 20's clock step is the same 2 s
_REAL: Final = RealClock()  # paired with the database's clock, which no test can move
# Errors of the connection, not of the statement (decision 1): OperationalError (a dropped backend, a pool timeout,
# statement_timeout's QueryCanceled), and the session the server ended for its idle-in-transaction timeout, which
# psycopg files under InternalError (25P03).
CONNECTION_ERRORS: Final = (psycopg.OperationalError, psycopg.errors.IdleInTransactionSessionTimeout)

Pool = ConnectionPool[psycopg.Connection[TupleRow]]

# Plan 10.5's statements; reopen is D-222's, narrowed by decision 4.
REGISTER: Final = ("INSERT INTO worker_liveness (attempt_id, last_beat_at, status) "
                   "VALUES (%(a)s, clock_timestamp(), 'alive') ON CONFLICT (attempt_id) DO NOTHING")
BEAT: Final = ("UPDATE worker_liveness SET last_beat_at = clock_timestamp() "
               "WHERE attempt_id = %(a)s AND status = 'alive' RETURNING 1")
CLOSE: Final = "UPDATE worker_liveness SET status = 'closed' WHERE attempt_id = %(a)s AND status = 'alive' RETURNING 1"
REOPEN: Final = ("UPDATE worker_liveness w SET status = 'alive' FROM attempts a JOIN jobs j ON j.job_id = a.job_id "
                 "WHERE w.attempt_id = %(a)s AND w.status = 'closed' AND a.attempt_id = w.attempt_id "
                 "AND a.ended_at IS NULL AND j.state = 'running' RETURNING 1")
# The pass's take of a closed row (E4-6): like the sweep's mark, it owns the attempt's end only if it moves the row.
TAKE_CLOSED: Final = ("UPDATE worker_liveness SET status = 'lost' WHERE attempt_id = %(a)s AND status = 'closed' "
                      "RETURNING 1")
# The job's retry_count is read with the mark, for recovery's guard (E4-6); the jobs row is read, not locked.
SWEEP: Final = ("WITH tick AS (SELECT %(now)s::timestamptz AS now) "
                "UPDATE worker_liveness w SET status = 'lost' FROM tick, attempts a JOIN jobs j ON j.job_id = a.job_id "
                "WHERE w.status = 'alive' AND w.last_beat_at < tick.now - make_interval(secs => %(lost_after)s) "
                "AND w.attempt_id <> ALL(%(held)s::bigint[]) AND a.attempt_id = w.attempt_id "
                "RETURNING w.attempt_id, a.job_id, (extract(epoch FROM tick.now - w.last_beat_at) * 1000)::bigint, "
                "j.retry_count")


class ClockJumped(Exception):
    """The database's clock moved more than CLOCK_JUMP_S apart from the real monotonic clock since the last sweep."""

    def __init__(self, jump_s: float) -> None:
        super().__init__(f"the database's clock moved {jump_s:+.3f} s beyond the monotonic clock")
        self.jump_s = jump_s


class Lost(NamedTuple):
    """A worker the sweep marked lost: its attempt, its job, how long it had been silent then, and the job's
    retry_count read with the mark (recovery's guard against a requeue since, E4-6)."""
    attempt_id: int
    job_id: int
    silent_ms: int
    retries: int


def open_liveness_pool(dsn: str, *, size: int = POOL_SIZE, idle_tx_timeout_ms: int = IDLE_TX_TIMEOUT_MS) -> Pool:
    """The liveness pool of decision 7. C-1 opens it at startup and closes it only once the sweep and E1's supervisors
    have stopped: a supervisor still running would meet PoolClosed (an OperationalError) in close_worker(), and its
    beats would all count as failed."""
    options = (f"-c statement_timeout={STATEMENT_TIMEOUT_MS} "
               f"-c idle_in_transaction_session_timeout={idle_tx_timeout_ms}")
    return open_pool(dsn, size, size, timeout_s=POOL_WAIT_S, options=options)


class Liveness:
    """The worker_liveness rows (E4 owns the table), on the liveness pool. Thread-safe: supervisors call it from
    their threads (one supervisor an attempt, one beat at a time), the sweep from its own."""

    def __init__(self, pool: Pool, clock: Clock, lost_after_s: float, *,
                 in_flight_hold_s: float = IN_FLIGHT_HOLD_S) -> None:
        self._pool = pool
        self._clock = clock
        self._lost_after_s = lost_after_s
        self._in_flight_hold_s = in_flight_hold_s
        self._lock = threading.Lock()  # a leaf: the holds and the failure count, never held across I/O
        self._in_flight: dict[int, float] = {}  # attempt_id: when its beat began, on the Clock
        self._failed_until: dict[int, float] = {}  # attempt_id: when the hold of its failed beat ends
        self._failures: Counter[str] = Counter()  # beats failed since the last heartbeat_failed line, by kind
        self._failure_logged_at: float | None = None
        self._reading: tuple[datetime, float] | None = None  # the last sweep's database clock and real clock

    def register_worker(self, attempt_id: int) -> None:
        """The worker's row, alive with a beat now; a second call changes nothing (plan 10.5). A database error
        raises, and E1 leaves the job to the pass (D-223, D-224)."""
        with tx("E4", pool=self._pool) as t:
            t.execute(REGISTER, {"a": attempt_id})

    def heartbeat(self, attempt_id: int) -> bool:
        """Record a beat: True while the row is alive; False, with nothing changed, once it is closed or lost or
        when there is none. A connection-level error (OperationalError, a pool timeout included) answers True: the
        worker lives and the database failed (CONNECTION_ERRORS). It holds the worker off the sweep for lost_after_s
        from the failure (decision 1, Must 1), and is logged at most once a minute, with the failures of each kind
        since the last line and the workers a failed beat holds now (E45-SF-2)."""
        with self._lock:
            self._in_flight[attempt_id] = self._clock.monotonic()
        try:
            with tx("E4", pool=self._pool) as t:
                alive = self._beat(t, attempt_id)
        except CONNECTION_ERRORS as exc:
            self._beat_failed(attempt_id, exc)
            return True
        except BaseException:
            with self._lock:
                self._in_flight.pop(attempt_id, None)
            raise
        with self._lock:
            self._in_flight.pop(attempt_id, None)
            self._failed_until.pop(attempt_id, None)
        return alive

    def _beat(self, t: Tx, attempt_id: int) -> bool:
        """The beat's statement, inside heartbeat()'s transaction."""
        t.execute(BEAT, {"a": attempt_id})
        return t.fetchone() is not None

    def _beat_failed(self, attempt_id: int, exc: psycopg.Error) -> None:
        """Hold the worker, count the failure by kind, and write the line once a minute: the attempt and the error
        that wrote it, the failures of each kind since the last line, and the workers a failed beat holds now."""
        now = self._clock.monotonic()
        line: dict[str, object] | None = None
        with self._lock:
            self._in_flight.pop(attempt_id, None)
            self._failed_until[attempt_id] = now + self._lost_after_s
            self._failures[type(exc).__qualname__] += 1
            if self._failure_logged_at is None or now - self._failure_logged_at >= FAILED_LOG_S:
                line = {"failed": sum(self._failures.values()), "errors": dict(self._failures),
                        "held": sum(1 for until in self._failed_until.values() if until > now)}
                self._failures, self._failure_logged_at = Counter(), now
        if line is not None:
            log.warning("heartbeat_failed", engine="E4", attempt_id=attempt_id, error=type(exc).__qualname__,
                        sqlstate=exc.sqlstate, detail=first_line(exc), held_s=self._lost_after_s, **line)

    def close_worker(self, attempt_id: int) -> bool:
        """E1 claims the attempt's end (section 2.3, D-08): True when this call moved the row from alive; False when
        the sweep had it first, or there is no row. A database error raises (E1 leaves the end to E4, D-220)."""
        with tx("E4", pool=self._pool) as t:
            t.execute(CLOSE, {"a": attempt_id})
            return t.fetchone() is not None

    def reopen_worker(self, attempt_id: int) -> bool:
        """E1 gives back the end close_worker() gave it and it could not save (D-222): the closed row alive again
        with its old last beat, so the next tick finds it silent and recovery takes the job (FR-14). Only the row of
        a running job's open attempt reopens (decision 4); for any other row the answer is False and nothing
        changes. A database error raises (E1 alerts attempt_left_for_recovery)."""
        with tx("E4", pool=self._pool) as t:
            t.execute(REOPEN, {"a": attempt_id})
            return t.fetchone() is not None

    def take_closed(self, attempt_id: int) -> bool:
        """The pass takes the end of an attempt E1 claimed and has held past the grace (E4-6, D-224): True when this
        call moved the row from closed to lost, so E4 owns the end (D-08); False when E1 gave it back first (the row is
        alive again, the sweep's) or the row is not closed. A database error raises."""
        with tx("E4", pool=self._pool) as t:
            t.execute(TAKE_CLOSED, {"a": attempt_id})
            return t.fetchone() is not None

    def held(self) -> list[int]:
        """The attempts the sweep leaves alone now: a beat in flight for less than in_flight_hold_s, or one that
        failed less than lost_after_s ago. Holds that have ended are dropped here."""
        now = self._clock.monotonic()
        with self._lock:
            for attempt_id in [a for a, until in self._failed_until.items() if until <= now]:
                del self._failed_until[attempt_id]
            held = {a for a, since in self._in_flight.items() if now - since < self._in_flight_hold_s}
            held.update(self._failed_until)
        return sorted(held)

    def mark_lost(self) -> list[Lost]:
        """One sweep: every alive worker silent for lost_after_s and not held, marked lost exactly once (plan 10.5),
        against one clock_timestamp() for the tick. ClockJumped, with nobody marked, when the database's clock moved
        more than CLOCK_JUMP_S either way beyond the real monotonic clock since the last sweep (the owner's answers of
        2026-12-05): silence is measured on that clock, so a jump would make live workers look silent."""
        held = self.held()
        with tx("E4", pool=self._pool) as t:
            db_now, mono = self._db_now(t)
            jump_s = self._jump(db_now, mono)
            if jump_s is not None:
                raise ClockJumped(jump_s)
            t.execute(SWEEP, {"now": db_now, "lost_after": self._lost_after_s, "held": held})
            return [Lost(row[0], row[1], row[2], row[3]) for row in t.fetchall()]

    def _db_now(self, t: Tx) -> tuple[datetime, float]:
        """The database's clock_timestamp(), and the real monotonic clock read right after it: the database's clock
        is real in tests too, so it pairs with the real clock, not the sweep's Clock."""
        row = t.execute("SELECT clock_timestamp()").fetchone()
        if row is None:
            raise RuntimeError("SELECT clock_timestamp() returned no row")
        return row[0], _REAL.monotonic()

    def _jump(self, db_now: datetime, mono: float) -> float | None:
        """How far the database's clock moved beyond the real clock since the last reading, when that is more than
        CLOCK_JUMP_S either way; None otherwise. Each reading replaces the last, so a jump is found once."""
        with self._lock:
            last, self._reading = self._reading, (db_now, mono)
        if last is None:
            return None
        gap = (db_now - last[0]).total_seconds() - (mono - last[1])
        return gap if abs(gap) > CLOCK_JUMP_S else None


class E4Service:
    """E4's port (E4Port): the liveness methods, and the hub's publish and close_users. C-1 installs it."""

    def __init__(self, liveness: Liveness, publish: Callable[[dict[str, Any]], None],
                 close_users: Callable[[Collection[str]], None]) -> None:
        self._liveness = liveness
        self._publish = publish
        self._close_users = close_users

    def heartbeat(self, attempt_id: int) -> bool:
        return self._liveness.heartbeat(attempt_id)

    def register_worker(self, attempt_id: int) -> None:
        self._liveness.register_worker(attempt_id)

    def close_worker(self, attempt_id: int) -> bool:
        return self._liveness.close_worker(attempt_id)

    def reopen_worker(self, attempt_id: int) -> bool:
        return self._liveness.reopen_worker(attempt_id)

    def publish(self, event: dict[str, Any]) -> None:
        self._publish(event)

    def sittings_ended(self, user_ids: Collection[str]) -> None:
        """Their sockets close 4401: each has the scope of a lab sitting that is over (section 19)."""
        assert_outside_tx("e4.sittings_ended")
        self._close_users(user_ids)


def first_line(exc: BaseException) -> str:
    """The first line of the error's text, at most DETAIL_MAX characters: a server's message can run on (a second
    line from the client library, a hint)."""
    lines = str(exc).splitlines()
    return lines[0][:DETAIL_MAX] if lines else ""


def failure_key(exc: BaseException) -> tuple[str, str]:
    """A failure's key for logging once per change: a database error by its SQLSTATE, whose message varies (process
    ids, for one); others by message."""
    sqlstate: str | None = getattr(exc, "sqlstate", None)
    return type(exc).__qualname__, sqlstate or str(exc)


class LivenessSweep(threading.Thread):
    """The one sweep thread of the process (plan 10.5). C-1 starts it after the reconciliation and stops it at
    shutdown, before the liveness pool closes.

    Ticks run every sweep_s on the Clock without drift: a tick is due a period after the last one was due, and when
    one starts a whole period late, the next is due a period after it started. A tick that starts more than
    lost_after_s / 2 late (the process or the database stalled, so beats may have gone unrecorded), whose sweep
    fails, or whose sweep finds the database's clock jumped (ClockJumped), starts a quiet period of lost_after_s in
    which nobody is marked lost (section 20, decision 2, the owner's answers of 2026-12-05). Each lost
    worker goes to on_lost, which must not block (it submits a recovery). More than LOSSES_ALERTED losses within
    LOSSES_WINDOW_S raise one workers_lost alert a window. on_pass runs every PASS_S once the sweep has run grace_s
    without a stall (D-224, decision 5); it must not block either (it submits the pass). A failing sweep, on_lost,
    alert or pass is logged when the failure starts or changes, and the thread goes on.
    """

    def __init__(self, liveness: Liveness, clock: Clock, config: Config, *, on_lost: Callable[[Lost], object],
                 on_pass: Callable[[], object], grace_s: float, first_tick: float | None = None) -> None:
        super().__init__(name="e4-liveness-sweep", daemon=True)
        self._liveness = liveness
        self._clock = clock
        self._period = config.sweep_s
        self._lost_after_s = config.lost_after_s
        self._stall_s = config.lost_after_s / 2
        self._on_lost = on_lost
        self._on_pass = on_pass
        self._grace_s = grace_s
        self._first_tick = first_tick  # only a test places the ticks; C-1 leaves it None
        self._stopping = threading.Event()  # not _stop: threading.Thread has a method of that name
        self._quiet_until = float("-inf")
        self._calm_since = 0.0
        self._next_pass = float("-inf")
        self._losses: deque[float] = deque()  # when each loss of the last LOSSES_WINDOW_S was marked
        self._alerted_at: float | None = None
        self._tick_failure: tuple[str, str] | None = None
        self._failed_ticks = 0
        self._failed_since = 0.0
        self._pass_failure: tuple[str, str] | None = None
        self._hand_failure: tuple[str, str] | None = None
        self._failing: Failing | None = None  # replaced whole, so another thread reads both fields of one moment
        self._looked_at = 0.0

    def failing(self) -> Failing | None:
        """When a sweep last failed, and whether none has succeeded since; None before the first failure (C-1c)."""
        return self._failing

    def last_look(self) -> float:
        """When a sweep last looked at the workers and came to an end, the thread's start before the first. A tick that is
        late, fails or finds the database's clock jumped looks at nobody, however regularly it comes (C-1c)."""
        return self._looked_at

    def calm_since(self) -> float:
        """The last stall, or the thread's start: the recovery pass waits its grace from there (D-224)."""
        return self._calm_since

    def stop(self, timeout: float) -> bool:
        """End the sweep: wake its wait, then wait up to timeout seconds for a tick in progress. True once the
        thread has ended."""
        self._stopping.set()
        self.join(timeout)
        if self.is_alive():
            log.warning("liveness_sweep_stop_timeout", engine="E4", timeout_s=timeout)
            return False
        return True

    def run(self) -> None:
        log.info("liveness_sweep_started", engine="E4", period_s=self._period, lost_after_s=self._lost_after_s,
                 grace_s=self._grace_s)
        try:
            self._ticks()
        except BaseException:  # logged and re-raised: an error outside the guarded calls, or SystemExit
            log.exception("liveness_sweep_died", engine="E4")
            raise
        log.info("liveness_sweep_stopped", engine="E4")

    def _ticks(self) -> None:
        self._calm_since = self._looked_at = self._clock.monotonic()
        due = self._first_tick if self._first_tick is not None else self._calm_since + self._period
        while True:
            if self._clock.wait(self._stopping, max(0.0, due - self._clock.monotonic())):
                return
            started = self._clock.monotonic()
            self._tick(started, started - due)
            due += self._period
            if due < started:
                due = started + self._period

    def _tick(self, now: float, late_s: float) -> None:
        if late_s > self._stall_s:
            self._stall(now, "late", True, late_s=round(late_s, 3))
        if now >= self._quiet_until:
            self._sweep(now)
        if now - self._calm_since >= self._grace_s and now >= self._next_pass:
            self._next_pass = now + PASS_S
            self._pass()

    def _stall(self, now: float, reason: str, logged: bool, **fields: object) -> None:
        self._quiet_until = now + self._lost_after_s
        self._calm_since = now
        if logged:
            log.warning("sweep_stalled", engine="E4", reason=reason, quiet_s=self._lost_after_s, **fields)

    def _sweep(self, now: float) -> None:
        try:
            lost = self._liveness.mark_lost()
        except ClockJumped as jump:
            self._stall(now, "clock_jump", True, jump_s=round(jump.jump_s, 3))
            return
        except Exception as exc:  # noqa: BLE001 (section 20: a failed tick never ends the sweep; logged once per change)
            self._stall(now, "failed", self._tick_failed(exc))
            return
        self._looked_at = self._clock.monotonic()
        self._tick_recovered()
        for worker in lost:
            log.warning("worker_lost", engine="E4", attempt_id=worker.attempt_id, job_id=worker.job_id,
                        silent_ms=worker.silent_ms)
            self._hand(worker)
        if lost:
            self._count(now, len(lost))

    def _tick_failed(self, exc: Exception) -> bool:
        """Count a failed tick; log it with its traceback when the failure starts or changes. True when logged."""
        failure = failure_key(exc)
        self._failing = Failing(self._clock.monotonic(), True)
        if self._tick_failure is None:
            self._failed_since = self._clock.monotonic()
        self._failed_ticks += 1
        if failure == self._tick_failure:
            return False
        self._tick_failure = failure
        log.exception("sweep_tick_failed", engine="E4", failed_ticks=self._failed_ticks)
        return True

    def _tick_recovered(self) -> None:
        if self._tick_failure is None:
            return
        log.info("sweep_tick_recovered", engine="E4", failed_ticks=self._failed_ticks,
                 failed_s=round(self._clock.monotonic() - self._failed_since, 3))
        self._tick_failure = None
        if self._failing is not None:
            self._failing = self._failing._replace(still=False)
        self._failed_ticks = 0

    def _hand(self, worker: Lost) -> None:
        """Give a lost worker to recovery. Should that fail, the row is lost and its job neither alive nor
        recovered: the pass takes it once the grace has passed (D-224)."""
        try:
            self._on_lost(worker)
        except Exception as exc:  # noqa: BLE001 (the sweep goes on; the pass is the backstop)
            failure = failure_key(exc)
            if failure != self._hand_failure:
                self._hand_failure = failure
                log.exception("sweep_hand_failed", engine="E4", attempt_id=worker.attempt_id, job_id=worker.job_id)
        else:
            self._hand_failure = None

    def _count(self, now: float, count: int) -> None:
        self._losses.extend([now] * count)
        while self._losses and self._losses[0] <= now - LOSSES_WINDOW_S:
            self._losses.popleft()
        if len(self._losses) <= LOSSES_ALERTED:
            return
        if self._alerted_at is not None and now - self._alerted_at < LOSSES_WINDOW_S:
            return
        self._alerted_at = now
        count = len(self._losses)
        log.error("workers_lost", engine="E4", count=count, window_s=LOSSES_WINDOW_S)
        try:
            engines().e4.publish({"type": "alert", "kind": "workers_lost", "job_id": None,
                                  "detail": f"{count} workers lost within {LOSSES_WINDOW_S:g} s"})
        except Exception:  # noqa: BLE001 (the ERROR line above stands; the sweep goes on)
            log.exception("workers_lost_alert_failed", engine="E4")

    def _pass(self) -> None:
        try:
            self._on_pass()
        except Exception as exc:  # noqa: BLE001 (D-224: a failed pass never ends the sweep; logged once per change)
            failure = failure_key(exc)
            if failure != self._pass_failure:
                self._pass_failure = failure
                log.exception("sweep_pass_failed", engine="E4")
            return
        self._pass_failure = None
