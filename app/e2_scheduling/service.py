"""E2 service (plan 8.1 with D-77, D-78 and D-80): submit() and the queue (E2-2, D-103 to D-105), the
admission cycle run_cycle() with capacity_changed() (E2-3, plan 8.3, D-116 to D-119), and requeue,
cancel_queued, pause and resume, set_policy, rebuild, the resync and queue_view (E2-4, plan 8.4, D-121 to
D-127), all on one E2Service.

submit() checks that its source and a Run's inputs are plain files directly in DATA_DIR/spool (D-90), reads
what validation needs and the student's active jobs in one transaction (a 409 at once, PRODUCT_SPEC section 15),
validates, moves the upload into DATA_DIR/payloads/<uuid4 hex>/ (with inputs/ and inputs.json for a Run, D-194),
waits for E2's lock at most SUBMIT_LOCK_WAIT_S, a sitting's Submit SITTING_LOCK_WAIT_S (else 503), and in a second
tx("E2") checks the active jobs again, cancels the student's queued Runs for a Submit and inserts the queued job
(D-195). The state trigger writes the history rows; the queue changes, the job_state events and the wake of the
admission loop happen only after COMMIT (invariant 3).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import threading
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final, LiteralString, NamedTuple, cast

import psycopg

from app.common.clock import Clock, RealClock
from app.common.db import Tx, assert_outside_tx, retrying, tx
from app.common.errors import ApiError, IllegalTransition, NotFound
from app.common.logging import log
from app.common.ports import engines
from app.common.types import (LOCK_RECENT_S, AdmissionState, Committed, Language, QueueEntry, Refused, RunInput, Snapshot,
                              SubmitRequest, SubmitResult, User, Vector)
from app.config import Config
from app.e2_scheduling.controls import Controls
from app.e2_scheduling.evaluations import EXAM
from app.e2_scheduling.policy import Policy, as_policy, in_policy_order, oversized, select_fcfs, select_need
from app.e2_scheduling.queue import JobQueue
from app.e2_scheduling.receipts import Receipts, Sent, digest_of
from app.e2_scheduling.rejudge import Rejudge
from app.e2_scheduling.sittings import Sittings
from app.e2_scheduling.validation import (CODE_EVAL, CODE_RUN, INPUTS_FOLDER, INPUTS_LIST, LANGUAGE_OF, ML,
                                          Accepted, FileName, Problem, Refs, SittingRef, WorkloadType, check_sitting,
                                          check_submits, validate)
from app.e4_monitoring.state import JobState, clear_actor, set_actor, transition

_CLOCK: Final = RealClock()
SLOW_CYCLE_MS: Final = 100.0  # a cycle that holds E2's lock longer logs at INFO (proposal, D-119)
OVERSIZED: Final = "larger than the server's capacity"  # the reason of the cancel of D-116
RESYNC_S: Final = 30.0  # the periodic resync of D-106 (proposal): how often run_cycle() looks for orphans
# A payload folder and its files, readable by the sandbox user 65534 behind E1's read-only mount (plan 9.3)
# and written by the server alone; on Windows chmod only sets or clears the read-only flag.
PAYLOAD_FOLDER_MODE: Final = 0o755
PAYLOAD_FILE_MODE: Final = 0o644
# A submit waits for E2's lock at most this long, then answers 503 (PRODUCT_SPEC section 15, D-195): a bound on a
# lock wait, like the pool's timeout, not a timer, so it is real time. Retry-After matches E4's per-user rate of one
# Run or Submit per 2 s (section 19), so the retry is not refused as 429.
SUBMIT_LOCK_WAIT_S: Final = 3.0
RETRY_AFTER_S: Final = 2
# More submits than this already waiting for E2's lock answer 503 at once (security review of E2-7, a proposal): the
# 3 s bound limits how long a request thread waits, this how many of the server's 40 wait at once.
SUBMIT_WAITERS_MAX: Final = 8
# A sitting's Submit counts for marks, so it waits longer, and however many wait (D-209): E4's 16 upload places, each held
# until submit() answers, bound how many there can be.
SITTING_LOCK_WAIT_S: Final = 10.0
# What E2's lock remembers for the watchdog (C-1c, proposals): the holds and waits longer than this, this many of each.
# admission_state() looks LOCK_RECENT_S back; a look comes once a second.
LOCK_LONG_S: Final = 1.0
LOCK_KEPT: Final = 64
STAFF: Final = ("faculty", "administrator")  # not limited (section 15); every other role is, so a new one fails closed
# The benchmark types, for faculty and administrators only (the KPI runs): any other role gets 403 (the owner's decision
# of 2026-12-01, D-207, a deviation from FR-02). A tuple: membership by ==, so a workload_type that is not text is no
# TypeError here but validate()'s 400.
BENCHMARK_TYPES: Final = ("cpu_bound", "mem_bound", "gpu_bound", "mixed")
_PAYLOAD_PATH: Final = re.compile(r"payloads/[0-9a-f]{32}")  # what _write_payload() makes
# The per-student limits of section 15 (D-176, D-186): the types whose active job refuses a submit of each limited
# type. A Submit is never refused by its student's Run: it cancels a queued one and goes beside one past queued.
REFUSED_BY: Final[dict[str, tuple[str, ...]]] = {CODE_RUN: (CODE_EVAL, CODE_RUN), CODE_EVAL: (CODE_EVAL,),
                                                 ML: (ML,)}
# What the active-jobs query reads for each limited type: a Submit also reads its student's Runs, to replace them.
_SEEN: Final[dict[str, list[str]]] = {CODE_RUN: [CODE_EVAL, CODE_RUN], CODE_EVAL: [CODE_EVAL, CODE_RUN], ML: [ML]}
# One index scan of jobs_active_user_idx, whose predicate this matches word for word: a rejudge is the teacher's and
# refuses its student nothing (E2-8). No ORDER BY: it would make jobs_user_idx (user_id, job_id DESC) the cheaper plan,
# a scan of the student's whole history; the few rows are sorted in Python.
ACTIVE_JOBS: Final = ("SELECT job_id, type_code, state, payload_path FROM jobs WHERE user_id = %s "
                      "AND type_code = ANY(%s) AND state IN ('queued', 'admitted', 'allocated', 'running') "
                      "AND rejudge_of IS NULL")
REPLACED: Final = "replaced by a Submit"  # the cancel reason of a Run a Submit replaces (D-186)
_STATE: Final = "SELECT state FROM jobs WHERE job_id = %s"
ENDED: Final = "its sitting has ended"  # the cancel reason of a Run that nobody reads any more (E2-8)
ENDED_RUNS_BATCH: Final = 50
ENDED_RUNS_WAIT_S = 10.0  # for E2's lock: whoever cancels them, SittingSweep, has exams to look after every 30 s
# Never a Submit: one that arrived in time counts (D-209)
_ENDED_RUNS: Final = (
    "SELECT j.job_id, j.type_code, j.payload_path FROM jobs j JOIN sittings s USING (sitting_id) "
    "WHERE j.state = 'queued' AND j.type_code = 'code_run' AND s.ended_at IS NOT NULL ORDER BY j.job_id LIMIT %s FOR UPDATE OF j")
_LOCK_STATE: Final = "SELECT state, type_code, payload_path FROM jobs WHERE job_id = %s FOR UPDATE"
_LOCK_JOB: Final = ("SELECT state, retry_count, user_id, need_class, submitted_at, cpu_millicores, ram_mib, vram_mib, "
                    "type_code, payload_path FROM jobs WHERE job_id = %s FOR UPDATE")
_PAYLOAD: Final = "SELECT type_code, payload_path FROM jobs WHERE job_id = %s"
_COUNT_RETRY: Final = "UPDATE jobs SET retry_count = retry_count + 1 WHERE job_id = %s"
_QUEUED: Final = ("SELECT job_id, user_id, need_class, submitted_at, cpu_millicores, ram_mib, vram_mib FROM jobs "
                  "WHERE state = 'queued' ORDER BY submitted_at, job_id")
_CANCELLED: Final = "SELECT job_id FROM jobs WHERE job_id = ANY(%s) AND state = 'cancelled' ORDER BY job_id"
_REACHED: Final = "_reached_commit"  # set in a log line's dict once a transaction body is done (D-121)
_Admission = tuple[bool, str | None, Policy, int | None]  # paused, reason, policy, in_doubt
_TYPES: Final = "SELECT type_code, default_need_class, max_time_limit_s FROM workload_types"
_PROBLEM: Final = ("SELECT time_limit_ms, memory_limit_mib, (SELECT count(*) FROM test_cases c "
                   "WHERE c.problem_id = p.problem_id) FROM problems p WHERE p.problem_id = %s")
# The student's own sitting and what its evaluation allows, by its key. arrived is a Submit's moment (_arrival); without one
# the sitting must be open now. The insert asks the same again with FOR SHARE, as its transaction's first statement: a control
# that has the row is waited for and then seen, and one that comes later waits for the job (section 15).
_SITTING: Final = (
    "SELECT t.lab_session_id, t.kind, coalesce(%(arrived)s::timestamptz, clock_timestamp()) < least(t.deadline, t.ended_at), "
    "t.locked_at IS NOT NULL, "
    "ARRAY(SELECT l.language FROM evaluation_languages l WHERE l.lab_session_id = t.lab_session_id), "
    "EXISTS (SELECT 1 FROM evaluation_problems p WHERE p.lab_session_id = t.lab_session_id AND p.problem_id = %(problem_id)s) "
    "FROM sittings t WHERE t.sitting_id = %(sitting_id)s AND t.user_id = %(user_id)s")
_LOCK_SITTING: Final = _SITTING + " FOR SHARE"
# One range of jobs_sitting_idx, past none of the sitting's Runs: at most SUBMITS_MAX, since no more are made, and their
# rejudges, which are the teacher's and take none of them. No LIMIT: with one the planner reads the table or its primary
# key from the start until it has met enough of them.
_SUBMITS: Final = ("SELECT count(*) FROM jobs WHERE sitting_id = %s AND type_code = 'code_eval' AND problem_id = %s "
                   "AND rejudge_of IS NULL")
# The seconds since the job last left an active state, null while it is active: a lost worker's job can be active again.
_ENDED_AGO: Final = (
    "SELECT CASE WHEN j.state NOT IN ('queued', 'admitted', 'allocated', 'running') THEN (SELECT extract(epoch FROM "
    "clock_timestamp() - max(h.at))::float8 FROM job_state_history h WHERE h.job_id = j.job_id "
    "AND h.from_state IN ('queued', 'admitted', 'allocated', 'running')) END FROM jobs j WHERE j.job_id = %s")
_MAXIMA: Final = "SELECT kind, max(total - reserved) FROM resources GROUP BY kind"
_INSERT: Final = ("INSERT INTO jobs (user_id, type_code, lab_session_id, sitting_id, problem_id, cpu_millicores, ram_mib, "
                  "vram_mib, time_limit_s, need_class, payload_path, language) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING job_id, submitted_at")


@dataclass
class _Tally:
    """What one cycle did, for its admission_cycle line."""
    admitted: int = 0
    cancelled: int = 0


class TimedLock:
    """E2's one lock (D-104), a re-entrant lock that records when its outermost holder took it, so
    admission_state() and C-1's watchdog read its age without taking it (D-196). waiting counts the threads
    blocked in acquire(), for tests that open a gate once every racer waits. The holds and waits over LOCK_LONG_S that
    have ended are kept, LOCK_KEPT of each at most, so recent() tells of one that began and ended between two looks
    (C-1c)."""

    def __init__(self, clock: Clock) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._depth = 0  # changed only by the holder
        # A leaf that guards the waits and both lists, held for a few steps and never while waiting for E2's lock
        self._waiting = threading.Lock()
        self.held_since: float | None = None  # monotonic() of the outermost acquire, None while free
        self.waiting = 0
        self._asked: dict[int, float] = {}  # thread: when it asked, while it waits
        self._holds: deque[tuple[float, float]] = deque(maxlen=LOCK_KEPT)  # (when it ended, how long it was)
        self._waits: deque[tuple[float, float]] = deque(maxlen=LOCK_KEPT)

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        me, asked = threading.get_ident(), self._clock.monotonic()
        with self._waiting:
            self.waiting += 1
            self._asked[me] = asked
        try:
            got = self._lock.acquire(blocking, timeout)
        finally:
            now = self._clock.monotonic()
            with self._waiting:
                self.waiting -= 1
                del self._asked[me]
                if now - asked > LOCK_LONG_S:  # also when it gave up
                    self._waits.append((now, now - asked))
        if got:
            if self._depth == 0:
                self.held_since = now
            self._depth += 1
        return got

    def release(self) -> None:
        self._depth -= 1
        since = self.held_since
        if self._depth == 0:
            now = self._clock.monotonic()
            if since is not None and now - since > LOCK_LONG_S:
                with self._waiting:
                    self._holds.append((now, now - since))
            self.held_since = None
        self._lock.release()

    def recent(self, within_s: float) -> tuple[float, float]:
        """The longest that anyone held this lock and waited for it, among what goes on now and what ended within_s ago
        or later; 0.0 for none. Never waits for the lock."""
        now, since = self._clock.monotonic(), self.held_since
        with self._waiting:
            held = [long for ended, long in self._holds if now - ended <= within_s]
            waited = [long for ended, long in self._waits if now - ended <= within_s]
            waited += [now - asked for asked in self._asked.values()]
        return max([*held, 0.0 if since is None else now - since]), max([*waited, 0.0])

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


class E2Service(Sittings, Controls, Rejudge):
    """E2 for one process (D-77): main.py installs the instance as the E2Port and runs its run_cycle() on
    the one AdmissionLoop (loop.py)."""

    def __init__(self, config: Config, clock: Clock | None = None) -> None:
        """ValueError for a default_policy other than fcfs or need."""
        self._config = config
        self._clock: Clock = clock if clock is not None else RealClock()
        self._policy: Policy = as_policy(config.default_policy)
        # E2's one lock, the outermost in the process (D-104): taken before any transaction and never
        # waited for while a database lock is held; the queue's methods take it too.
        self.lock = TimedLock(self._clock)
        self._last_cycle_end: float | None = None  # monotonic() when the last cycle ended, for admission_state()
        # Files of ended jobs, noted under E2's lock and removed outside it (_later_drop, _drain_drops, D-199)
        self._drops_lock = threading.Lock()
        self._drops: list[tuple[int, str, str]] = []
        self.queue = JobQueue(self.lock)
        self._receipts = Receipts(self._clock)  # of a sitting's Submits that were turned away (D-209)
        # Set by capacity_changed() and after a submit's COMMIT; the admission loop waits on it (D-75).
        self.wake = threading.Event()
        self.sitting_ended = threading.Event()  # SittingSweep waits on it (E2-8)
        self._paused = False  # pause_admission() and resume_admission() set and clear it under the lock
        self._pause_reason: str | None = None
        # The job whose admit or allocate() raised: admitted, perhaps not, or perhaps allocated with the
        # answer lost. The next cycle calls allocate() for it before anything else (D-117).
        self._in_doubt: QueueEntry | None = None
        self._doubt_logged: int | None = None  # the job_id admission_in_doubt was logged for
        self._last_outcome: str | None = None  # of the previous cycle, for the INFO rule of D-119
        self._next_resync = self._clock.monotonic() + RESYNC_S  # D-106; rebuild() restarts it
        self._cycle_thread: int | None = None  # the thread inside run_cycle(), so a hook re-entering E2 fails loudly
        # The admission state the last admission event carried (the start state is not sent), and the state
        # whose failed push was last logged, so a hub that is down is logged once per state (D-123).
        self._shown: _Admission = self._admission_state()
        self._failed_state: _Admission | None = None

    def submit(self, user: User, req: SubmitRequest, source: Path) -> SubmitResult:
        """Validate req, the spooled upload at source and a Run's spooled inputs, and queue the job (message 2). A
        source or input that does not resolve to a plain file with one name directly in DATA_DIR/spool, or two that
        are one file, raise ValueError before anything is read or written (D-90). A refused request raises
        ApiError with no job and no event: 400 for a field; 403 {field, error} for a benchmark type and any role
        but faculty and administrator, raised before anything is read (D-207); 409 {error, job_id} when the
        student already has an active job that refuses this one (PRODUCT_SPEC section 15), read before E2's lock,
        so it answers at once, and read again under the lock, which decides; 503 with retry_after_s when E2's lock
        is not free within SUBMIT_LOCK_WAIT_S or SUBMIT_WAITERS_MAX submits already wait. After a 400, a 403, a 409
        read before the lock, a ValueError and any failure before the move, the uploads stay where they were for
        E4-3 to delete; a 409 under the lock and a 503 remove the payload
        folder and the moved uploads with it (D-195). An accepted upload is moved (renamed, never copied) into
        DATA_DIR/payloads/<hex>/, with a Run's inputs as inputs/<k>.in beside inputs.json (D-194). Any other
        failure before COMMIT removes the payload folder, logs submit_failed at ERROR with its traceback and
        re-raises; a failure at COMMIT keeps the folder, because the job may be committed, and logs
        submit_commit_unknown at ERROR (as D-121). RuntimeError when no capacity is loaded.

        A Submit cancels its student's queued Runs in the transaction that inserts it, so a Submit refused for any
        reason leaves them queued (D-186). After COMMIT, in this order: for each replaced Run its removal from the
        queue, its job_state event and the removal of its inputs (D-199); then the submit log line, the queue
        push, the job_state event (D-105) and the wake of the admission loop. E2's lock is held only around the
        insert transaction and those hooks (D-125), so no resync, cancel or cycle runs between the COMMIT and the
        push; checking, reading, validating and moving the uploads happen before it is taken, so a large upload
        never holds the admission loop or another submit.

        A request that names a sitting (E2-8, section 15) must be its student's Run or Submit of a problem and in a
        language of the evaluation: 404 for a sitting or a problem that is not theirs there, 409 once the sitting has ended,
        is locked, or its exam has seen SUBMITS_MAX Submits of the problem. A Submit is in time by req.arrived, not by when
        it is stored (D-392); a Run needs the sitting open. The insert reads the sitting again, locked FOR SHARE, and that
        reading decides. The 409 for an active job then comes after every other check, not first.

        A sitting's Submit that is turned away by a 503, a database error, a full or failing disk (D-394) or that 409 alone
        leaves a receipt (D-209, R3): the same file sent again counts as of its first arrival (receipts.py has for how
        long). It waits SITTING_LOCK_WAIT_S for E2's lock, however many wait. Each one turned away is a
        sitting_submit_turned_away line."""
        assert_outside_tx("e2.submit")
        start = _CLOCK.monotonic()
        arrived = self._clock.monotonic() if req.arrived is None else req.arrived
        # staff are not limited (section 15); a workload_type that is not text is validate()'s 400, never a TypeError
        limited = user.role not in STAFF and isinstance(req.workload_type, str) and req.workload_type in REFUSED_BY
        sent: Sent | None = None  # a sitting's Submit, by which its receipt is found
        try:
            spooled = self._spooled(source)
            sent = self._sent(user.user_id, req, spooled)
            inputs = self._spooled_inputs(req.inputs, spooled)
            if user.role not in STAFF and req.workload_type in BENCHMARK_TYPES:
                raise ApiError(403, "is for faculty and administrators only", "workload_type")  # D-207, no read
            refs, active, arrived, arrived_at = _read_refs(req, user.user_id, limited, self._clock, arrived, sent,
                                                           self._receipts)
            ahead = _refusing(req.workload_type, active) if limited else None
            if ahead is not None and req.sitting_id is None:
                raise _still_running(ahead)  # at once, before validation and the lock (section 15)
            accepted = validate(replace(req, inputs=cast(tuple[RunInput, ...], inputs)), spooled, refs, self._config)
            if ahead is not None:
                raise _still_running(ahead)
            # validate() refused every source that is not a Path and every input that is not a RunInput with one,
            # so these are the resolved uploads here.
            folder, payload_path = self._write_payload(
                cast(Path, spooled), accepted.file_name,
                cast(tuple[RunInput, ...], inputs) if req.workload_type == CODE_RUN else None)
        except ApiError as refusal:
            _log_refusal(user.user_id, refusal)
            self._turned_away(sent, arrived, refusal)
            raise
        except Exception as exc:
            # Not the user's: a source outside the spool, the database, the disk. _write_payload() has removed
            # any folder it made, so none is named here.
            log.exception("submit_failed", engine="E2", user_id=user.user_id, payload_path=None)
            if sent is None and isinstance(exc, OSError):
                sent = self._sent_after_all(user.user_id, req, source)
            self._turned_away(sent, arrived, exc)
            raise
        resolved = replace(req, cpu_millicores=accepted.vector.cpu_millicores, ram_mib=accepted.vector.ram_mib,
                           vram_mib=accepted.vector.vram_mib, time_limit_s=accepted.time_limit_s, inputs=())
        lab_session_id = None if refs.sitting is None else refs.sitting.lab_session_id
        reached_commit = False
        replaced: list[int] = []

        def insert_once(asked: float, locked: float) -> int:
            nonlocal reached_commit
            reached_commit = False
            replaced.clear()
            with tx("E2") as t:
                if refs.sitting is not None:
                    check_submits(check_sitting(_read_sitting(t, _LOCK_SITTING, req, user.user_id, arrived_at)))
                if limited:
                    rows = sorted(t.execute(ACTIVE_JOBS, (user.user_id, _SEEN[req.workload_type])).fetchall())
                    ahead = _refusing(req.workload_type, rows)
                    if ahead is not None:
                        raise _still_running(ahead)  # the check under the lock decides
                    if req.workload_type == CODE_EVAL:
                        for run_id, type_code, state, run_payload in rows:
                            if type_code == CODE_RUN and state == "queued":
                                self._cancel_in(t, run_id, REPLACED, type_code, run_payload)
                                replaced.append(run_id)
                job_id, submitted_at = insert_job(t, user.user_id, resolved, accepted.need_class, payload_path,
                                                  LANGUAGE_OF[accepted.file_name], lab_session_id)
                event = {"type": "job_state", "job_id": job_id, "user_id": user.user_id, "state": "queued",
                         "reason": "submitted", "at": submitted_at.isoformat()}
                if req.sitting_id is not None:
                    event["sitting_id"] = req.sitting_id
                t.after_commit(partial(_log_submit, job_id, user.user_id, req, accepted, start, asked, locked,
                                       list(replaced)))
                t.after_commit(partial(self.queue.push, QueueEntry(job_id, user.user_id, accepted.need_class,
                                                                   submitted_at, accepted.vector)))
                t.after_commit(partial(_publish, event))
                t.after_commit(self.wake.set)
                reached_commit = True  # the body is done: what fails from here on is COMMIT itself
            return job_id

        asked = _CLOCK.monotonic()
        try:
            full = sent is None and self.lock.waiting >= SUBMIT_WAITERS_MAX
            if full or not self.lock.acquire(timeout=SUBMIT_LOCK_WAIT_S if sent is None else SITTING_LOCK_WAIT_S):
                raise ApiError(503, "the server is busy: try again", retry_after_s=RETRY_AFTER_S)
            try:  # the insert and its hooks only (D-125)
                job_id = retrying(partial(insert_once, asked, _CLOCK.monotonic()))
            finally:
                self.lock.release()
        except ApiError as refusal:  # a 409 under the lock or a 503: nothing was written
            _remove(folder)
            _log_refusal(user.user_id, refusal, waited_ms=_ms(_CLOCK.monotonic() - asked))
            self._turned_away(sent, arrived, refusal)
            raise
        except BaseException as exc:
            if reached_commit:
                log.exception("submit_commit_unknown", engine="E2", user_id=user.user_id, payload_path=payload_path)
                _alert("submit_commit_unknown", f"{user.user_id}, {req.workload_type}")
            else:
                _remove(folder)
                log.exception("submit_failed", engine="E2", user_id=user.user_id, payload_path=payload_path)
            self._turned_away(sent, arrived, exc)
            raise
        if sent is not None:
            self._receipts.used(sent)
        self._drain_drops()  # the replaced Runs' inputs, now that E2's lock is free
        return SubmitResult(job_id, "queued", accepted.need_class)

    def _sent(self, user_id: str, req: SubmitRequest, spooled: object) -> Sent | None:
        """What names a sitting's Submit, None for every other request and for one that validate() refuses by these fields.
        Worked out first, from the upload in the spool: a database that is down may be the next thing it meets."""
        if not (_of_a_sitting(req) and isinstance(spooled, Path)):
            return None
        digest = digest_of(spooled, self._config.source_max_bytes)
        return None if digest is None else Sent(user_id, cast(int, req.sitting_id), cast(int, req.problem_id), digest)

    def _sent_after_all(self, user_id: str, req: SubmitRequest, source: Path) -> Sent | None:
        """_sent() once more, when the disk failed before the upload was hashed: the receipt goes by its hash. If that fails
        too there is no receipt, and the line that says so."""
        try:
            return self._sent(user_id, req, self._spooled(source))
        except (OSError, ValueError):  # ValueError: the upload is not found any more
            if _of_a_sitting(req):
                log.warning("sitting_submit_turned_away", engine="E2", user_id=user_id, sitting_id=req.sitting_id,
                            problem_id=req.problem_id, job_id=None, receipt=False, why="disk")
            return None

    def _turned_away(self, sent: Sent | None, arrived: float, why: BaseException) -> None:
        """The receipt and the line of a sitting's Submit that nothing of its own kept out (D-209, R3): a 503, a database
        error, the disk (D-394), or an active Submit, whose 409 comes only when every other check has passed. Nothing for
        any other."""
        behind = why.job_id if isinstance(why, ApiError) else None
        busy = isinstance(why, ApiError) and why.status == 503
        disk = isinstance(why, OSError)
        if sent is None or not (busy or disk or behind is not None or isinstance(why, psycopg.Error)):
            return
        kept = self._receipts.note(sent, arrived, behind)
        emit = log.info if behind is not None else log.warning
        emit("sitting_submit_turned_away", engine="E2", user_id=sent.user_id, sitting_id=sent.sitting_id,
             problem_id=sent.problem_id, job_id=behind, receipt=kept,
             why="active_submit" if behind is not None else "busy" if busy else "disk" if disk else "database")

    def active_job(self, user: User, workload_type: str) -> int | None:
        """The job a new job of workload_type by user would collide with (PRODUCT_SPEC sections 15 and 17, D-208): the
        lowest of the active jobs that would refuse it, None when none would, for staff, and for a type with no limit.
        The same read submit() makes before E2's lock, so E4 can answer 409 before it reads an upload byte; the check
        under the lock still decides. Read-only: one transaction, no row lock, never E2's lock, no write."""
        assert_outside_tx("e2.active_job")
        if user.role in STAFF or not isinstance(workload_type, str) or workload_type not in REFUSED_BY:
            return None
        with tx("E2") as t:
            rows = sorted(t.execute(ACTIVE_JOBS, (user.user_id, _SEEN[workload_type])).fetchall())
        return _refusing(workload_type, rows)

    def admission_state(self) -> AdmissionState:
        """PRODUCT_SPEC section 17 (D-196): paused, reason, policy, the job in doubt, how long E2's lock has been
        held (None while free) and how long ago the last cycle ended (None before the first). Read without E2's
        lock, each field once, so it answers while a stalled cycle or submit holds the lock; two fields may come
        from moments apart. The longest hold and wait of the last LOCK_RECENT_S and the count of queued jobs are for
        C-1c's watchdog."""
        now = self._clock.monotonic()
        since, ended, doubt = self.lock.held_since, self._last_cycle_end, self._in_doubt
        held, waited = self.lock.recent(LOCK_RECENT_S)
        return AdmissionState(self._paused, self._pause_reason, self._policy, None if doubt is None else doubt.job_id,
                              None if since is None else now - since, None if ended is None else now - ended,
                              held, waited, self.queue.count)

    def capacity_changed(self) -> None:
        """Message 8. Runs in release()'s after-COMMIT hook on the releasing thread, so it only wakes the
        admission loop: it never blocks, never takes the lock and never runs a cycle (D-75)."""
        self.wake.set()

    def requeue(self, job_id: int) -> bool:
        """Message 11 (plan 8.4, FR-14): a released job goes back in the queue, at its arrival place, since
        its submitted_at never changes (invariant 8). True once it is queued again; False when its retries
        are used up (retry_count reached max_retries): it stays released and nothing is written. NotFound for
        an unknown job and IllegalTransition for one that is not released, nothing written. A raise at
        COMMIT may leave the job committed as queued but never pushed: the resync pushes it (D-106)."""
        with self._holding("requeue", warn_on=("retries_used",), job_id=job_id) as line:
            line.update(retrying(partial(self._requeue_once, job_id, line)))
        self._drain_drops()
        return line["outcome"] == "requeued"

    def cancel_queued(self, job_id: int, by: str) -> bool:
        """Message 11 (plan 8.4): cancel a job that is queued, decided by its locked row, not by the queue
        (D-122): a job whose COMMIT acknowledgement was lost is queued in the database but missing from
        memory, and it is cancelled too. Nothing was held, so nothing is released. True once cancelled.

        IllegalTransition, nothing written and the queue and the slot of D-117 untouched, for a job that reads
        admitted: the job in doubt, or one whose admit move lost its answer. No engine can cancel it until the
        next cycle settles it (there is no admitted to cancelled move, and E1's cancel acts only on allocated
        or running jobs), so the caller answers "try again" (E4-3: 409). False, nothing written, for any other
        state: E4 then tries E1 (plan 8.4). NotFound for an unknown job."""
        with self._holding("cancel_queued", job_id=job_id, by=by) as line:
            line.update(retrying(partial(self._cancel_once, job_id, by, line)))
        self._drain_drops()
        return line["outcome"] == "cancelled"

    def cancel_ended_runs(self) -> int:
        """SittingSweep's: the queued Runs of every sitting that has ended leave the queue, whoever ended it, ENDED_RUNS_BATCH
        a transaction; between two of them others get E2's lock. How many. TimeoutError when the lock is not free within
        ENDED_RUNS_WAIT_S: the rest go at the next call."""
        total = 0
        while True:
            with self._holding("ended_runs_cancelled", within_s=ENDED_RUNS_WAIT_S) as line:
                line.update(retrying(partial(self._cancel_ended_once, line)))
            self._drain_drops()
            cancelled = cast(int, line["cancelled"])
            total += cancelled
            if cancelled < ENDED_RUNS_BATCH:
                return total

    def pause_admission(self, reason: str) -> None:
        """Message 11: stop admitting (FR-04: while the host is unhealthy, or by an administrator). Once this
        returns no cycle admits a job: it waits for a cycle in progress, and each cycle checks the flag
        first. Running jobs are not touched. Publishes the admission event."""
        with self._holding("admission_paused", reason=reason) as line:
            line.update(outcome="paused", was_paused=self._paused)
            self._paused, self._pause_reason = True, reason
            self._publish_admission()

    def resume_admission(self) -> None:
        """Message 11: admit again, at once (wake). Publishes the admission event."""
        with self._holding("admission_resumed") as line:
            line.update(outcome="resumed", was_paused=self._paused)
            self._paused, self._pause_reason = False, None
            self._publish_admission()
            self.wake.set()

    def set_policy(self, policy: Policy) -> None:
        """Admission by fcfs or need from the next cycle on, which is woken at once; kept in memory, the
        default from DEFAULT_POLICY (plan 8.4). ValueError for any other name, with nothing changed.
        Publishes the admission event."""
        with self._holding("admission_policy", refusals=(ValueError,), policy=policy) as line:
            chosen = as_policy(policy)
            line.update(outcome="set", previous=self._policy)
            self._policy = chosen
            self._publish_admission()
            self.wake.set()

    def rebuild(self) -> int:
        """At startup, after E4's reconciliation (plan 10.7) and before the API takes submits: push every
        queued job in (submitted_at, job_id) order, so each push is an O(1) append (plan 8.4). A job already
        in the queue is skipped, so a second run pushes nothing; the resync runs the same code. Returns how
        many it pushed; restarts the resync timer and wakes the loop."""
        with self._holding("queue_rebuilt") as line:
            pushed, dropped = self._push_missing()
            line.update(outcome="rebuilt", pushed=len(pushed), dropped=len(dropped), queued=len(self.queue))
            self.wake.set()
        return len(pushed)

    def queue_view(self) -> list[QueueEntry]:
        """Every queued job in the order the next cycles try them (plan 8.4, D-126): the job in doubt first,
        since the next cycle retries it before any other (D-117), then the active policy's order with its
        60 s rule. No database read, so a job whose admit move lost its answer keeps its place until its
        next pick finds it admitted. Each entry carries the need class and the vector; E4-3 derives the
        position (index + 1) and the wait (clock.time() - submitted_at)."""
        assert_outside_tx("e2.queue_view")
        with self.lock:
            order = in_policy_order(self.queue, self._policy, self._clock.time(), self._config.starvation_guard_s)
            doubt = self._in_doubt
            if doubt is None or doubt.job_id not in self.queue:
                return order
            return [doubt, *(e for e in order if e.job_id != doubt.job_id)]

    def run_cycle(self) -> None:
        """One admission cycle (plan 8.3, context §10), holding E2's lock from start to end (D-104): it is
        taken before any transaction, so no submit push, requeue or cancel lands between a pick and its
        allocate(). A job left in doubt by an earlier raise gets allocate() again first (D-117); then
        jobs are admitted one at a time (D-03) until the queue is empty, nothing fits, E3 refuses or the
        database refuses a move. A head that can never fit is cancelled on the way (D-116).

        Outcome of the cycle line: empty, blocked, refused, in_doubt, kept (a move was refused but the
        job is still queued), paused, failed. Raises whatever snapshot(), allocate() or a transaction
        raised; the loop logs it once per change. Calls engines only outside transactions."""
        asked = self._clock.monotonic()
        try:
            with self.lock:
                self._cycle_thread = threading.get_ident()
                start = self._clock.monotonic()
                tally = _Tally()
                outcome = "failed"
                try:
                    outcome = self._cycle(tally)
                finally:
                    self._cycle_thread = None
                    self._end_cycle(outcome, tally, start - asked, start)
                    self._last_cycle_end = self._clock.monotonic()
        finally:
            self._drain_drops()  # what an oversized cancel ended, once the lock is free

    def _cycle(self, tally: _Tally) -> str:
        if self._clock.monotonic() >= self._next_resync:
            self._receipts.drop_old()  # first: a database that is down ends the resync, and keeps no receipt
            self._resync_queue()  # not admission, so it runs while paused; an orphan it pushes is admitted below
        if self._paused:
            return "paused"
        if self._in_doubt is not None:
            outcome = self._allocate(self._in_doubt, tally, "retry")
            if outcome in ("refused", "in_doubt"):
                return outcome
        while len(self.queue):
            snap = engines().e3.snapshot()
            pick = self._select(snap)
            if pick is None:
                head = self.queue.fifo_head()
                if head is None or snap.fits(head.vector) or not self._cancel_if_oversized(head, tally):
                    return "blocked"
                continue
            outcome = self._admit(pick, tally)
            if outcome != "left":
                return outcome
        return "empty"

    def _select(self, snap: Snapshot) -> QueueEntry | None:
        if self._policy == "fcfs":
            return select_fcfs(self.queue, snap)
        # time(), not monotonic(): submitted_at is the database's wall-clock arrival time
        return select_need(self.queue, snap, self._clock.time(), self._config.starvation_guard_s)

    def _admit(self, entry: QueueEntry, tally: _Tally) -> str:
        """Move entry's job queued to admitted in its own tx("E2"), then ask E3 to allocate it. Returns
        left (it left the queue), refused, in_doubt or kept. A move that raises leaves nothing in doubt:
        if its COMMIT did happen, the next pick finds the job admitted (_resync) and asks allocate()."""
        try:
            retrying(partial(_move, entry.job_id, "admitted", f"picked by {self._policy}"))
        except (IllegalTransition, NotFound) as exc:
            return self._resync(entry, "admit", exc)
        return self._allocate(entry, tally, "allocate")

    def _allocate(self, entry: QueueEntry, tally: _Tally, stage: str) -> str:
        """allocate() for an admitted job (stage allocate) or for the job in doubt (stage retry); safe to
        repeat (D-70). The job leaves the queue only on Committed; on Refused E3 has moved it back to
        queued and it keeps its place (D-01). Until allocate() answers, the job is in doubt."""
        self._in_doubt = entry
        try:
            result = engines().e3.allocate(entry.job_id, entry.vector)
        except (IllegalTransition, NotFound) as exc:
            return self._resync(entry, stage, exc)
        if isinstance(result, Committed):
            self._settled()
            self.queue.remove(entry.job_id)
            tally.admitted += 1
            return "left"
        if isinstance(result, Refused):
            self._settled()
            return "refused"
        raise TypeError(f"allocate() answered {result!r} for job {entry.job_id}: neither Committed nor Refused")

    def _resync(self, entry: QueueEntry, stage: str, error: Exception) -> str:
        """The database refused entry's job at stage (admit, allocate, retry or cancel), with error. Neither
        IllegalTransition nor NotFound says the state, so read it (one read in tx("E2"), no lock) and act
        on it. A state that contradicts the refusal (a refused admit or cancel of a job that reads queued;
        allocate() refusing a job that reads admitted) is logged as an error and error is re-raised: E2
        is the only mover of queued jobs and holds its lock, so it would recur every cycle and stall the
        queue unseen. A job that reads queued at stage retry is the normal case of a lost answer."""
        state = _job_state(entry.job_id)
        if (state == "queued" and stage != "retry") or (state == "admitted" and stage in ("allocate", "retry")):
            log.error("admission_resync", engine="E2", job_id=entry.job_id, stage=stage, state=state, error=str(error))
            raise error
        if state == "admitted":  # admitted earlier with no answer from allocate(): ask it next cycle
            self._in_doubt = entry
            return "in_doubt"
        self._settled()
        if state == "queued":  # the earlier admit or allocate() never took effect: it waits in its place
            return "kept"
        self.queue.remove(entry.job_id)
        if state == "allocated":
            log.warning("allocate_ack_lost", engine="E2", job_id=entry.job_id, stage=stage, state=state,
                        detail="allocate() committed but its answer was lost; the allocation may never "
                               "have been dispatched (D-72)")
        elif state is None:
            log.error("admission_resync", engine="E2", job_id=entry.job_id, stage=stage, state=None, error=str(error))
        else:
            log.warning("admission_resync", engine="E2", job_id=entry.job_id, stage=stage, state=state,
                        error=str(error))
        return "left"

    def _cancel_if_oversized(self, head: QueueEntry, tally: _Tally) -> bool:
        """The FIFO head does not fit now: cancel it when it can never fit, because capacity shrank after
        it was submitted (D-116), so it cannot block the queue forever. True when it left the queue."""
        try:
            cancelled = retrying(partial(_cancel_oversized, head, self._later_drop))
        except (IllegalTransition, NotFound) as exc:
            return self._resync(head, "cancel", exc) == "left"
        if cancelled:
            self.queue.remove(head.job_id)
            tally.cancelled += 1
        return cancelled

    def _settled(self) -> None:
        self._in_doubt = None
        self._doubt_logged = None

    @contextmanager
    def _holding(self, event: str, refusals: tuple[type[Exception], ...] = (NotFound, IllegalTransition),
                 warn_on: tuple[str, ...] = (), within_s: float = -1, **fields: object) -> Iterator[dict[str, object]]:
        """E2's lock for one public call (D-104). Refused inside a transaction (a caller holding row locks must
        never wait for it) and inside an admission cycle on the cycle's own thread (a hook re-entering the RLock
        would act on jobs the cycle still holds); taken before any tx() and held to the end, hooks included.
        The body fills the yielded line, and one line is written however the call ends, with waited_ms and
        held_ms as run_cycle() writes them: INFO (WARNING for an outcome in warn_on); WARNING with outcome
        refused for one of refusals, the caller's mistake; ERROR with the traceback for anything else, outcome
        commit_unknown when the body had finished (the failure came at COMMIT, so the move may have committed)
        or failed. The error goes on to the caller. TimeoutError, and no line, when the lock is not free within within_s
        seconds; -1 waits without an end."""
        assert_outside_tx(f"e2.{event}")
        if self._cycle_thread == threading.get_ident():
            raise RuntimeError(f"e2.{event} called inside an admission cycle on its own thread (from a hook such as "
                               "dispatch): call it once the cycle has returned (D-104)")
        asked = self._clock.monotonic()
        if not self.lock.acquire(timeout=within_s):
            raise TimeoutError(f"e2.{event}: E2's lock was not free within {within_s:g} s")
        try:
            start = self._clock.monotonic()
            line: dict[str, object] = dict(fields)

            def ended(**outcome: object) -> dict[str, object]:
                done = {key: value for key, value in line.items() if key != _REACHED}
                return {**done, **outcome, "waited_ms": _ms(start - asked),
                        "held_ms": _ms(self._clock.monotonic() - start)}

            try:
                yield line
            except refusals as exc:
                log.warning(event, engine="E2", **ended(outcome="refused", error=f"{type(exc).__name__}: {exc}"))
                raise
            except BaseException as exc:
                outcome = "commit_unknown" if line.get(_REACHED) else "failed"
                log.exception(event, engine="E2", **ended(outcome=outcome, error=f"{type(exc).__name__}: {exc}"))
                raise
            emit = log.warning if line.get("outcome") in warn_on else log.info
            emit(event, engine="E2", **ended())
        finally:
            self.lock.release()

    def _requeue_once(self, job_id: int, line: dict[str, object]) -> dict[str, object]:
        """One tx("E2") of requeue(). The job row stays locked until COMMIT, so its state, retry_count and
        submitted_at cannot change under the decision; the push comes before the job_state event (D-105)."""
        line[_REACHED] = False
        with tx("E2") as t:
            row = t.execute(_LOCK_JOB, (job_id,)).fetchone()
            if row is None:
                raise NotFound(f"job {job_id}")
            state, retries, user_id, need_class, submitted_at, cpu, ram, vram, type_code, payload_path = row
            if state != "released":
                raise IllegalTransition(f"job {job_id} is {state}, not released: only a released job is requeued")
            if retries >= self._config.max_retries:
                # Nothing else ends this job: it stays released, so its Run inputs or archive go (D-199)
                t.after_commit(partial(self._later_drop, job_id, type_code, payload_path))
                return {"outcome": "retries_used", "retry_count": retries}
            t.execute(_COUNT_RETRY, (job_id,))
            entry = QueueEntry(job_id, user_id, need_class, submitted_at, Vector(cpu, ram, vram))
            t.after_commit(partial(self.queue.push, entry))
            transition(t, job_id, "queued", "E2", f"requeue {retries + 1} of {self._config.max_retries}",
                       expected="released")
            t.after_commit(self.wake.set)
            line[_REACHED] = True  # the body is done: what fails from here on is COMMIT itself
        return {"outcome": "requeued", "retry_count": retries + 1}

    def _cancel_once(self, job_id: int, by: str, line: dict[str, object]) -> dict[str, object]:
        """One tx("E2") of cancel_queued(): lock the job row and move it only if it reads queued. The job
        leaves the queue before its job_state event, so a page that refetches on the event misses it."""
        line[_REACHED] = False
        with tx("E2") as t:
            row = t.execute(_LOCK_STATE, (job_id,)).fetchone()
            if row is None:
                raise NotFound(f"job {job_id}")
            state, type_code, payload_path = row
            if state == "admitted":
                raise IllegalTransition(f"job {job_id} is being admitted: no engine can cancel it until its admission "
                                        "settles, so try again (D-122)")
            if state != "queued":
                return {"outcome": "not_queued", "state": state}
            self._cancel_in(t, job_id, f"cancelled by {by}", type_code, payload_path)
            t.after_commit(self.wake.set)  # the head may have been what blocked the queue
            line[_REACHED] = True  # the body is done: what fails from here on is COMMIT itself
        return {"outcome": "cancelled", "state": "queued"}

    def _cancel_ended_once(self, line: dict[str, object]) -> dict[str, object]:
        """One tx("E2") of cancel_ended_runs()."""
        line[_REACHED] = False
        with tx("E2") as t:
            runs = t.execute(_ENDED_RUNS, (ENDED_RUNS_BATCH,)).fetchall()
            for job_id, type_code, payload_path in runs:
                self._cancel_in(t, job_id, ENDED, type_code, payload_path)
            if runs:
                t.after_commit(self.wake.set)  # the head may have been what blocked the queue
            line[_REACHED] = True  # the body is done: what fails from here on is COMMIT itself
        return {"outcome": "cancelled", "cancelled": len(runs)}

    def _cancel_in(self, t: Tx, job_id: int, reason: str, type_code: str, payload_path: str) -> None:
        """Move a queued job to cancelled in the caller's tx("E2"), under E2's lock. After COMMIT, in this order:
        out of the queue, its job_state event (transition()'s hook), and its Run inputs or archive noted for
        removal once E2's lock is free (D-199); none of it if the transaction rolls back."""
        t.after_commit(partial(self._forget, job_id))
        transition(t, job_id, "cancelled", "E2", reason, expected="queued")
        t.after_commit(partial(self._later_drop, job_id, type_code, payload_path))

    def _later_drop(self, job_id: int, type_code: str, payload_path: str) -> None:
        """A hook after the COMMIT that ended job_id, still under E2's lock: note its files for _drain_drops(), so an
        archive of up to 1 GiB is never unlinked while every submit and the admission loop wait (security review
        of E2-7). A crash before the drain leaves them, as a failed hook would."""
        with self._drops_lock:
            self._drops.append((job_id, type_code, payload_path))

    def _allocatable(self, t: Tx) -> Vector:
        return read_allocatable(t)

    def _drain_drops(self) -> None:
        """Remove the files every _later_drop() noted, outside E2's lock: called by submit(), cancel_queued(),
        requeue() and run_cycle() once they let go of it. Each note is taken once, by whichever thread drains
        first; never raises (_drop_files() logs)."""
        with self._drops_lock:
            drops, self._drops = self._drops, []
        for job_id, type_code, payload_path in drops:
            self._drop_files(job_id, type_code, payload_path)

    def _drop_files(self, job_id: int, type_code: str, payload_path: str) -> None:
        """After the COMMIT that ended job_id (D-199): a Run's inputs/ and inputs.json, or a python_ml job's
        archive (payload.zip or prog.py); a code source stays (code_eval for rejudge, code_run as planned). The
        payload path must be one _write_payload() makes, its folder no link and directly in DATA_DIR/payloads,
        and no file removed may be a link. A failure is logged (payload_cleanup_failed) and never raised: the
        job's end stands."""
        names = {CODE_RUN: (INPUTS_FOLDER, INPUTS_LIST), ML: ("payload.zip", "prog.py")}.get(type_code)
        if names is None:
            return
        try:
            if not _PAYLOAD_PATH.fullmatch(payload_path):
                raise ValueError(f"payload path {payload_path!r} is not payloads/<32 hex digits>")
            try:
                found = (self._config.data_dir / payload_path).lstat()
            except FileNotFoundError:
                return
            if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):
                raise ValueError(f"payload folder {payload_path!r} is a link")
            root = (self._config.data_dir / "payloads").resolve()
            folder = (self._config.data_dir / payload_path).resolve()
            if folder.parent != root:
                raise ValueError(f"payload folder {payload_path!r} does not resolve directly in DATA_DIR/payloads")
            for name in names:
                target = folder / name
                try:
                    found = target.lstat()
                except FileNotFoundError:
                    continue
                # Python 3.11 has no Path.is_junction(): a junction of Windows shows as a reparse tag (as E1's _kind)
                if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):
                    raise ValueError(f"{name} of payload folder {payload_path!r} is a link")
                if stat.S_ISDIR(found.st_mode):
                    shutil.rmtree(target)
                else:
                    target.unlink()
        except (OSError, ValueError) as exc:
            log.warning("payload_cleanup_failed", engine="E2", job_id=job_id, path=payload_path, error=str(exc))

    def _forget(self, job_id: int) -> None:
        """After a cancel's COMMIT: out of the queue, if a push ever brought it there, and out of the slot of
        D-117 if it was the job in doubt (it read queued, so E3's refusal had committed)."""
        self.queue.remove(job_id)
        if self._in_doubt is not None and self._in_doubt.job_id == job_id:
            self._settled()
            self._show_admission()

    def _push_missing(self) -> tuple[list[int], list[int]]:
        """Under E2's lock, make the queue match the queued rows (D-124): push every job queued in the database
        but missing from the queue, in (submitted_at, job_id) order, and drop every job it holds that reads
        cancelled (E2's own cancel whose COMMIT acknowledgement was lost, so _forget never ran; only E2
        cancels a queued job, and under this lock). A job that reads admitted or allocated stays: D-117 settles
        it. One tx("E2") with no row lock, then the changes; every move into or out of queued holds this
        lock, so no row read changes before it is acted on (D-104). Restarts the resync timer. Returns
        (pushed, dropped)."""
        self._next_resync = self._clock.monotonic() + RESYNC_S
        with tx("E2") as t:
            rows = t.execute(_QUEUED).fetchall()
            queued_ids = {row[0] for row in rows}
            stale = sorted(e.job_id for e in self.queue.in_fifo_order() if e.job_id not in queued_ids)
            dropped: list[int] = [row[0] for row in t.execute(_CANCELLED, (stale,)).fetchall()] if stale else []
        for job_id in dropped:
            self._forget(job_id)
        pushed: list[int] = []
        for job_id, user_id, need_class, submitted_at, cpu, ram, vram in rows:
            if job_id not in self.queue:
                self.queue.push(QueueEntry(job_id, user_id, need_class, submitted_at, Vector(cpu, ram, vram)))
                pushed.append(job_id)
        return pushed, dropped

    def _resync_queue(self) -> list[int]:
        """The periodic resync of D-106, run by run_cycle() under E2's lock once RESYNC_S has passed, paused or
        not: _push_missing(). A warning names the jobs it pushed or dropped; a run that changed nothing writes
        a DEBUG line. Staff get one alert when it pushed jobs (section 20). Returns the jobs it pushed."""
        start = self._clock.monotonic()
        pushed, dropped = self._push_missing()
        ms = _ms(self._clock.monotonic() - start)
        if pushed or dropped:
            log.warning("queue_resync", engine="E2", pushed=pushed, dropped=dropped, queued=len(self.queue), ms=ms,
                        detail="the queue and the queued rows disagreed: a lost COMMIT acknowledgement, or a push "
                               "or remove hook that failed (after_commit_failed)")
        else:
            log.debug("queue_resync", engine="E2", pushed=pushed, dropped=dropped, queued=len(self.queue), ms=ms)
        if pushed:
            _alert("queue_resync", f"{len(pushed)} job{'s' if len(pushed) > 1 else ''}: {', '.join(map(str, pushed[:20]))}")
        return pushed

    def _admission_state(self) -> _Admission:
        return (self._paused, self._pause_reason, self._policy,
                None if self._in_doubt is None else self._in_doubt.job_id)

    def _publish_admission(self) -> None:
        """The admission event (plan 8.4, D-123) with the whole admission state, so a page can draw it from any
        one event: paused, the pause reason, the policy, the job admission is halted behind (D-117) and the
        wall time. Sent under E2's lock, outside any transaction, so events leave in the order of the changes.
        A failed push is not raised (as D-47): the change stands, and in run_cycle()'s finally a raise would
        replace the cycle's own error. It is logged with its traceback once per state, and the state counts
        as sent only once a push succeeds, so _show_admission() sends it again (nothing else serves it)."""
        state = self._admission_state()
        paused, reason, policy, in_doubt = state
        try:
            engines().e4.publish({"type": "admission", "paused": paused, "reason": reason, "policy": policy,
                                  "in_doubt": in_doubt, "at": datetime.fromtimestamp(self._clock.time(), UTC).isoformat()})
        except Exception:  # noqa: BLE001 (logged with its traceback; a failed push must not undo the change or hide a cycle's error, D-123)
            if state != self._failed_state:
                self._failed_state = state
                log.exception("admission_event_failed", engine="E2", paused=paused, reason=reason, policy=policy,
                              in_doubt=in_doubt, detail="sent again at the end of each cycle until a push succeeds")
            return
        self._shown, self._failed_state = state, None

    def _show_admission(self) -> None:
        """At the end of each cycle, and when a cancel settles the job in doubt: publish the admission state if
        it differs from the last one pushed, so the job in doubt going in or settling (an administrator sees
        admission halted behind it) and any change whose event failed reach the pages."""
        if self._admission_state() != self._shown:
            self._publish_admission()

    def _end_cycle(self, outcome: str, tally: _Tally, waited_s: float, start: float) -> None:
        """The cycle line (D-119), for every cycle, failed ones included: held_ms measured each time,
        INFO when the cycle admitted or cancelled a job, its outcome changed, or it held the lock over
        SLOW_CYCLE_MS; DEBUG otherwise. The loop logs a failed cycle's error once per change."""
        held_ms = round((self._clock.monotonic() - start) * 1000, 1)
        doubt = self._in_doubt
        if doubt is not None and doubt.job_id != self._doubt_logged:
            self._doubt_logged = doubt.job_id
            log.warning("admission_in_doubt", engine="E2", job_id=doubt.job_id,
                        detail="admitted with no answer from allocate(); the next cycle calls allocate() first")
        changed = outcome != self._last_outcome
        self._last_outcome = outcome
        emit = (log.info if tally.admitted or tally.cancelled or changed or held_ms > SLOW_CYCLE_MS
                else log.debug)
        emit("admission_cycle", engine="E2", outcome=outcome, admitted=tally.admitted, cancelled=tally.cancelled,
             queued=len(self.queue), policy=self._policy, waited_ms=round(waited_s * 1000, 1), held_ms=held_ms)
        self._show_admission()  # never raises: a failed push is logged (D-123)

    def _spooled_inputs(self, inputs: object, source: object) -> object:
        """A Run's inputs, each resolved as _spooled() resolves the source (ValueError on the same grounds) and none
        the same file as another or as the source. More than RUN_MAX_INPUTS, or anything that is not a tuple of
        RunInput with a Path each, goes on untouched, so validate() refuses it (400) and a 6th input is never
        looked at."""
        if not isinstance(inputs, tuple):
            return inputs
        items = cast(tuple[object, ...], inputs)
        if len(items) > self._config.run_max_inputs or not all(
                isinstance(item, RunInput) and isinstance(item.path, Path) for item in items):
            return inputs
        seen: set[object] = {source}
        resolved: list[RunInput] = []
        for item in cast(tuple[RunInput, ...], items):
            path = self._spooled(item.path)
            if path in seen:
                raise ValueError("each input and the source must be a spool file of its own (D-90)")
            seen.add(path)
            resolved.append(RunInput(cast(Path, path), item.sample))
        return tuple(resolved)

    def _spooled(self, source: object) -> object:
        """The upload at source with every link resolved: validate() reads that path and _write_payload()
        moves it, never the path as given, so a link can never be validated as its target and then moved
        as a link. ValueError, before anything is read or written, unless it is a plain file with one name
        directly in DATA_DIR/spool and source itself is no link: E4-3 writes nothing else there (D-90), and
        through a second name (a hard link) the payload could change after validation. A value that is not
        a Path goes on to validate(), which answers 400 on source."""
        if not isinstance(source, Path):
            return source
        resolved = source.resolve()
        if (resolved.parent != self._config.data_dir.resolve() / "spool" or source.is_symlink()
                or not resolved.is_file() or resolved.stat().st_nlink != 1):
            raise ValueError("source must resolve to a plain file with one name directly in DATA_DIR/spool, "
                             "through no link (D-90)")
        return resolved

    def _write_payload(self, source: Path, file_name: FileName,
                       inputs: tuple[RunInput, ...] | None) -> tuple[Path, str]:
        """Moves the validated upload at source to DATA_DIR/payloads/<uuid4 hex>/<file_name> with os.replace:
        a rename, never a copy, so a spool on another drive fails loudly (D-90). For a Run (inputs not None) the
        inputs move first to inputs/<k>.in, k from 1 in the order given, beside inputs.json, a list of
        {"k": k, "sample": n or null}; a Run without inputs gets one empty input (D-194). The upload moves last,
        so only into a complete folder. The folder, created new, is what E1 mounts read-only for the sandbox
        user: it and inputs/ get PAYLOAD_FOLDER_MODE and its files PAYLOAD_FILE_MODE, whatever the umask or the
        mode the spool files had. Any failure removes the folder, and the inputs moved into it, and re-raises.
        Returns the folder and payload_path, the folder relative to DATA_DIR."""
        name = uuid.uuid4().hex
        root = self._config.data_dir.resolve()
        # Resolve payloads/ once it exists, never a folder that is not made yet: on Windows a path that another
        # submit's mkdir creates meanwhile can resolve with its \\?\ prefix kept, which fails the check (D-200).
        (root / "payloads").mkdir(exist_ok=True)
        payloads = (root / "payloads").resolve()
        if not payloads.is_relative_to(root):
            raise RuntimeError(f"payload folder {payloads / name} resolves outside DATA_DIR {root}")
        folder = payloads / name
        folder.mkdir()
        try:
            folder.chmod(PAYLOAD_FOLDER_MODE)
            if inputs is not None:
                _write_inputs(folder, inputs)
            os.replace(source, folder / file_name)
            (folder / file_name).chmod(PAYLOAD_FILE_MODE)  # os.replace keeps the spool file's own mode
        except BaseException:
            _remove(folder)
            raise
        return folder, f"payloads/{name}"


