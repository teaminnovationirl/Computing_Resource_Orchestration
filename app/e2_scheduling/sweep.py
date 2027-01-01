"""SittingSweep (slice E2-8, docs/plans/E2-8.md section 4): the one thread that ends what its time has ended. It looks when it
starts, every TICK_S and when a sitting ends:

1. One read: which lab evaluations run or have just ended, and whether practice sittings or queued Runs wait for it. The
   exams come first, the Runs last: they alone need E2's lock, which may be held for long.
2. settle() for each such evaluation, a transaction of its own: an outage is noted, and the sittings whose time is up end.
3. Once the server was up for CASES_AFTER_S after the last sitting of an exam, its hidden cases come out.
4. Expired practice sittings end, PRACTICE_BATCH a transaction.
5. The queued Runs of ended sittings go, whoever ended them, so a crash in between leaves none; their Submits stay.

CASES_AFTER_S is counted on this process's own clock, while it looks: in those minutes a teacher may still undo End now, extend
the class or give time back, and cannot while the server is gone. So a restart, a tick that comes late and one that fails begin
them again, and so does another end: End now that was undone and pressed again between two ticks.
"""
from __future__ import annotations

import threading
from datetime import datetime
from functools import partial
from typing import Final, NamedTuple, Protocol

from app.common.clock import Clock
from app.common.db import retrying, tx
from app.common.logging import log
from app.common.types import Failing
from app.e2_scheduling.controls import close_sittings, release_cases, settle, tell_all
from app.e2_scheduling.evaluations import record

TICK_S: Final = 30.0
CASES_AFTER_S: Final = 900.0
PRACTICE_BATCH: Final = 200

# An exam nobody sat is never over here: its teacher may still move it (choice C). One with an outage that nobody has answered
# waits for its teacher (A). served_until gets its last value after the end.
_NEEDS: Final = """
SELECT 'exam', s.lab_session_id,
       w.open OR s.closes_at > c.now OR s.served_until IS NULL OR s.served_until < s.closes_at,
       s.closes_at <= c.now AND s.down_from IS NULL AND w.sat AND NOT w.writing, greatest(s.closes_at, w.last_end)
  FROM (SELECT clock_timestamp() AS now) c
  JOIN lab_sessions s ON s.kind = 'exam' AND s.status = 'published' AND s.cases_released_at IS NULL AND s.opens_at <= c.now
 CROSS JOIN LATERAL (SELECT count(*) > 0 AS sat, count(*) FILTER (WHERE ended_at IS NULL) > 0 AS open,
                            count(*) FILTER (WHERE ended_at IS NULL AND deadline > c.now) > 0 AS writing,
                            max(coalesce(ended_at, deadline)) AS last_end
                       FROM sittings WHERE lab_session_id = s.lab_session_id) w
UNION ALL
SELECT 'practice', 0, true, false, NULL
 WHERE EXISTS (SELECT 1 FROM sittings WHERE ended_at IS NULL AND kind = 'practice' AND deadline <= clock_timestamp())
UNION ALL
SELECT 'runs', 0, true, false, NULL
 WHERE EXISTS (SELECT 1 FROM jobs j JOIN sittings s USING (sitting_id)
                WHERE j.state = 'queued' AND j.type_code = 'code_run' AND s.ended_at IS NOT NULL)
 ORDER BY 1, 2"""
_EXPIRED_PRACTICE: Final = (
    "SELECT sitting_id FROM sittings WHERE ended_at IS NULL AND kind = 'practice' AND deadline <= %s "
    "ORDER BY sitting_id LIMIT %s FOR NO KEY UPDATE")
_NOW: Final = "SELECT clock_timestamp()"
_ALL_ENDED: Final = "SELECT bool_and(ended_at IS NOT NULL) FROM sittings WHERE lab_session_id = %s"  # NULL: nobody sat


class Ended(Protocol):
    """What the sweep drives: E2Service."""

    @property
    def sitting_ended(self) -> threading.Event: ...

    def cancel_ended_runs(self) -> int: ...


class _Needs(NamedTuple):
    what: str            # exam, practice or runs
    lab_session_id: int
    look: bool           # settle() has something to do
    over: bool           # the cases may come out once CASES_AFTER_S has passed
    end: datetime | None  # an exam's last end, of its window or of a sitting


class _Over(NamedTuple):
    end: datetime | None
    since: float         # when this thread first saw it


