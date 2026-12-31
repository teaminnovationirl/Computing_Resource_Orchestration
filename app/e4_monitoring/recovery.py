"""E4's recovery (plan 10.6, slice E4-6) and the reconciliation at startup (plan 10.7, slice E4-7); D-222 to D-224;
decisions 3, 5, 6 and 8 of the E4-5+6+7 plan.

recover() takes back the job of a lost worker: it stops and confirms what is left of it (message 9), ends the job as a
lost worker's, releases what the job holds (message 10) and requeues it while retries remain (message 11), in that
order and never inside a transaction (invariants 3 and 4). Recovery runs it on 4 threads (plan 17.2), one recover a
job at a time, and keeps one that raised for the next pass (decision 5). RecoveryPass, which the sweep starts every
30 s once it has run the grace without a stall (D-224), recovers the ended jobs that still hold an allocation and the
allocated or running jobs with no live worker, both past the grace, and runs the kept recovers again.

A recover acts on the job as its caller read it. Only a requeue lets a job start another attempt, and each requeue
adds one to retry_count, so recover() first checks that retry_count is still the one the caller read: a recover
decided before a requeue never stops the attempt that came after it.

reconcile() runs once at startup, before anything else touches a job, and settles what the old process left: its
workers are lost, and each job left mid-way is recovered as plan 10.7's table says.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final, Literal

from app.common.clock import Clock, RealClock
from app.common.db import assert_outside_tx, retrying, tx
from app.common.errors import NotFound, StopNotConfirmed
from app.common.logging import log
from app.common.ports import engines
from app.config import Config
from app.e4_monitoring.liveness import Liveness, Lost, failure_key, first_line
from app.e4_monitoring.state import JobState, transition

THREADS: Final = 4  # plan 17.2
GRACE_S: Final = 180.0  # decision 5, a proposal: above E1's longest hold of a claimed attempt (stop 12 s, the 60 s
# save window, its last try's 30 s pool wait, the reopen) and of a release (92 s)
REASON_LOST: Final = "worker lost"  # the sweep's mark
REASON_STUCK: Final = "no live worker"  # the pass, past the grace
REASON_LEAK: Final = "allocation leak"  # the pass: an ended job still holding its allocation
_CLOCK: Final = RealClock()

RECOVER_FAILING_S: Final = 60.0  # a proposal (the owner's answers of 2026-12-05): recover_failing once a job's
# recover has kept raising this long

Outcome = Literal["requeued", "retries_used_up", "released", "nothing_held", "requeued_since", "no_job"]

_RETRIES: Final = "SELECT retry_count FROM jobs WHERE job_id = %s"
_LOCK_JOB: Final = "SELECT state FROM jobs WHERE job_id = %s FOR UPDATE"
# The job's last end: only E4 ends a job as a lost worker's (E1 saves every other end; E2 cancels only queued jobs).
_LAST_END: Final = ("SELECT actor FROM job_state_history WHERE job_id = %s "
                    "AND to_state IN ('completed', 'failed', 'cancelled') ORDER BY event_id DESC LIMIT 1")
_HELD_BY_ENDED: Final = frozenset({"completed", "failed", "cancelled"})
# The pass's two reads (D-224), each against one clock_timestamp(): a job's last state change is its last history row,
# found backwards through history_job_idx. Leaks start from the open allocations (allocations_one_open_uk); stuck jobs
# from the allocated and running ones (jobs_state_idx), so both are bounded by the capacity.
_LEAKS: Final = (
    "WITH tick AS (SELECT clock_timestamp() - make_interval(secs => %(grace)s) AS cutoff) "
    "SELECT a.job_id, j.retry_count, j.state FROM tick, allocations a JOIN jobs j ON j.job_id = a.job_id "
    "CROSS JOIN LATERAL (SELECT h.at FROM job_state_history h WHERE h.job_id = a.job_id "
    "ORDER BY h.event_id DESC LIMIT 1) last "
    "WHERE a.status = 'open' AND j.state IN ('completed', 'failed', 'cancelled') AND last.at < tick.cutoff "
    "ORDER BY a.job_id")
_STUCK: Final = (
    "WITH tick AS (SELECT clock_timestamp() - make_interval(secs => %(grace)s) AS cutoff) "
    "SELECT j.job_id, j.retry_count, j.state, a.attempt_id, w.status FROM tick, jobs j "
    "LEFT JOIN attempts a ON a.job_id = j.job_id AND a.ended_at IS NULL "
    "LEFT JOIN worker_liveness w ON w.attempt_id = a.attempt_id "
    "CROSS JOIN LATERAL (SELECT h.at FROM job_state_history h WHERE h.job_id = j.job_id "
    "ORDER BY h.event_id DESC LIMIT 1) last "
    "WHERE j.state IN ('allocated', 'running') AND w.status IS DISTINCT FROM 'alive' "
    "AND greatest(last.at, w.last_beat_at) < tick.cutoff ORDER BY j.job_id")

Leak = tuple[int, int, str]  # job_id, retry_count, state
Stuck = tuple[int, int, str, int | None, str | None]  # job_id, retry_count, state, open attempt, its liveness status


def recover(job_id: int, reason: str, retries: int, stopped: Callable[[], object] = lambda: None) -> Outcome:
    """Plan 10.6, outside every transaction; returns the outcome, also logged on the recovered line with its ms.
    retries is the job's retry_count as the caller read it: if it has changed, the job was requeued since and this
    recover does nothing (requeued_since). stopped is called once the stop is confirmed.

    First e1.stop(), which returns once the job's processes are stopped and confirmed and its open attempt closed;
    StopNotConfirmed raises, with nothing released or requeued (invariant 4), and Recovery logs and alerts it.
    Then one tx("E4") locks the job: a running job moves to failed, an allocated one to cancelled as not started
    (D-04), both by E4 with reason. Then e3.release(), unless the job is released already. Then e2.requeue(), only when
    the job's last end is E4's, made now or by an earlier recover (decision 3): a job whose end E1 saved is released
    and never run again. requeue() answering False (FR-14's retries used up) is logged as retries_used_up. A queued or
    admitted job holds nothing: nothing_held. Any other error raises, for Recovery to keep."""
    assert_outside_tx("recover")
    start = _CLOCK.monotonic()
    found = retrying(partial(_retries_of, job_id))
    if found is None:
        log.error("recover_no_job", engine="E4", job_id=job_id, reason=reason)
        return "no_job"
    if found != retries:
        return _done(job_id, reason, start, "requeued_since", None, retries=retries, retries_now=found)
    engines().e1.stop(job_id)
    stopped()
    state, own_end = retrying(partial(_end, job_id, reason))
    outcome: Outcome
    if state in ("queued", "admitted"):
        outcome = "nothing_held"
    else:
        if state != "released":
            engines().e3.release(job_id)
        if not own_end:
            outcome = "nothing_held" if state == "released" else "released"
        elif engines().e2.requeue(job_id):
            outcome = "requeued"
        else:
            log.info("retries_used_up", engine="E4", job_id=job_id, retries=retries)
            outcome = "retries_used_up"
    return _done(job_id, reason, start, outcome, state)


def _retries_of(job_id: int) -> int | None:
    with tx("E4") as t:
        row = t.execute(_RETRIES, (job_id,)).fetchone()
    return None if row is None else int(row[0])


def _end(job_id: int, reason: str) -> tuple[JobState, bool]:
    """One tx("E4") of recover(): the job's row locked, then a running job failed and an allocated one cancelled as not
    started (D-04), each with expected= (D-65). Returns the state found and whether the job's last end is E4's."""
    with tx("E4") as t:
        row = t.execute(_LOCK_JOB, (job_id,)).fetchone()
        if row is None:
            raise NotFound(f"job {job_id}")
        state: JobState = row[0]
        if state == "running":
            transition(t, job_id, "failed", "E4", reason, expected="running")
            return state, True
        if state == "allocated":
            transition(t, job_id, "cancelled", "E4", f"not started: {reason}", expected="allocated")
            return state, True
        if state in _HELD_BY_ENDED or state == "released":
            last = t.execute(_LAST_END, (job_id,)).fetchone()
            return state, last is not None and last[0] == "E4"
        return state, False


def _done(job_id: int, reason: str, start: float, outcome: Outcome, state: str | None, **fields: object) -> Outcome:
    log.info("recovered", engine="E4", job_id=job_id, reason=reason, state=state, outcome=outcome,
             ms=round((_CLOCK.monotonic() - start) * 1000, 1), **fields)
    return outcome


def _alert(kind: str, job_id: int | None, detail: str | None = None) -> None:
    """An alert for staff, shaped as plan 10.6's (with a detail when given), outside every transaction. A failing hub
    is logged; the ERROR line logged before it stands."""
    event: dict[str, object] = {"type": "alert", "kind": kind, "job_id": job_id}
    if detail is not None:
        event["detail"] = detail
    _publish(event)


def _over(kind: str, job_id: int) -> None:
    """The end of a job's alert (slice C-1c); without such an alert it changes nothing."""
    _publish({"type": "alert_over", "kind": kind, "job_id": job_id})


def _publish(event: dict[str, object]) -> None:
    try:
        engines().e4.publish(event)
    except Exception:  # noqa: BLE001 (the ERROR line stands; recovery goes on)
        log.exception("alert_failed", engine="E4", type=event["type"], kind=event["kind"], job_id=event["job_id"])


class Recovery:
    """The recovery executor (plan 17.2), one per process: C-1 builds it before the reconciliation at startup and shuts
    it down once the sweep has stopped. A job has at most one recover in flight. A recover that raised, its stop not
    confirmed included, is kept with its reason and retry_count for the next pass (decision 5, E46-CR-1), and alerted
    once a job (the owner's answers of 2026-12-05). The pass runs here too, one at a time. A job's entries go once its
    recover returns (D-157). The clock times recover_failing; C-1 leaves the real one."""

    def __init__(self, *, threads: int = THREADS, clock: Clock = _CLOCK) -> None:
        self._executor = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="e4-recovery")
        self._clock = clock
        self._lock = threading.Lock()  # a leaf: never held across I/O
        self._changed = threading.Condition(self._lock)
        self._in_flight: set[int] = set()
        self._kept: dict[int, tuple[str, int]] = {}  # job_id: (reason, retries) of a recover that raised
        self._failures: dict[int, tuple[str, str]] = {}  # job_id: the last failure of its kept recover
        self._raising_since: dict[int, float] = {}  # job_id: when its kept recover first raised, on the clock
        self._alerted: set[tuple[str, int]] = set()  # (kind, job_id) alerted since the job's recover last returned
        self._stopped: set[int] = set()  # jobs whose stop a try since then has confirmed
        self._pass_in_flight = False
        self._pass_failure: tuple[str, str] | None = None  # touched only by the one pass in flight
        self._pass_ran_at: float | None = None  # when the last pass ended, on the clock
        self._failed_passes = 0
        self._began: dict[int, float] = {}  # job_id: when its running recover began, on the clock
        self._closed = False

    @property
    def closed(self) -> bool:
        """shutdown() has begun: nothing is recovered any more."""
        return self._closed

    def pass_ran_at(self) -> float | None:
        """When a pass last ended, failed ones too; None before the first. One that hangs has not ended (C-1c)."""
        return self._pass_ran_at

    def failed_passes(self) -> int:
        """How many passes in a row have failed (C-1c)."""
        return self._failed_passes

    def longest_recover(self) -> tuple[int, float] | None:
        """The job whose recover has run longest and when that began; None while none runs. One that waits for a thread
        does not run yet (C-1c)."""
        with self._lock:
            return min(self._began.items(), key=lambda entry: entry[1], default=None)

    def submit(self, job_id: int, reason: str, retries: int) -> bool:
        """recover() on the executor; never blocks. False, with nothing done, while the job's recover is in flight, or
        after shutdown()."""
        with self._lock:
            if self._closed or job_id in self._in_flight:
                return False
            self._in_flight.add(job_id)
        try:
            self._executor.submit(self._recover, job_id, reason, retries)
        except RuntimeError:  # the executor shut down meanwhile
            self._settle(lambda: self._in_flight.discard(job_id))
            return False
        return True

    def on_lost(self, worker: Lost) -> bool:
        """The sweep's on_lost: the lost worker's job, with the retry_count read with its mark."""
        return self.submit(worker.job_id, REASON_LOST, worker.retries)

    def in_flight(self, job_id: int) -> bool:
        with self._lock:
            return job_id in self._in_flight

    def in_flight_jobs(self) -> list[int]:
        with self._lock:
            return sorted(self._in_flight)

    def kept(self) -> dict[int, tuple[str, int]]:
        """The recovers that raised, or whose stop was not confirmed, and wait for the next pass: job_id to (reason,
        retries)."""
        with self._lock:
            return dict(self._kept)

    def retry_kept(self) -> int:
        """Submit again every kept recover that is not in flight; returns how many were submitted."""
        with self._lock:
            kept = list(self._kept.items())
        return sum(self.submit(job_id, reason, retries) for job_id, (reason, retries) in kept)

    def submit_pass(self, run: Callable[[], object]) -> bool:
        """The pass on the executor, since the sweep that starts it must not block; never blocks. False while a pass is
        in flight, or after shutdown(). A failing pass is logged when its failure starts or changes."""
        with self._lock:
            if self._closed or self._pass_in_flight:
                return False
            self._pass_in_flight = True
        try:
            self._executor.submit(self._pass, run)
        except RuntimeError:  # the executor shut down meanwhile
            self._settle(self._pass_ended)
            return False
        return True

    def wait_idle(self, timeout: float) -> bool:
        """True once no recover and no pass is in flight, waiting up to timeout real seconds."""
        with self._changed:
            return self._changed.wait_for(lambda: not self._in_flight and not self._pass_in_flight, timeout)

    def shutdown(self, timeout: float) -> bool:
        """Refuse new work, wait up to timeout real seconds for the work in flight, then drop what has not started:
        those jobs are left as they are, for the next pass or the reconciliation at the next start. True when all of
        it ended in time."""
        with self._lock:
            self._closed = True
        idle = self.wait_idle(timeout)
        self._executor.shutdown(wait=False, cancel_futures=True)
        if not idle:
            log.warning("recovery_shutdown_timeout", engine="E4", timeout_s=timeout, in_flight=self.in_flight_jobs())
        return idle

    def _recover(self, job_id: int, reason: str, retries: int) -> None:
        with self._lock:
            self._began[job_id] = self._clock.monotonic()
        try:
            outcome = recover(job_id, reason, retries, partial(self._stopped.add, job_id))
        except Exception as exc:  # noqa: BLE001 (decision 5: kept for the next pass, logged once per change)
            self._failed(job_id, reason, retries, exc)
        else:
            with self._lock:
                self._kept.pop(job_id, None)
                self._failures.pop(job_id, None)
                self._raising_since.pop(job_id, None)
                ours = ("stop_not_confirmed", job_id) in self._alerted or job_id in self._stopped
                self._stopped.discard(job_id)
                self._alerted -= {(kind, job_id) for kind in ("stop_not_confirmed", "recover_failing")}
            # E1's supervisor raises it too, so it ends with every stop, one of an earlier try of this recover included; but a
            # recover from before the job was requeued stopped nothing, and the job's new attempt may still run.
            if ours or outcome != "requeued_since":
                _over("stop_not_confirmed", job_id)
            _over("recover_failing", job_id)
        finally:
            self._settle(partial(self._recover_ended, job_id))

    def _failed(self, job_id: int, reason: str, retries: int, exc: Exception) -> None:
        """A recover that did not finish, kept for the next pass: a released job is in no pass query, so only this
        entry tries it again (E46-CR-1). Its ERROR line is written when its failure starts or changes: a stop not
        confirmed as stop_not_confirmed, any other raise as recover_failed with its traceback (called inside the
        except). Each kind is alerted once until the job's recover returns (the owner's answers of 2026-12-05):
        stop_not_confirmed at once, recover_failing once its raises have gone on for RECOVER_FAILING_S."""
        unstopped = isinstance(exc, StopNotConfirmed)
        kind = "stop_not_confirmed" if unstopped else "recover_failing"
        failure = failure_key(exc)
        now = self._clock.monotonic()
        with self._lock:
            self._kept[job_id] = (reason, retries)
            changed = self._failures.get(job_id) != failure
            self._failures[job_id] = failure
            failing_s = 0.0 if unstopped else now - self._raising_since.setdefault(job_id, now)
            alert = (unstopped or failing_s >= RECOVER_FAILING_S) and (kind, job_id) not in self._alerted
            if alert:
                self._alerted.add((kind, job_id))
        if changed and unstopped:
            log.error("stop_not_confirmed", engine="E4", job_id=job_id, reason=reason, error=str(exc))
        elif changed:
            log.exception("recover_failed", engine="E4", job_id=job_id, reason=reason, retries=retries)
        why = f"{type(exc).__qualname__}: {first_line(exc)}"
        if alert and not unstopped:
            log.error("recover_failing", engine="E4", job_id=job_id, reason=reason, retries=retries,
                      failing_s=round(failing_s, 1), error=why)
        if alert:
            _alert(kind, job_id, why)

    def _recover_ended(self, job_id: int) -> None:
        self._in_flight.discard(job_id)
        self._began.pop(job_id, None)

    def _pass(self, run: Callable[[], object]) -> None:
        try:
            run()
        except Exception as exc:  # noqa: BLE001 (D-224: the next pass runs in 30 s; logged once per change)
            self._failed_passes += 1
            failure = failure_key(exc)
            if failure != self._pass_failure:
                self._pass_failure = failure
                log.exception("recovery_pass_failed", engine="E4")
        else:
            self._failed_passes = 0
            self._pass_failure = None
        finally:
            self._pass_ran_at = self._clock.monotonic()
            self._settle(self._pass_ended)

    def _pass_ended(self) -> None:
        self._pass_in_flight = False

    def _settle(self, change: Callable[[], object]) -> None:
        with self._changed:
            change()
            self._changed.notify_all()