def _write_inputs(folder: Path, inputs: tuple[RunInput, ...]) -> None:
    """inputs/<k>.in and inputs.json of a Run (section 7, D-194), each input moved, never copied."""
    inside = folder / INPUTS_FOLDER
    inside.mkdir()
    inside.chmod(PAYLOAD_FOLDER_MODE)
    listing: list[dict[str, int | None]] = []
    if not inputs:  # a Run without inputs runs once, on an empty input
        (inside / "1.in").touch(exist_ok=False)
        (inside / "1.in").chmod(PAYLOAD_FILE_MODE)
        listing.append({"k": 1, "sample": None})
    for k, item in enumerate(inputs, start=1):
        os.replace(item.path, inside / f"{k}.in")
        (inside / f"{k}.in").chmod(PAYLOAD_FILE_MODE)
        listing.append({"k": k, "sample": item.sample})
    (folder / INPUTS_LIST).write_bytes(json.dumps(listing).encode())
    (folder / INPUTS_LIST).chmod(PAYLOAD_FILE_MODE)


def insert_job(t: Tx, user_id: str, req: SubmitRequest, need_class: int, payload_path: str,
               language: Language, lab_session_id: int | None = None) -> tuple[int, datetime]:
    """Insert one queued job in the caller's tx("E2") and return its job_id and submitted_at; lab_session_id is the
    evaluation of req.sitting_id. The state trigger demands app.actor and app.reason on the INSERT too (JT002) and
    writes the first history row; both settings are emptied again for the rest of the transaction. submit() and the
    test factory make_job both insert through here (D-81)."""
    set_actor(t, "E2", "submitted")
    row = t.execute(_INSERT, (user_id, req.workload_type, lab_session_id, req.sitting_id, req.problem_id,
                              req.cpu_millicores, req.ram_mib, req.vram_mib, req.time_limit_s, need_class, payload_path,
                              language)).fetchone()
    clear_actor(t)
    if row is None:
        raise RuntimeError("INSERT INTO jobs returned no row")
    return row[0], row[1]