class SittingSweep(threading.Thread):
    """main.py starts it after the admission loop and stops it before E4's sweep. Each thing it does is a transaction of its
    own, tried even when another one failed. A tick in which something failed is logged when the failure starts or changes,
    and never ends the thread."""

    def __init__(self, service: Ended, clock: Clock) -> None:
        super().__init__(name="e2-sitting-sweep", daemon=True)
        self._service = service
        self._clock = clock
        self._stopping = threading.Event()  # not _stop: threading.Thread has a method of that name
        self._over: dict[int, _Over] = {}   # each evaluation that is over and waits for its cases; only this thread's
        self._failure: tuple[str, str] | None = None  # of the failure last logged
        self._failed_ticks = 0
        self._failed_since = 0.0
        self._failing: Failing | None = None  # replaced whole, so another thread reads both fields of one moment

    def failing(self) -> Failing | None:
        """When a tick last failed, and whether none has succeeded since; None before the first failure."""
        return self._failing

    def stop(self, timeout: float) -> bool:
        """End the sweep: wake its wait, then wait up to timeout seconds for the transaction in progress. True once the
        thread has ended."""
        self._stopping.set()
        self._service.sitting_ended.set()
        self.join(timeout)
        if self.is_alive():
            log.warning("sitting_sweep_stop_timeout", engine="E2", timeout_s=timeout)
            return False
        return True

    def run(self) -> None:
        log.info("sitting_sweep_started", engine="E2", period_s=TICK_S, cases_after_s=CASES_AFTER_S)
        try:
            self._ticks()
        except BaseException:  # logged and re-raised: an error outside the guarded tick, or SystemExit
            log.exception("sitting_sweep_died", engine="E2")
            raise
        log.info("sitting_sweep_stopped", engine="E2")

    def _ticks(self) -> None:
        due = self._clock.monotonic()
        while True:
            self._service.sitting_ended.clear()  # before the tick, so an end during it starts the next one
            if self._stopping.is_set():          # and before this, or a stop that came between the two would wait for a tick
                return
            now = self._clock.monotonic()
            if now - due > TICK_S:
                log.warning("sitting_sweep_late", engine="E2", late_s=round(now - due, 3))
                self._over.clear()
            due = now + TICK_S
            self._tick(now)
            self._clock.wait(self._service.sitting_ended, max(0.0, due - self._clock.monotonic()))

    def _tick(self, now: float) -> None:
        try:
            needs = [_Needs(*row) for row in retrying(_needs)]
        except Exception as exc:  # noqa: BLE001 (section 20: a failed tick never ends the sweep; logged once per change)
            self._over.clear()
            self._failed(exc, 1)
            return
        before = self._over  # one that goes on again begins anew, also when it has ended again by now
        self._over = {one.lab_session_id: was if (was := before.get(one.lab_session_id)) is not None and was.end == one.end
                      else _Over(one.end, now) for one in needs if one.over}
        failures: list[Exception] = []
        for one in needs:
            if self._stopping.is_set():
                return
            try:
                self._do(one, now)
            except Exception as exc:  # noqa: BLE001 (the same; and it holds up no other evaluation)
                self._over.pop(one.lab_session_id, None)
                failures.append(exc)
        if failures:
            self._failed(failures[0], len(failures))
        else:
            self._recovered()

    def _do(self, one: _Needs, now: float) -> None:
        number = one.lab_session_id
        if one.what == "practice":
            while retrying(_end_practice) == PRACTICE_BATCH and not self._stopping.is_set():
                pass
        elif one.what == "runs":
            self._service.cancel_ended_runs()
        elif number in self._over and now - self._over[number].since >= CASES_AFTER_S:
            del self._over[number]  # released, or no longer over: then it begins anew
            retrying(partial(_release, number))
        elif one.look:
            retrying(partial(_settle, number))

    def _failed(self, exc: Exception, failures: int) -> None:
        """Called inside no except block, so the error goes along. A database error is keyed by its SQLSTATE, whose message
        varies (process ids, for one); others by message."""
        failure = (type(exc).__qualname__, getattr(exc, "sqlstate", None) or str(exc))
        self._failing = Failing(self._clock.monotonic(), True)
        if self._failure is None:
            self._failed_since = self._clock.monotonic()
        self._failed_ticks += 1
        if failure != self._failure:
            self._failure = failure
            try:
                raise exc
            except Exception:  # noqa: BLE001 (for its traceback in the line)
                log.exception("sitting_sweep_failed", engine="E2", failed_ticks=self._failed_ticks, failures=failures)

    def _recovered(self) -> None:
        if self._failure is None:
            return
        log.info("sitting_sweep_recovered", engine="E2", failed_ticks=self._failed_ticks,
                 failed_s=round(self._clock.monotonic() - self._failed_since, 3))
        self._failure = None
        if self._failing is not None:
            self._failing = self._failing._replace(still=False)
        self._failed_ticks = 0


def _needs() -> list[tuple[str, int, bool, bool, datetime | None]]:
    with tx("E2") as t:
        return t.execute(_NEEDS).fetchall()


def _settle(lab_session_id: int) -> None:
    with tx("E2") as t:
        settle(t, lab_session_id)


def _release(lab_session_id: int) -> None:
    """The hidden cases come out, unless a control was first: everything is asked again under the evaluation's lock."""
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        ended = t.execute(_ALL_ENDED, (lab_session_id,)).fetchone()
        if it.cases_out or it.closes_at > it.now or it.down_from is not None or ended is None or not ended[0]:
            return
        release_cases(t, it)
        record(t, lab_session_id, "cases_released", None)
        t.after_commit(partial(log.info, "cases_released", engine="E2", lab_session_id=lab_session_id))
        tell_all(t, it, "release")


def _end_practice() -> int:
    """Up to PRACTICE_BATCH practice sittings whose time is up, ended at their deadlines; how many."""
    with tx("E2") as t:
        clock = t.execute(_NOW).fetchone()
        if clock is None:
            raise RuntimeError("SELECT clock_timestamp() returned no row")
        ids = [row[0] for row in t.execute(_EXPIRED_PRACTICE, (clock[0], PRACTICE_BATCH)).fetchall()]
        if ids:
            close_sittings(t, ids, "deadline", None, clock[0])
        return len(ids)