class RecoveryPass:
    """D-224's pass (decision 5). The sweep calls start() every 30 s once it has run grace_s without a stall, and the
    pass runs on the recovery executor. Past the grace (from the job's last state change, or its worker's last beat
    when later): an ended job that still holds an allocation is alerted (allocation_leak) and recovered, which
    releases it; an allocated or running job whose open attempt has no alive row is alerted (job_stuck) and recovered
    as a lost worker. A closed row is first taken (closed to lost), so a give-back that comes late has exactly one
    winner (D-08); alive rows are the sweep's. Jobs in flight are left alone. Each job is alerted once while the pass
    finds it. Then the kept recovers run again."""

    def __init__(self, recovery: Recovery, liveness: Liveness, *, grace_s: float = GRACE_S) -> None:
        self._recovery = recovery
        self._liveness = liveness
        self._grace_s = grace_s
        self._alerted: set[tuple[str, int]] = set()  # (kind, job_id); touched only by the one pass in flight

    def start(self) -> bool:
        """The sweep's on_pass: the pass on the executor, unless one is in flight. Never blocks."""
        return self._recovery.submit_pass(self.run)

    def run(self) -> None:
        """One pass on the calling thread. A database error raises, and the next pass runs in 30 s."""
        leaks, stuck = retrying(self._read)
        found: set[tuple[str, int]] = set()
        submitted = 0
        for job_id, retries, state in leaks:
            found.add(("allocation_leak", job_id))
            if self._recovery.in_flight(job_id):
                continue
            self._alert_once("allocation_leak", job_id, state=state)
            submitted += self._recovery.submit(job_id, REASON_LEAK, retries)
        for job_id, retries, state, attempt_id, status in stuck:
            found.add(("job_stuck", job_id))
            if self._recovery.in_flight(job_id):
                continue
            if status == "closed" and attempt_id is not None and not self._liveness.take_closed(attempt_id):
                continue  # E1 gave the end back first: the row is alive again, and the sweep's
            self._alert_once("job_stuck", job_id, state=state, attempt_id=attempt_id, status=status)
            submitted += self._recovery.submit(job_id, REASON_STUCK, retries)
        kept = self._recovery.retry_kept()
        if self._alerted - found:  # one whose recover ended the job but has not yet released or requeued it goes on
            unsettled = {*self._recovery.kept(), *self._recovery.in_flight_jobs()}
            found |= {(kind, job_id) for kind, job_id in self._alerted if job_id in unsettled}
        for kind, job_id in sorted(self._alerted - found):
            _over(kind, job_id)
        self._alerted &= found
        if leaks or stuck or kept:
            log.info("recovery_pass", engine="E4", leaks=len(leaks), stuck=len(stuck), submitted=submitted, kept=kept)

    def _read(self) -> tuple[list[Leak], list[Stuck]]:
        with tx("E4") as t:
            leaks: list[Leak] = [(r[0], r[1], r[2]) for r in t.execute(_LEAKS, {"grace": self._grace_s}).fetchall()]
            stuck: list[Stuck] = [(r[0], r[1], r[2], r[3], r[4])
                                  for r in t.execute(_STUCK, {"grace": self._grace_s}).fetchall()]
        return leaks, stuck

    def _alert_once(self, kind: str, job_id: int, **fields: object) -> None:
        if (kind, job_id) in self._alerted:
            return
        self._alerted.add((kind, job_id))
        log.error(kind, engine="E4", job_id=job_id, grace_s=self._grace_s, **fields)
        _alert(kind, job_id)