class _Read(NamedTuple):
    refs: Refs
    active: list[tuple[int, str, str, str]]  # the student's active jobs of the types that limit this one
    arrived: float                           # when the request counts as having arrived, its receipt counted in
    arrived_at: datetime | None              # the same of a sitting's Submit, on the database's clock


def _read_refs(req: SubmitRequest, user_id: str, limited: bool, clock: Clock, arrived: float, sent: Sent | None,
               receipts: Receipts) -> _Read:
    """Every workload type, the problem (its limits and case count) and the user's sitting that the request names (only
    when the id is an integer), the allocatable maxima, read on every submit so a capacity.py run counts at once
    (D-78), and the active jobs of a user who is limited. A sitting's Submit that was turned away before counts as of its
    first arrival. One read-only transaction, no lock, no retry."""
    with tx("E2") as t:
        types = {code: WorkloadType(need_class, limit) for code, need_class, limit in t.execute(_TYPES).fetchall()}
        problem = None
        if req.workload_type in (CODE_EVAL, CODE_RUN) and type(req.problem_id) is int:
            row = t.execute(_PROBLEM, (req.problem_id,)).fetchone()
            problem = None if row is None else Problem(row[0], row[1], row[2])
        sitting = arrived_at = None
        if type(req.sitting_id) is int:
            if req.workload_type == CODE_EVAL:
                if sent is not None:
                    arrived = receipts.first_arrival(sent, arrived, partial(_ended_ago, t))
                arrived_at = _arrival(t, clock, arrived)
            sitting = _read_sitting(t, _SITTING, req, user_id, arrived_at)
        most = read_allocatable(t)
        active = sorted(t.execute(ACTIVE_JOBS, (user_id, _SEEN[req.workload_type]))) if limited else []
    return _Read(Refs(types, problem, sitting, most.cpu_millicores, most.ram_mib, most.vram_mib), active, arrived, arrived_at)


def _ended_ago(t: Tx, job_id: int) -> float | None:
    """The seconds since the job ended, None while it is active, on the database's clock."""
    row = t.execute(_ENDED_AGO, (job_id,)).fetchone()
    return None if row is None else row[0]


def _arrival(t: Tx, clock: Clock, arrived: float) -> datetime:
    """The moment arrived of clock's monotonic(), on the database's clock, which alone judges a deadline (section 20).
    Worked out once and before any lock, so that no wait moves it; the time that the answer took counts for the student."""
    row = t.execute("SELECT clock_timestamp()").fetchone()
    if row is None:
        raise RuntimeError("SELECT clock_timestamp() returned no row")
    return row[0] - timedelta(seconds=clock.monotonic() - arrived)


def _read_sitting(t: Tx, query: LiteralString, req: SubmitRequest, user_id: str,
                  arrived_at: datetime | None) -> SittingRef | None:
    """The user's sitting that req names, by _SITTING or, locked, by _LOCK_SITTING."""
    problem_id = req.problem_id if type(req.problem_id) is int else None
    row = t.execute(query, {"arrived": arrived_at, "problem_id": problem_id, "sitting_id": req.sitting_id,
                            "user_id": user_id}).fetchone()
    if row is None:
        return None
    lab_session_id, kind, in_time, locked, languages, has_problem = row
    submits = 0
    if kind == EXAM and has_problem and req.workload_type == CODE_EVAL:
        counted = t.execute(_SUBMITS, (req.sitting_id, problem_id)).fetchone()
        submits = 0 if counted is None else counted[0]
    return SittingRef(lab_session_id, kind, in_time, locked, tuple(languages), has_problem, submits)