# ---- the reconciliation at startup (plan 10.7, slice E4-7) ------------------------------------------------------------

RECONCILE_WAIT_S: Final = 300.0  # a proposal: startup waits this long for its recovers (4 threads; with E1-3's
# containers a stop and its confirmation take 12 s at most)
REASON_ADMITTED: Final = "reconcile: restart"  # plan 10.7
REASON_AT_RESTART: Final[dict[str, str]] = {  # plan 10.7's reasons; the last is the requeue's, decision 3
    "allocated": "restart before start", "running": "worker lost at restart", "ended": "restart before release",
    "released": "restart before requeue"}
_PAYLOAD_NAME: Final = re.compile(r"[0-9a-f]{32}")  # what E2's submit names a payload folder: payloads/<32 hex>
_INVARIANTS_SQL: Final = Path(__file__).resolve().parents[2] / "db" / "invariants.sql"
_remove_tree: Callable[[Path], None] = shutil.rmtree  # a test counts the removals

# An exam inside its window, and any evaluation that somebody sits now (E2-8): a practice evaluation is open for years, and
# a restart is no news in one that nobody sits.
_LIVE_SESSIONS: Final = ("WITH tick AS (SELECT clock_timestamp() AS now) SELECT s.lab_session_id, s.kind "
                         "FROM tick, lab_sessions s WHERE s.status = 'published' AND ((s.kind = 'exam' "
                         "AND s.opens_at <= tick.now AND tick.now < s.closes_at) OR s.lab_session_id IN (SELECT "
                         "t.lab_session_id FROM sittings t WHERE t.ended_at IS NULL AND t.deadline > clock_timestamp())) "
                         "ORDER BY s.lab_session_id")