def _refusing(type_code: str, rows: list[tuple[int, str, str, str]]) -> int | None:
    """The lowest job_id among the student's active jobs that refuse a submit of type_code (section 15)."""
    refused_by = REFUSED_BY.get(type_code, ())
    ids = [job_id for job_id, code, _state, _path in rows if code in refused_by]
    return min(ids) if ids else None


def _of_a_sitting(req: SubmitRequest) -> bool:
    """Whether req is a sitting's Submit, by fields that validate() would take."""
    return req.workload_type == CODE_EVAL and type(req.sitting_id) is int and type(req.problem_id) is int


def _still_running(job_id: int) -> ApiError:
    return ApiError(409, f"job {job_id} is still running", job_id=job_id)


def _log_refusal(user_id: str, refusal: ApiError, **fields: object) -> None:
    """submit_refused: INFO for the user's own (400, 403, 409), WARNING for a 503, which means E2's lock was held
    over SUBMIT_LOCK_WAIT_S, for a sitting's Submit SITTING_LOCK_WAIT_S."""
    emit = log.warning if refusal.status == 503 else log.info
    emit("submit_refused", engine="E2", user_id=user_id, status=refusal.status, field=refusal.field,
         error=refusal.error, job_id=refusal.job_id, **fields)


def read_allocatable(t: Tx) -> Vector:
    """The allocatable maxima (D-78): total - reserved of the cpu and the ram row and of the largest GPU,
    0 when there is none. This is E2's one read of E3's resources table (kind, total, reserved in
    db/schema.sql, plan 4.2): no port gives totals, only free capacity (message 3). RuntimeError when
    no cpu or ram row exists, that is when no capacity is loaded."""
    maxima: dict[str, int] = {kind: high for kind, high in t.execute(_MAXIMA).fetchall()}
    if "cpu" not in maxima or "ram" not in maxima:
        raise RuntimeError("no capacity loaded: resources has no cpu or ram row; run scripts/capacity.py")
    return Vector(maxima["cpu"], maxima["ram"], maxima.get("gpu", 0))


def _move(job_id: int, to_state: JobState, reason: str) -> None:
    """One move of a queued job in its own tx("E2"); expected="queued" makes it atomic (D-65)."""
    with tx("E2") as t:
        transition(t, job_id, to_state, "E2", reason, expected="queued")


def _cancel_oversized(entry: QueueEntry, drop_files: Callable[[int, str, str], None]) -> bool:
    """In one tx("E2"): read the maxima and, only when entry can never fit, move it queued to cancelled
    (D-116). The log line is the first hook after COMMIT, so it never claims a cancel that failed; the
    job's Run inputs or archive go after its event (D-199)."""
    with tx("E2") as t:
        most = read_allocatable(t)
        if not oversized(entry.vector, most):
            return False
        row = t.execute(_PAYLOAD, (entry.job_id,)).fetchone()
        t.after_commit(partial(log.warning, "admission_oversized", engine="E2", job_id=entry.job_id,
                               cpu_millicores=entry.vector.cpu_millicores, ram_mib=entry.vector.ram_mib,
                               vram_mib=entry.vector.vram_mib, allocatable=[most.cpu_millicores, most.ram_mib,
                                                                            most.vram_mib]))
        transition(t, entry.job_id, "cancelled", "E2", OVERSIZED, expected="queued")
        if row is not None:
            t.after_commit(partial(drop_files, entry.job_id, row[0], row[1]))
    return True