# A closed row of an ended attempt is a normal end (close_worker() on done, oom, error or the deadline): left as it is.
_LOSE_WORKERS: Final = ("UPDATE worker_liveness w SET status = 'lost' FROM attempts a WHERE a.attempt_id = w.attempt_id "
                        "AND (w.status = 'alive' OR (w.status = 'closed' AND a.ended_at IS NULL)) "
                        "RETURNING w.attempt_id")
_ADMITTED: Final = "SELECT job_id FROM jobs WHERE state = 'admitted' ORDER BY job_id"
_HOLDING: Final = ("SELECT job_id, state, retry_count FROM jobs WHERE state IN ('allocated', 'running') "
                   "ORDER BY job_id")
_ENDED_HOLDING: Final = ("SELECT a.job_id, j.retry_count FROM allocations a JOIN jobs j ON j.job_id = a.job_id "
                         "WHERE a.status = 'open' AND j.state IN ('completed', 'failed', 'cancelled') "
                         "ORDER BY a.job_id")
# Every released job is read once at startup (the restart may have come between a release and its requeue): the
# retries left first, then the last end through history_job_idx.
_RELEASED_LOST: Final = ("SELECT j.job_id, j.retry_count FROM jobs j CROSS JOIN LATERAL ("
                         "SELECT h.actor FROM job_state_history h WHERE h.job_id = j.job_id "
                         "AND h.to_state IN ('completed', 'failed', 'cancelled') ORDER BY h.event_id DESC LIMIT 1) last "
                         "WHERE j.state = 'released' AND j.retry_count < %(max_retries)s AND last.actor = 'E4' "
                         "ORDER BY j.job_id")