def _job_state(job_id: int) -> str | None:
    """The job's state now, None for no row; one read in tx("E2"), no lock."""
    with tx("E2") as t:
        row = t.execute(_STATE, (job_id,)).fetchone()
    return None if row is None else row[0]


def _log_submit(job_id: int, user_id: str, req: SubmitRequest, accepted: Accepted, start: float, asked: float,
                locked: float, replaced: list[int]) -> None:
    """The submit's first hook after COMMIT (D-80; the hooks of the Runs it replaced run before it): ms since
    submit() began, waited_ms for E2's lock and held_ms from taking it to COMMIT, retries included; the push,
    the event and the wake that follow are not counted. replaced names the Runs this Submit cancelled."""
    now = _CLOCK.monotonic()
    log.info("submit", engine="E2", job_id=job_id, user_id=user_id, type_code=req.workload_type,
             sitting_id=req.sitting_id, need_class=accepted.need_class, file=accepted.file_name,
             cpu_millicores=accepted.vector.cpu_millicores, ram_mib=accepted.vector.ram_mib,
             vram_mib=accepted.vector.vram_mib, time_limit_s=accepted.time_limit_s, replaced=replaced,
             ms=_ms(now - start), waited_ms=_ms(locked - asked), held_ms=_ms(now - locked))


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def _publish(event: dict[str, Any]) -> None:
    engines().e4.publish(event)


def _alert(kind: str, detail: str) -> None:
    """An alert for staff (section 20), outside every transaction; publish() never waits, so E2's lock may be held.
    Never raises: the line logged before it stands, and the submit or the cycle goes on."""
    try:
        _publish({"type": "alert", "kind": kind, "job_id": None, "detail": detail})
    except Exception:  # noqa: BLE001 (logged; a board that fails must not change what E2 does)
        log.exception("alert_failed", engine="E2", kind=kind)


def _remove(folder: Path) -> None:
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        log.warning("payload_cleanup_failed", engine="E2", path=str(folder), error=str(exc))