_PAYLOAD_PATHS: Final = "SELECT payload_path FROM jobs"


@dataclass(frozen=True)
class _Found:
    admitted: list[int]
    recover: dict[str, list[tuple[int, int]]]  # a row of plan 10.7's table: (job_id, retry_count) of each job


def reconcile(recovery: Recovery, config: Config, *, wait_s: float = RECONCILE_WAIT_S) -> dict[str, int]:
    """Plan 10.7, once at startup. C-1 calls it in the lifespan's startup, before E2's rebuild(), before any loop
    starts and before uvicorn takes a request (a submit in progress owns a payload folder that no job names yet).
    Returns the counts that the reconcile_done line logs with its ms.

    An evaluation under way is an ERROR line and an alert, restart_during_evaluation (decision 8). Jobs that the last
    stop cut off, or a broken rule, are one alert, server_restarted (slice C-1c). Every alive worker row, and every closed
    row of an open attempt, is lost: no supervisor outlives a restart (E47-CR-1). Then plan 10.7's table, one transaction
    per job: an admitted job goes back to queued, by E4 (no allocation can exist); every allocated or running job is recovered as
    a lost worker's; an ended job that holds an allocation is recovered, which releases it and requeues it only if its
    end is E4's (decision 3); a released job whose end is E4's, with retries left, is recovered, which requeues it (the
    restart came between its release and its requeue). The recovers run on the executor, and reconcile() waits up to
    wait_s real seconds for them: those still running then are counted as unfinished and go on, and those that raised
    are kept for the pass. Then the payload folders that no job names are removed, and both queries of
    db/invariants.sql run, each row they return an ERROR line. Plan 10.7's container row is E1-3's (decision 6).
    A database error raises, and so does a db/invariants.sql that cannot be read: C-1 does not start. Either is logged
    first, as reconcile_failed with the counts so far, since uvicorn logs a failed startup only to its own stderr
    (E47-SF-1)."""
    assert_outside_tx("reconcile")
    start = _CLOCK.monotonic()
    counts: dict[str, int] = {}
    try:
        _evaluation_alerts(retrying(_live_sessions))
        counts["workers_lost"] = retrying(_lose_workers)
        found = retrying(partial(_found, config.max_retries))
        for job_id in found.admitted:
            retrying(partial(_back_to_queued, job_id))
        counts["admitted"] = len(found.admitted)
        for row, jobs in found.recover.items():
            for job_id, retries in jobs:
                recovery.submit(job_id, REASON_AT_RESTART[row], retries)
            counts[row] = len(jobs)
        if not recovery.wait_idle(wait_s):
            log.error("reconcile_wait_timeout", engine="E4", wait_s=wait_s, in_flight=recovery.in_flight_jobs())
        counts["unfinished"] = len(recovery.in_flight_jobs())
        counts["kept"] = len(recovery.kept())
        counts["payloads_removed"], counts["payloads_left"] = _payload_orphans(config.data_dir)
        broken = _violations()
        counts["violations"] = len(broken)
    except Exception:  # logged and raised: C-1 does not start (E47-SF-1)
        log.exception("reconcile_failed", engine="E4", ms=round((_CLOCK.monotonic() - start) * 1000, 1),
                      in_flight=recovery.in_flight_jobs(), **counts)
        raise
    log.info("reconcile_done", engine="E4", ms=round((_CLOCK.monotonic() - start) * 1000, 1), **counts)
    _restarted(counts, broken)
    return counts


def _restarted(counts: dict[str, int], broken: list[str]) -> None:
    """server_restarted (slice C-1c), only when the last stop cut jobs off or a rule is broken: a planned restart with
    nothing running says nothing."""
    cut = [f"{counts[row]} {row}" for row in ("admitted", *REASON_AT_RESTART) if counts[row]]
    left = counts["unfinished"] + counts["kept"]  # no kept one is under way again before the first pass
    rest = f", of which {left} {'is' if left == 1 else 'are'} not settled yet" if left else ""
    parts = [*([f"jobs cut off: {', '.join(cut)}{rest}"] if cut else []),
             *([f"broken rules: {', '.join(sorted(set(broken)))}"] if broken else [])]
    if parts:
        log.warning("server_restarted", engine="E4", detail="; ".join(parts))
        _alert("server_restarted", None, "; ".join(parts))


def _live_sessions() -> list[tuple[int, str]]:
    with tx("E4") as t:
        return [(row[0], row[1]) for row in t.execute(_LIVE_SESSIONS).fetchall()]


def _evaluation_alerts(live: list[tuple[int, str]]) -> None:
    for session_id, kind in live:
        log.error("restart_during_evaluation", engine="E4", lab_session_id=session_id, kind=kind)
        _alert("restart_during_evaluation", None, f"the server restarted while lab session {session_id} ({kind}) was open")


def _lose_workers() -> int:
    with tx("E4") as t:
        return len(t.execute(_LOSE_WORKERS).fetchall())


def _found(max_retries: int) -> _Found:
    with tx("E4") as t:
        admitted = [row[0] for row in t.execute(_ADMITTED).fetchall()]
        holding = t.execute(_HOLDING).fetchall()
        ended = [(row[0], row[1]) for row in t.execute(_ENDED_HOLDING).fetchall()]
        released = [(row[0], row[1]) for row in t.execute(_RELEASED_LOST, {"max_retries": max_retries}).fetchall()]
    return _Found(admitted, {"allocated": [(row[0], row[2]) for row in holding if row[1] == "allocated"],
                             "running": [(row[0], row[2]) for row in holding if row[1] == "running"],
                             "ended": ended, "released": released})


def _back_to_queued(job_id: int) -> None:
    with tx("E4") as t:
        transition(t, job_id, "queued", "E4", REASON_ADMITTED, expected="admitted")


def _payload_orphans(data_dir: Path) -> tuple[int, int]:
    """Remove each folder DATA_DIR/payloads/<32 hex> that no job names (a crash between the payload write and its
    COMMIT, or a folder kept after submit_commit_unknown whose job did not commit); returns (removed, left). Every
    other entry (another name, a file, a link of any kind) is left and logged, and no link is followed. Linear in the
    jobs (one read) and the entries, then in the files of each folder removed."""
    root = data_dir / "payloads"
    try:
        found = root.lstat()
    except FileNotFoundError:
        log.error("payloads_missing", engine="E4", path=str(root))
        return 0, 0
    if _kind(found) != "folder" or root.resolve().parent != data_dir.resolve():
        log.error("payloads_not_a_folder", engine="E4", path=str(root), kind=_kind(found))
        return 0, 0
    named = retrying(_payload_paths)
    with os.scandir(root) as listing:
        entries = [(entry.name, Path(entry.path)) for entry in listing]
    removed = left = 0
    for name, path in entries:
        kind = _kind(path.lstat())
        if kind != "folder" or not _PAYLOAD_NAME.fullmatch(name):
            left += 1
            log.warning("payload_left", engine="E4", name=name, kind=kind)
        elif f"payloads/{name}" not in named:
            try:
                _remove_tree(path)
            except OSError as exc:
                left += 1
                log.warning("payload_orphan_not_removed", engine="E4", name=name, error=str(exc))
            else:
                removed += 1
                log.info("payload_orphan_removed", engine="E4", name=name)
    return removed, left


def _payload_paths() -> set[str]:
    with tx("E4") as t:
        return {row[0] for row in t.execute(_PAYLOAD_PATHS).fetchall()}


def _kind(found: os.stat_result) -> str:
    """A link (a junction of Windows shows as a reparse tag: Python 3.11 has no is_junction()), a folder or a file."""
    if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):
        return "link"
    return "folder" if stat.S_ISDIR(found.st_mode) else "file"


def _violations() -> list[str]:
    """Both queries of db/invariants.sql (plan 10.7), each row an ERROR line; returns the rule each row breaks."""
    queries = _named_queries(_INVARIANTS_SQL.read_text(encoding="utf-8"))
    broken: list[str] = []
    with tx("E4") as t:
        for name in ("invariants", "leaks"):
            for row in t.execute(queries[name]).fetchall():
                broken.append(str(row[0]))
                log.error("reconcile_violation", engine="E4", query=name, check=row[0], subject=row[1], detail=row[2])
    return broken


def _named_queries(text: str) -> dict[str, bytes]:
    """The queries of db/invariants.sql by name, split at their '-- name:' lines. RuntimeError if one is missing."""
    queries: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("-- name:"):
            current = queries.setdefault(line.removeprefix("-- name:").strip(), [])
        elif current is not None:
            current.append(line)
    missing = {"invariants", "leaks"} - queries.keys()
    if missing:
        raise RuntimeError(f"{_INVARIANTS_SQL} has no query named {', '.join(sorted(missing))}")
    return {name: "\n".join(lines).encode() for name, lines in queries.items()}
