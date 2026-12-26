"""The supervisor (plan 9.5, D-07, D-08): one thread per attempt, which alone writes the attempt's rows and alone
calls other engines for it, each call only once its transaction has committed and no E1 lock is held (invariant 3).

1. Check: the attempt's folder is made (new_run(), before anything can end the attempt), then the job row is locked;
   a job no longer allocated closes the attempt as not_started.
2. Start: the payload and the worker's spec are prepared and the sandbox started. Any failure ends the job as
   cancelled with no requeue (D-06, PRODUCT_SPEC section 22 row 18), and the breaker of section 20 counts it.
3. Running: started_at and running commit together; then E4 registers the worker, the deadline starts
   (time_limit_s on the clock) and the worker is launched.
4. Watch: every beat goes to E4 (False: E4 has declared the worker lost and owns the rest, D-08); a worker whose
   output ends without done is E4's too, which sees the silence (FR-12).
5. Finish: on done, oom, error or the deadline, E4's close_worker() decides who ends the attempt (D-08). The
   timeout flag is set before anything is killed; then the worker is killed, the sandbox stopped and confirmed gone,
   the result kept (a Submit's verdicts and cases.json, or result.json), and test_results, the attempt's end and the
   terminal state commit in one transaction. Only after that COMMIT: release, the payload's files (D-199), the
   attempt's folder cut down to its result, and the results of the user's older jobs of the type (the owner's bound
   of 2026-12-01). A stop that cannot be confirmed releases nothing (invariant 4) and alerts staff. An end that
   cannot be saved within SAVE_RETRY_S never fails the job: it goes back to E4 as a lost worker (D-222).

A database or connection error never fails or cancels a job by itself (CLAUDE.md invariant 10, D-223): the job is
retried as a lost worker (FR-14) or waits for recovery.
"""
from __future__ import annotations

import errno
import threading
import traceback
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import partial
from typing import Final, Literal, TypeVar

import psycopg

from app.common.clock import Clock
from app.common.db import retrying, tx
from app.common.errors import IllegalTransition, NotFound, StopNotConfirmed
from app.common.logging import log
from app.common.ports import engines
from app.common.types import SANDBOX_FAILING, AlreadyReleased, Limits
from app.config import Config
from app.e1_execution.files import CaseFiles, Files, InputFile, Payload, RunFolder, cut_to, prune, same_bytes
from app.e1_execution.judge import (COMPILATION_ERROR, OUTPUT_KEPT_BYTES, CaseResult, Judged, SampleVerdict, Shown,
                                    exited, judge_cases, ran_verdict, sample_verdict, write_cases, write_result)
from app.e1_execution.launcher import Bad, Eof, Launcher, Received, Worker
from app.e1_execution.sandbox import ExecResult, SandboxRunner, SandboxSpec
from app.e1_execution.worker import Line, Plan, Spec, Step
from app.e4_monitoring.state import JobState, transition

T = TypeVar("T")
CODE_EVAL: Final = "code_eval"
CODE_RUN: Final = "code_run"
PYTHON_ML: Final = "python_ml"
ARCHIVE: Final = "payload.zip"
# Section 20's breaker (proposal): this many start failures within the window pause admission, once.
BREAKER_FAILURES: Final = 3
BREAKER_WINDOW_S: Final = 60.0
START_FAILED: Final = "sandbox failed to start"  # D-06
PREPARE_FAILED: Final = "the job's files could not be prepared"
ARCHIVE_LATER: Final = "python_ml archives run from E1-3b on"  # the owner's move of payload.zip to E1-3 (D-262)
ML_LATER: Final = "python_ml jobs run from slice E1-3b on, in the ML image"  # a runner without ML (D-268)
SERVER_FAILED: Final = "the server failed to run the job"  # a fault that is no database error (D-219, D-223)
RELEASE_TRIES: Final = 3
RELEASE_RETRY_S: Final = 1.0
# The owner's decision of 2026-12-02 (D-222; the numbers are proposals): an end's save is tried again with backoff,
# the first wait SAVE_BACKOFF_S, doubled up to SAVE_BACKOFF_MAX_S, until SAVE_RETRY_S have passed since its first try.
SAVE_RETRY_S: Final = 60.0
SAVE_BACKOFF_S: Final = 1.0
SAVE_BACKOFF_MAX_S: Final = 16.0
_CAUSES_READ: Final = 8  # how far database_fault() follows the causes of an error
RESULTS_KEPT: Final = 5   # a user's latest jobs of one type that keep their results (the owner's bound, 2026-12-01)
RESULTS_SWEPT: Final = 5  # the older ones looked at after each ending of that type
WAIT_S: Final = 0.2       # the longest single wait for a line (plan 9.5)
WORKER_END_S: Final = 5.0  # after the confirmed stop, how long the worker gets to end, on the clock
WORKER_JOIN_S: Final = 5.0  # real seconds: a bound on a thread or process that has ended, not a timer of the attempt

_CLOSE: Final = ("UPDATE attempts SET ended_at = clock_timestamp(), end_reason = %s, verdict = %s, peak_ram_mib = %s "
                 "WHERE attempt_id = %s AND ended_at IS NULL")
# The owner's bound on results (D-215), as the code review of E1-2 corrected it: a user's jobs of one type are ranked
# by job_id, newest first, among those that ran (that have an attempt; a Run a Submit replaced while queued never
# did, and holds no result). OLDER_RESULTS: the ended attempts of the jobs ranked RESULTS_KEPT + 1 onwards, as many
# jobs as the window, one range of jobs_user_type_idx (a live attempt is never touched).
OLDER_RESULTS: Final = ("SELECT a.job_id, a.attempt_no, a.attempt_id FROM attempts a "
                        "JOIN (SELECT j.job_id FROM jobs j WHERE j.user_id = %s AND j.type_code = %s "
                        "AND EXISTS (SELECT 1 FROM attempts r WHERE r.job_id = j.job_id) "
                        "ORDER BY j.job_id DESC OFFSET %s LIMIT %s) older ON older.job_id = a.job_id "
                        "WHERE a.ended_at IS NOT NULL ORDER BY a.job_id, a.attempt_no")
# The user's jobs of the type that run now, on jobs_active_user_idx (whose predicate the first list matches word for
# word): each can push a kept result one rank down before the next ending, so the window grows by as many.
RUNNING_OF_TYPE: Final = ("SELECT count(*) FROM jobs WHERE user_id = %s AND type_code = %s "
                          "AND state IN ('queued', 'admitted', 'allocated', 'running') "
                          "AND state IN ('allocated', 'running')")
# The user's jobs of the type newer than the ending one that ran: its own rank less one, and how far down a burst of
# them can have pushed older results (endings of a burst may all commit before any of them sweeps). One range of
# jobs_user_type_idx, as long as the jobs dispatched while the ending one ran: none for a student, whose Runs and
# python_ml jobs run one at a time (section 15).
NEWER_THAT_RAN: Final = ("SELECT count(*) FROM jobs j WHERE j.user_id = %s AND j.type_code = %s AND j.job_id > %s "
                         "AND EXISTS (SELECT 1 FROM attempts r WHERE r.job_id = j.job_id)")
_ENDED_ATTEMPTS: Final = ("SELECT job_id, attempt_no, attempt_id FROM attempts WHERE job_id = %s "
                          "AND ended_at IS NOT NULL ORDER BY attempt_no")


class StartBreaker:
    """Section 20, with the owner's rule of 2026-12-01: when the sandbox cannot start (Docker down, an image missing),
    queued jobs should wait rather than fail one by one. failed() is True for the failure that makes BREAKER_FAILURES
    within BREAKER_WINDOW_S: the caller pauses admission, then calls paused(), and the breaker is tripped. While it is
    tripped, each failure comes with E2Port.admission_state().paused, read by the caller outside every lock: while
    admission is paused nothing counts; once it is not (an administrator resumed it), the window restarts empty with
    that failure as its first, so BREAKER_FAILURES more pause admission again. Between the trip and paused() no failure
    counts, so a resume is never read before the pause it would undo. A pause that could not be made (pause_failed())
    is asked for again at the very next failure. A start that succeeds empties the window and never resumes admission:
    an administrator does, once a test job starts. Thread-safe; it calls no engine."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: deque[float] = deque()
        self._state: Literal["armed", "pausing", "tripped", "retry"] = "armed"

    @property
    def tripped(self) -> bool:
        """Whether the next failure needs admission's state; read without the lock, failed() decides under it."""
        return self._state == "tripped"

    def failed(self, admission_paused: bool | None = None) -> bool:
        """A start failed. admission_paused: E2Port.admission_state().paused when tripped was True, None when it was
        not read or E2 could not say (the breaker then stays tripped)."""
        with self._lock:
            now = self._clock.monotonic()
            if self._state == "pausing":
                return False
            if self._state == "retry":  # the last pause could not be made: this failure asks for it again
                self._state = "pausing"
                return True
            if self._state == "tripped":
                if admission_paused is not False:
                    return False
                self._state = "armed"  # resumed: this failure is the first of a new window
                self._failures.clear()
            while self._failures and self._failures[0] <= now - BREAKER_WINDOW_S:
                self._failures.popleft()
            self._failures.append(now)
            if len(self._failures) < BREAKER_FAILURES:
                return False
            self._state = "pausing"
            self._failures.clear()
            return True

    def paused(self) -> None:
        """The pause that failed() asked for has been made: from now on a failure reads admission's state."""
        with self._lock:
            if self._state == "pausing":
                self._state = "tripped"

    def pause_failed(self) -> None:
        """The pause that failed() asked for could not be made: the next failure asks for it again, at once."""
        with self._lock:
            if self._state == "pausing":
                self._state = "retry"

    def succeeded(self) -> None:
        with self._lock:
            self._failures.clear()


class ServerFaults:
    """The attempts in a row that ended by the server's fault, and of how many users, for the watchdog's jobs_failing
    (C-1c): a sandbox that did not start or broke, a bug here, a worker that was lost. Any other end of a program that ran
    ends the row, a time or memory limit too: the server did its part. One user's program that breaks its own sandbox
    stays one user, however often it runs. Holds at most the user_ids of the accounts. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts = 0
        self._users: set[str] = set()

    def ended(self, user_id: str, by_server: bool) -> None:
        with self._lock:
            if by_server:
                self._attempts += 1
                self._users.add(user_id)
            else:
                self._attempts = 0
                self._users.clear()

    def in_a_row(self) -> tuple[int, int]:
        with self._lock:
            return self._attempts, len(self._users)


# Failures to prepare a job's files that every job meets, by errno: a disk that is full, read only, failing or out of
# file handles (the silent-failure review of E1-2).
SYSTEMIC_ERRNOS: Final = frozenset(number for number in (getattr(errno, name, None) for name in (
    "ENOSPC", "EIO", "EROFS", "EDQUOT", "EMFILE", "ENFILE")) if number is not None)


def systemic(error: BaseException) -> bool:
    """Whether a failure to read a job's payload or its problem's cases, or to write its spec, is one every job meets
    (SYSTEMIC_ERRNOS), which feeds the breaker, rather than that job's or its problem's own: a payload, a case file or
    a path that is not as E2 or E1-4 wrote it (BadPayload, UnsafePath and BadArchive are ValueErrors, a missing case
    file is FileNotFoundError, a problem folder with the wrong owner EACCES). One broken problem must not pause
    admission for a whole lab (the reviews of E1-2). A failure to make the attempt's folder counts whatever its errno:
    every job writes runs/."""
    return isinstance(error, OSError) and error.errno in SYSTEMIC_ERRNOS


def database_fault(error: BaseException) -> bool:
    """Whether error is a database or connection error (a dropped connection, a pool timeout, a server that does not
    answer: any psycopg.Error), or was raised from one, which never fails or cancels a job by itself (CLAUDE.md
    invariant 10, D-223). Follows at most _CAUSES_READ causes, so a cause that loops ends the search."""
    cause: BaseException | None = error
    for _ in range(_CAUSES_READ):
        if cause is None:
            return False
        if isinstance(cause, psycopg.Error):
            return True
        cause = cause.__cause__
    return False


def stop_and_confirm(runner: SandboxRunner, clock: Clock, job_id: int, grace_s: float, confirm_s: float) -> None:
    """Message 9's stop: every sandbox labelled with job_id is stopped (SIGTERM, SIGKILL after grace_s) and removed,
    then confirmed gone within confirm_s on the clock. StopNotConfirmed when one is still there, or when the runner
    cannot tell (an empty list is the only confirmation, invariant 4)."""
    deadline = clock.monotonic() + confirm_s
    try:
        for name in runner.list_sandboxes(job_id):
            runner.stop(name, grace_s)
            runner.remove(name)
        while left := runner.list_sandboxes(job_id):
            wait_s = deadline - clock.monotonic()
            if wait_s <= 0:
                raise StopNotConfirmed(f"job {job_id}: {', '.join(left)} still there after {confirm_s:g} s")
            clock.wait(threading.Event(), min(WAIT_S, wait_s))
    except StopNotConfirmed:
        raise
    except Exception as exc:  # noqa: BLE001 (SandboxError, or whatever a runner raises: a stop is never assumed)
        raise StopNotConfirmed(f"job {job_id}: the runner cannot tell whether its sandboxes are gone: {exc!r}") from exc


@dataclass(frozen=True)
class Context:
    """What the supervisors of one E1Service share."""
    config: Config
    runner: SandboxRunner
    launcher: Launcher
    clock: Clock
    files: Files
    breaker: StartBreaker
    faults: ServerFaults
    forget: Callable[[Supervisor], None]  # takes an ended supervisor out of the service's registry


@dataclass(frozen=True)
class _Job:
    type_code: str
    problem_id: int | None
    user_id: str
    time_limit_ms: int | None                   # the problem's, per case or per input before the factor
    cases: tuple[tuple[int, str, str], ...]     # a Submit's test_cases rows


@dataclass(frozen=True)
class _Outcome:
    state: JobState                 # completed, failed or cancelled
    reason: str
    end_reason: str                 # attempts.end_reason
    verdict: str | None = None
    rows: tuple[CaseResult, ...] = ()
    peak_ram_mib: int | None = None  # attempts.peak_ram_mib, only once completed (D-317)


def stored_peak(results: Iterable[ExecResult], booked_mib: int) -> int | None:
    """attempts.peak_ram_mib of an attempt that completed (D-317): the highest peak measured among its runs or cases,
    None when none was measured. The program's own user writes the measurement (D-265), so what is stored is at most
    the booked memory, and a run that timed out counts as not measured: the kill ends the measuring as well, and what is
    read then is what the program wrote."""
    peaks = [result.peak_ram_mib for result in results if result.peak_ram_mib is not None and not result.timed_out]
    return min(max(peaks), booked_mib) if peaks else None


class _Later(Exception):
    """A python_ml job that runs from slice E1-3b on (D-262, D-268): it ends before start with reason, uncounted."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Supervisor:
    def __init__(self, ctx: Context, job_id: int, attempt_id: int, attempt_no: int, limits: Limits,
                 file_ref: str) -> None:
        self._ctx = ctx
        self.job_id = job_id
        self.attempt_id = attempt_id
        self.attempt_no = attempt_no
        self.limits = limits
        self.file_ref = file_ref
        self.name = f"job-{job_id}-a{attempt_no}"  # the sandbox's
        self._thread = threading.Thread(target=self._main, daemon=True, name=f"e1-supervisor-{job_id}-a{attempt_no}")
        # Guards _abandoned and the two things stop() must never miss: the sandbox's start and the worker's launch.
        self._phase = threading.Lock()
        self._abandoned = False
        self._worker: Worker | None = None
        self._run: RunFolder | None = None
        self._job: _Job | None = None
        self._payload: Payload | None = None
        self._plan: Plan = "once"
        self._cases: tuple[CaseFiles, ...] = ()
        self._deadline = 0.0
        # What the worker reported, and how the attempt ends.
        self._compiled: bool | None = None
        self._case_results: dict[int, ExecResult] = {}
        self._input_results: dict[int, ExecResult] = {}
        self._ran: ExecResult | None = None
        self._cause: Literal["done", "oom", "error"] | None = None
        self._detail = ""
        self._timed_out = False  # the timeout flag (plan 9.5): set before anything is killed
        self._eof = False
        self._first_failing: int | None = None
        self._registered = False  # E4 registered the worker: its liveness row exists
        self._closing = False  # close_worker() was called: if it raised, whether it closed the row is unknown (D-222)
        self._claimed = False  # close_worker() gave this supervisor the end of the attempt (D-08)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout_s: float) -> bool:
        if self._thread.ident is None:  # never started (dispatch() could not start it): nothing to wait for
            return True
        self._thread.join(timeout_s)
        return not self._thread.is_alive()

    def end_unstarted(self) -> None:
        """dispatch() could not start this supervisor's thread (no thread left to start): on the dispatching thread,
        staff are alerted and the attempt ends as the server's failure, cancelled and released, so the job does not
        hold its allocation with nothing to end it; no sandbox was started and no file made (the silent-failure review
        of E1-2). Never raises: what cannot be done is logged and left to the reconciliation at startup."""
        cancelled = False
        try:
            job = self._cancel(SERVER_FAILED, "crash")
            cancelled = True
            self._alert("dispatch_failed" if job is not None else "attempt_end_refused")
            if job is not None:
                type_code, user_id = job
                self._ctx.faults.ended(user_id, by_server=True)
                self._release()
                self._ctx.files.drop_ended_job_files(self.job_id, type_code, self.file_ref)
        except Exception:  # noqa: BLE001 (the database is down too: alerted, left to E4's pass, which runs the job again)
            log.exception("dispatch_cleanup_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            if not cancelled:
                self._alert("attempt_left_for_recovery")

    def abandon(self, timeout_s: float | None = None) -> bool:
        """stop() takes the attempt over (message 9): no sandbox is started and no worker launched from now on, the
        worker is killed, and the thread ends without writing anything. True. With timeout_s (shutdown()'s bound),
        a sandbox start or a worker launch in progress is waited for that many real seconds at most (E1-3's docker
        run can take until its CLI's timeout): past them the flag is set all the same and False returned. The start
        then finishes and the thread launches nothing after it, but it may commit the job's running first; a worker
        whose launch was in progress runs on. Either is left as a crash leaves it, for the reconciliation."""
        if not self._phase.acquire(timeout=-1 if timeout_s is None else timeout_s):
            self._abandoned = True  # read by the thread at its next step
            return False
        try:
            self._abandoned = True
            worker = self._worker
        finally:
            self._phase.release()
        if worker is not None:
            worker.kill()
            worker.channel.arrived.set()
        return True

    def join_worker(self, timeout_s: float) -> bool:
        """For stop(), once the sandbox is gone: the worker has ended (a thread worker ends after its command
        raised)."""
        worker = self._worker
        return worker is None or worker.join(timeout_s)

    # ---- the thread ----------------------------------------------------------------------------------------

    def _main(self) -> None:
        try:
            with self._phase:
                abandoned = self._abandoned
            if abandoned:  # shutdown() or stop() came before dispatch() started this thread: it begins nothing, no
                return     # folder and no query; the open attempt is the reconciliation's or stop()'s
            self._attempt()
        except Exception as fault:  # noqa: BLE001 (a fault: logged with its traceback, alerted, and handed on by _abort)
            log.exception("supervisor_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            self._alert("supervisor_failed", fault)
            self._end_worker()
            self._abort(fault)
        finally:
            self._ctx.forget(self)

    def _abort(self, fault: Exception) -> None:
        """After an unexpected fault, with the fault logged, staff alerted and this supervisor's own worker killed by
        _main(). Who handles the attempt next:
        - E4, for a worker it registered that no one has claimed (the owner's decision of 2026-12-01, D-220): the
          supervisor touches the job no more, no beat reaches E4 any longer, and E4's sweep recovers it as a lost
          worker, requeued while retries remain (FR-14). When the fault came from close_worker() itself, whether that
          closed the worker's row is unknown, so the claim is given back too (a row still alive stays as it is, D-222).
        - After a database or connection error, never a failed or cancelled job (CLAUDE.md invariant 10, D-223): once
          the stop is confirmed, an attempt this supervisor claimed goes back to E4, and one E4 never registered (no
          liveness row for its sweep to find) waits for the reconciliation at startup, alerted (_unsaved).
        - After any other fault (a bug), E1 ends the attempt as the server's failure once its stop is confirmed, so the
          job does not hold its allocation until a restart with nothing to end it (D-219); release follows the COMMIT,
          and an end that cannot be saved goes to _unsaved as well.
        Never raises: what cannot be done is logged and left to the reconciliation at startup (plan 10.7)."""
        if self._registered and not self._claimed:
            if self._closing:
                self._give_back()
            else:
                log.warning("attempt_left_to_e4", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            return
        try:
            if not self._stop_and_confirm():
                return
            if database_fault(fault):
                self._unsaved()
                return
            try:
                ended = self._saving(self._abort_once, "supervisor_abort_failed")
            except Exception:  # noqa: BLE001 (each try was logged by _saving; handed on, alerted)
                self._unsaved()
                return
            if ended is None:
                return
            type_code, user_id, moved = ended
            if moved:
                self._ctx.faults.ended(user_id, by_server=True)
            self._release()
            if moved:
                self._ctx.files.drop_ended_job_files(self.job_id, type_code, self.file_ref)
                self._remove_run()
        except Exception:  # noqa: BLE001 (logged; the job is left to the reconciliation at startup)
            log.exception("supervisor_abort_gave_up", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)

    def _saving(self, fn: Callable[[], T], event: str) -> T:
        """fn, one whole transaction that saves an end, tried again after any fault but a decided refusal
        (IllegalTransition, NotFound), with backoff on the clock (SAVE_BACKOFF_S, doubled up to SAVE_BACKOFF_MAX_S)
        until SAVE_RETRY_S have passed since the first try (the owner's decision of 2026-12-02, D-222); each fault is
        logged as event with its try's number, and the last one raised. For the ends that nothing else would make, a
        stated deviation from CLAUDE.md's retry rule, as release's (D-219)."""
        clock = self._ctx.clock
        until = clock.monotonic() + SAVE_RETRY_S
        wait_s = SAVE_BACKOFF_S
        attempt = 0
        while True:
            attempt += 1
            try:
                return retrying(fn)
            except (IllegalTransition, NotFound):
                raise
            except Exception:  # noqa: BLE001 (a pool timeout, a dropped connection: logged, tried again, then raised)
                log.exception(event, engine="E1", job_id=self.job_id, attempt_id=self.attempt_id, attempt=attempt)
                left = until - clock.monotonic()
                if left <= 0:
                    raise
                clock.wait(threading.Event(), min(wait_s, left))
                wait_s = min(wait_s * 2, SAVE_BACKOFF_MAX_S)

    def _abort_once(self) -> tuple[str, str, bool] | None:
        """The job ended as the server's failure if it is allocated or running: (its type, its user, True). One that has
        ended already (the fault came after its end committed) is only released: the same with False. None for any
        other state, which is not E1's to end."""
        with tx("E1") as t:
            row = t.execute("SELECT state, type_code, user_id FROM jobs WHERE job_id = %s FOR UPDATE",
                            (self.job_id,)).fetchone()
            if row is None:
                return None
            state, type_code, user_id = row
            if state in ("completed", "failed", "cancelled"):
                return type_code, user_id, False
            if state not in ("allocated", "running"):
                return None
            t.execute(_CLOSE, ("crash", None, None, self.attempt_id))
            transition(t, self.job_id, "cancelled" if state == "allocated" else "failed", "E1", SERVER_FAILED,
                       expected=state)
            return type_code, user_id, True

    def _attempt(self) -> None:
        try:
            self._run = self._ctx.files.new_run(self.job_id, self.attempt_no)
        except (OSError, ValueError) as exc:  # UnsafePath is a ValueError: a link where runs/<job_id> should be
            self._not_run(PREPARE_FAILED, exc, counted=isinstance(exc, OSError))  # every job writes runs/
            return
        self._job = self._check()
        if self._job is None:
            return
        try:
            self._prepare(self._job, self._run)
        except _Later as later:
            self._not_run(later.reason, None, counted=False)
            return
        except (OSError, ValueError) as exc:  # BadPayload, UnsafePath, a case file missing, the disk
            self._not_run(PREPARE_FAILED, exc, counted=systemic(exc))
            return
        if not self._start() or not self._running():
            return
        self._watch()
        if self._cause is not None or self._timed_out:
            self._end()

    # ---- 1 to 3 ----------------------------------------------------------------------------------------------

    def _check(self) -> _Job | None:
        """Step 1: the job row locked; a job no longer allocated closes the attempt as not_started."""
        job, state = retrying(self._check_once)
        if job is None:
            log.warning("attempt_not_started", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                        state=state)
            self._remove_run()
        return job

    def _check_once(self) -> tuple[_Job | None, str]:
        with tx("E1") as t:
            row = t.execute("SELECT state, type_code, problem_id, user_id FROM jobs WHERE job_id = %s FOR UPDATE",
                            (self.job_id,)).fetchone()
            if row is None:
                raise NotFound(f"job {self.job_id}")
            state, type_code, problem_id, user_id = row
            if state != "allocated":
                t.execute(_CLOSE, ("not_started", None, None, self.attempt_id))
                return None, state
            limit = None
            if problem_id is not None:
                found = t.execute("SELECT time_limit_ms FROM problems WHERE problem_id = %s", (problem_id,)).fetchone()
                limit = None if found is None else found[0]
            cases: tuple[tuple[int, str, str], ...] = ()
            if type_code == CODE_EVAL:
                cases = tuple((n, i, e) for n, i, e in t.execute(
                    "SELECT case_no, input_path, expected_path FROM test_cases WHERE problem_id = %s ORDER BY case_no",
                    (problem_id,)).fetchall())
            return _Job(type_code, problem_id, user_id, limit, cases), state

    def _prepare(self, job: _Job, run: RunFolder) -> None:
        """The payload, a Submit's cases (each resolved once and kept for judge_cases(), D-142) and the worker's spec,
        which names input paths only, never an expected output."""
        ctx = self._ctx
        payload = ctx.files.payload(self.file_ref, with_inputs=job.type_code == CODE_RUN)
        self._payload = payload
        if payload.source == ARCHIVE:
            raise _Later(ARCHIVE_LATER)
        if job.type_code == PYTHON_ML and not ctx.runner.runs_ml:
            raise _Later(ML_LATER)
        steps: tuple[Step, ...] = ()
        if job.type_code == CODE_EVAL:
            if job.time_limit_ms is None or not job.cases:
                raise ValueError(f"problem {job.problem_id} has no limit or no cases")
            self._cases = tuple(ctx.files.case(n, i, e) for n, i, e in job.cases)
            self._plan = "cases"
            steps = tuple(Step(case.case_no, str(case.input), job.time_limit_ms) for case in self._cases)
        elif job.type_code == CODE_RUN:
            # Inside a problem each input gets the problem's limit, in the playground PLAYGROUND_INPUT_S (section 7).
            per_input_ms = job.time_limit_ms if job.problem_id is not None else round(
                ctx.config.playground_input_s * 1000)
            if per_input_ms is None:
                raise ValueError(f"problem {job.problem_id} has no limit")
            self._plan = "inputs"
            steps = tuple(Step(item.k, str(item.path), per_input_ms) for item in payload.inputs)
        spec = Spec(self.name, payload.source, self.limits.ram_mib, str(run.folder), self._plan, steps,
                    float(self.limits.time_limit_s), job.type_code == PYTHON_ML, ctx.config.compile_timeout_s,
                    ctx.config.output_cap_bytes, ctx.config.heartbeat_s)
        with open(run.spec, "xb") as file:
            file.write(spec.encode())

    def _start(self) -> bool:
        """Step 2: the sandbox up, with the job's limits (a Submit's ram_mib is its problem's memory_limit_mib)."""
        payload, run = self._payload, self._run
        if payload is None or run is None:
            raise RuntimeError("the sandbox starts only after the attempt was prepared")
        spec = SandboxSpec(self.name, self.limits, payload.folder, run.out,
                           {"orch.job_id": str(self.job_id), "orch.attempt_id": str(self.attempt_id)})
        failure: Exception | None = None
        with self._phase:
            if self._abandoned:
                return False
            try:
                self._ctx.runner.start(spec)
            except Exception as exc:  # noqa: BLE001 (whatever the runner raises, a hung Docker CLI's timeout too, is a failed start: counted)
                failure = exc
        if failure is not None:
            self._not_run(START_FAILED, failure)
            return False
        self._ctx.breaker.succeeded()
        return True

    def _running(self) -> bool:
        """Step 3: started_at and running commit together; after COMMIT, E4 registers the worker, the deadline starts
        and the worker is launched."""
        try:
            retrying(self._running_once)
        except IllegalTransition:
            # Only E4's reconciliation or X-1's cancel moves an allocated job: the attempt is theirs to end, and the
            # sandbox that started for it is not left behind.
            log.warning("attempt_not_started", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            if self._stop_and_confirm():
                retrying(partial(self._close, "not_started", None))
                self._remove_run()
            return False
        engines().e4.register_worker(self.attempt_id)
        self._registered = True  # from now on E4's sweep can find the worker, and close_worker() decides (D-08)
        self._deadline = self._ctx.clock.monotonic() + self.limits.time_limit_s
        run = self._run
        if run is None:
            raise RuntimeError("the worker starts only after the attempt was prepared")
        with self._phase:
            if self._abandoned:
                return False
            self._worker = self._ctx.launcher.launch(run.spec)
        return True

    def _running_once(self) -> None:
        with tx("E1") as t:
            t.execute("UPDATE attempts SET sandbox_name = %s, started_at = clock_timestamp() WHERE attempt_id = %s",
                      (self.name, self.attempt_id))
            transition(t, self.job_id, "running", "E1", "sandbox started", expected="allocated")

    def _close(self, end_reason: str, verdict: str | None) -> None:
        with tx("E1") as t:
            t.execute(_CLOSE, (end_reason, verdict, None, self.attempt_id))

    # ---- 4: watch ---------------------------------------------------------------------------------------------

    def _watch(self) -> None:
        """Step 4, until the worker ends the attempt (done, oom, error, a line that is no line), the deadline passes,
        E4 declares the worker lost, its output ends, or stop() takes the attempt over. Only the first two end it
        here."""
        worker = self._worker
        if worker is None:
            raise RuntimeError("no worker to watch")
        while True:
            item = self._next(worker)
            if item == "abandoned":
                return
            if item == "deadline":
                self._timed_out = True  # before anything is killed (plan 9.5)
                return
            if isinstance(item, Eof):
                # The worker died (killed, crashed): E4 sees the silence and owns the rest (FR-12, plan 9.5 step 4).
                # Its exit code is read for the log: a child's traceback is in its worker.txt (D-217).
                self._eof = True
                self._end_worker()
                ended = worker.join(WORKER_JOIN_S)
                log.error("worker_died", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                          exit_code=worker.exit_code if ended else None, ended=ended)
                return
            if isinstance(item, Line) and item.t == "beat":
                if not engines().e4.heartbeat(self.attempt_id):
                    log.warning("worker_lost_for_e4", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
                    self._end_worker()
                    return
                continue
            self._absorb(item)
            if self._cause is not None:
                return

    def _next(self, worker: Worker) -> Received | Literal["deadline", "abandoned"]:
        """The next item, the deadline once it has passed with nothing left to read, or abandoned; waits on the
        clock at most WAIT_S at a time."""
        clock, channel = self._ctx.clock, worker.channel
        while True:
            if self._abandoned:
                return "abandoned"
            item = channel.take()
            if item is not None:
                return item
            left = self._deadline - clock.monotonic()
            if left <= 0:
                return "deadline"
            channel.arrived.clear()
            item = channel.take()  # put after the first take, so arrived was set before it was cleared
            if item is not None:
                return item
            if self._abandoned:  # abandon() set arrived before it was cleared (code review of E1-2)
                return "abandoned"
            clock.wait(channel.arrived, min(WAIT_S, left))

    def _absorb(self, item: Received) -> None:
        """Record what the worker printed: a result by its case or input, the compile step, or an ending, which
        counts only while no ending and no timeout flag is set: once the deadline has decided, nothing the worker
        says afterwards (a memory kill as it was killed, a command that failed as its sandbox went) changes how
        the attempt ends."""
        if isinstance(item, Eof):
            self._eof = True
            return
        if isinstance(item, Bad):
            self._ends("error", f"the worker printed something that is no line of the protocol: {item.reason}")
            return
        result = item.result
        if item.t == "compiled":
            self._compiled = item.ok
        elif item.t == "case" and result is not None:
            self._case_results[item.number] = result
        elif item.t == "input" and result is not None:
            self._input_results[item.number] = result
        elif item.t == "ran":
            self._ran = result
        elif item.t in ("done", "oom", "error"):
            self._ends(item.t, item.text)

    def _ends(self, cause: Literal["done", "oom", "error"], detail: str) -> None:
        if self._cause is None and not self._timed_out:
            self._cause, self._detail = cause, detail

    # ---- 5: finish -------------------------------------------------------------------------------------------

    def _end(self) -> None:
        """Step 5 (plan 9.5's table, the cancel row X-1's)."""
        self._closing = True
        if not engines().e4.close_worker(self.attempt_id):
            log.info("attempt_end_owned_by_e4", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            self._end_worker()
            return
        self._claimed = True  # E4's sweep no longer sees the attempt: its end is E1's from here (D-08)
        self._kill_worker()
        if not self._stop_and_confirm():
            return
        self._collect()
        outcome = self._results(self._outcome())
        if not self._finish(outcome):
            return
        log.info("attempt_end", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id, state=outcome.state,
                 end_reason=outcome.end_reason, verdict=outcome.verdict)
        job = self._job
        if job is None:
            raise RuntimeError("an attempt ends only after its job was read")
        self._ctx.faults.ended(job.user_id, by_server=outcome.end_reason == "crash")
        self._release()
        self._ctx.files.drop_ended_job_files(self.job_id, job.type_code, self.file_ref)
        self._keep_result(outcome)
        self._remove_older(job)

    def _kill_worker(self) -> None:
        """Kill the worker, then take what it had printed or printed as it was killed: results are kept, an ending
        counts only without the timeout flag."""
        worker = self._worker
        if worker is None:
            return
        worker.kill()
        while (item := worker.channel.take()) is not None:
            self._absorb(item)

    def _collect(self) -> None:
        """After the confirmed stop: what the worker printed until its output ended (a thread worker ends once its
        command raised for the stopped sandbox), at most WORKER_END_S on the clock."""
        worker = self._worker
        if worker is None:
            return
        clock, channel = self._ctx.clock, worker.channel
        until = clock.monotonic() + WORKER_END_S
        while not self._eof:
            item = channel.take()
            if item is not None:
                self._absorb(item)
                continue
            left = until - clock.monotonic()
            if left <= 0:
                log.warning("worker_not_ended", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
                break
            channel.arrived.clear()
            if (item := channel.take()) is not None:
                self._absorb(item)
                continue
            clock.wait(channel.arrived, min(WAIT_S, left))
        channel.close()
        if not worker.join(WORKER_JOIN_S):
            log.warning("worker_not_joined", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)

    def _end_worker(self) -> None:
        """A quiet end (E4 owns the attempt, the output ended, stop() took it over): the worker is killed and the
        channel closed; nothing is written and nothing released. A thread worker ends once the sandbox is stopped."""
        worker = self._worker
        if worker is not None:
            worker.kill()
            worker.channel.close()

    def _outcome(self) -> _Outcome:
        """Plan 9.5's table: a memory kill, then the sandbox's error, then the deadline, else completed. A one-run
        job whose run timed out ends as the deadline does (D-142)."""
        if self._cause == "oom":
            return _Outcome("failed", "memory limit exceeded", "memory_limit")
        if self._cause == "error":
            log.error("attempt_sandbox_error", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      detail=self._detail)
            return _Outcome("failed", "sandbox error", "crash")
        if self._timed_out or (self._plan == "once" and self._ran is not None and self._ran.timed_out):
            return _Outcome("failed", "time limit exceeded", "timeout")
        return _Outcome("completed", "", "completed")

    def _results(self, outcome: _Outcome) -> _Outcome:
        """After the confirmed stop and before the transition: a Submit's verdicts and cases.json once it has
        completed; result.json of a Run, a python_ml or a benchmark job on every ending (section 7). What cannot be
        judged or written fails the job as the server's error, never as a verdict."""
        run = self._run
        if run is None:
            raise RuntimeError("an attempt ends only after its folder was made")
        try:
            if self._plan == "cases":
                if outcome.state != "completed":
                    return outcome
                if self._compiled is None:
                    raise ValueError("the worker ended without its compile step")
                judged = (judge_cases(run, self._cases, self._case_results) if self._compiled
                          else Judged(COMPILATION_ERROR, ()))
                self._first_failing = write_cases(run, judged, self._case_results)
                return replace(outcome, reason=judged.verdict, verdict=judged.verdict, rows=judged.cases,
                               peak_ram_mib=stored_peak(self._case_results.values(), self.limits.ram_mib))
            shown = self._shown(run)
            write_result(run, self._compiled, shown, self._ctx.config.output_cap_bytes, self.limits.ram_mib)
            if outcome.state != "completed":
                return outcome
            verdict = self._verdict(shown)
            ran = [item.ran for item in shown if item.ran is not None]
            return replace(outcome, reason=verdict, verdict=verdict, peak_ram_mib=stored_peak(ran, self.limits.ram_mib))
        except (OSError, ValueError):
            log.exception("attempt_result_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            return _Outcome("failed", "sandbox error", "crash")

    def _verdict(self, shown: list[Shown]) -> str:
        if self._compiled is None:
            raise ValueError("the worker ended without its compile step")
        if not self._compiled:
            return COMPILATION_ERROR
        if self._plan == "inputs":
            if any(item.ran is None for item in shown):
                raise ValueError("the worker ended without the results of every input")
            return ran_verdict(len(shown))
        if self._ran is None:
            raise ValueError("the worker ended without its run")
        return exited(self._ran)

    def _shown(self, run: RunFolder) -> list[Shown]:
        """runs[] of the result file: every input of a Run in k order, a sample's verdict among them, or the one run
        of a python_ml or benchmark job."""
        payload = self._payload
        if self._plan == "once" or payload is None:
            return [Shown(1, None, self._ran, run.stdout, run.stderr)]
        return [Shown(item.k, item.sample, self._input_results.get(item.k), run.input_stdout(item.k),
                      run.input_stderr(item.k), self._sample_verdict(item, run))
                for item in payload.inputs]

    def _sample_verdict(self, item: InputFile, run: RunFolder) -> SampleVerdict | None:
        """AC or WA only for an input that equals samples/<n>.in byte for byte, compared as a case is (section 7):
        an edited sample is a custom input, and so is a sample the problem does not have."""
        ran = self._input_results.get(item.k)
        job = self._job
        if item.sample is None or ran is None or job is None or job.problem_id is None:
            return None
        sample = self._ctx.files.sample(job.problem_id, item.sample)
        if sample is None or not same_bytes(item.path, sample.input, self._ctx.config.stdin_max_bytes):
            return None
        return sample_verdict(ran, run.input_stdout(item.k), sample.expected)

    def _finish(self, outcome: _Outcome) -> bool:
        """One tx("E1"): a Submit's test_results, the attempt's end and the terminal state commit together. A fault is
        tried again with backoff for up to SAVE_RETRY_S (_saving, each try logged as attempt_end_failed), and an end
        whose COMMIT landed though its answer was lost is found at the next try. True once the end is committed.
        False when another engine moved the job (_refused), or when the end could not be saved: then the job is never
        failed for it (the owner's decision of 2026-12-02, D-222); its claim goes back to E4 (_give_back)."""
        try:
            self._saving(partial(self._finish_once, outcome), "attempt_end_failed")
        except IllegalTransition:
            self._refused(outcome)
            return False
        except Exception:  # noqa: BLE001 (each try was logged by _saving; the job goes back to E4, alerted)
            self._give_back()
            return False
        return True

    def _finish_once(self, outcome: _Outcome) -> None:
        with tx("E1") as t:
            row = t.execute("SELECT j.state::text, a.ended_at IS NOT NULL FROM jobs j JOIN attempts a "
                            "ON a.job_id = j.job_id WHERE a.attempt_id = %s FOR UPDATE OF j",
                            (self.attempt_id,)).fetchone()
            if row is not None and row[1] and row[0] == outcome.state:
                return  # an earlier try committed this very end; only its answer was lost
            if outcome.rows:
                t.execute("INSERT INTO test_results (attempt_id, case_no, verdict, time_ms) "
                          "SELECT %s, c, v, m FROM unnest(%s::integer[], %s::text[], %s::integer[]) AS r(c, v, m)",
                          (self.attempt_id, [row.case_no for row in outcome.rows],
                           [row.verdict for row in outcome.rows], [row.time_ms for row in outcome.rows]))
            t.execute(_CLOSE, (outcome.end_reason, outcome.verdict, outcome.peak_ram_mib, self.attempt_id))
            # The verdict reaches the page in the end event (section 19's allow-list; owner decision h of D-237)
            transition(t, self.job_id, outcome.state, "E1", outcome.reason, {"verdict": outcome.verdict},
                       expected="running")

    def _refused(self, outcome: _Outcome) -> None:
        """The job left running under this supervisor's claim, which only another engine's move can do: staff are
        alerted, the attempt closes as a crash and its folder goes; nothing is released, since whoever moved the job
        owns it (the silent-failure review of E1-2). Never raises."""
        log.error("attempt_end_refused", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                  state=outcome.state)
        self._alert("attempt_end_refused")
        try:
            retrying(partial(self._close, "crash", None))
        except Exception:  # noqa: BLE001 (the attempt stays open, alerted above: the leaks query names it)
            log.exception("attempt_close_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
        self._remove_run()

    def _give_back(self) -> None:
        """The owner's decision of 2026-12-02 (D-222): an end this supervisor holds but cannot save never fails the job.
        Its claim goes back to E4 (reopen_worker(): the worker's row alive again with its last beat), so E4's sweep
        finds the worker lost and recovers it: stop, the attempt closed, release, and a requeue while retries remain
        (FR-14). When E4 cannot take it either (the database stays down), the job waits, running with its allocation,
        for the reconciliation at startup (plan 10.7). Staff are alerted either way. The sandbox was stopped and
        confirmed before; nothing is released here. Never raises."""
        try:
            reopened = engines().e4.reopen_worker(self.attempt_id)
        except Exception:  # noqa: BLE001 (the database is still down: alerted, left to the reconciliation at startup)
            log.exception("attempt_left_for_recovery", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                          claimed=self._claimed)
            self._alert("attempt_left_for_recovery")
            return
        if reopened:
            log.error("attempt_given_back", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      claimed=self._claimed)
            self._alert("attempt_given_back")
        elif self._claimed:  # E4 found no closed row to reopen, though close_worker() closed it
            log.error("attempt_left_for_recovery", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      claimed=True, reopened=False)
            self._alert("attempt_left_for_recovery")
        else:  # close_worker() raised before it closed the row: alive, so E4's sweep finds it as it is (D-220)
            log.warning("attempt_left_to_e4", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)

    def _unsaved(self) -> None:
        """No end E1 may save, after a database error (CLAUDE.md invariant 10, D-223) or once _saving gave up: an
        attempt this supervisor claimed goes back to E4 (_give_back); one E4 never registered, whose sandbox is stopped
        and confirmed, waits with its open attempt and its allocation for the reconciliation at startup (plan 10.7),
        since no liveness row lets E4's sweep find it. Staff are alerted either way. Never raises."""
        if self._claimed:
            self._give_back()
            return
        log.error("attempt_left_for_recovery", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                  claimed=False)
        self._alert("attempt_left_for_recovery")

    # ---- after COMMIT ----------------------------------------------------------------------------------------

    def _release(self) -> None:
        """Message 7, only once the end has committed. RELEASE_TRIES tries; then release_failed and an alert, the
        allocation left to the reconciliation (plan 10.7) and E4-5+6+7's sweep. AlreadyReleased at the first try is
        logged: E1 ends only jobs that held an allocation (D-75 asks such a caller to look). Never raises."""
        for attempt in range(1, RELEASE_TRIES + 1):
            try:
                released = engines().e3.release(self.job_id)
            except (NotFound, IllegalTransition):
                log.exception("release_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                              attempt=attempt)
                break  # a state E1 did not expect: trying again cannot help
            except Exception:  # noqa: BLE001 (a pool timeout, a lost acknowledgement: tried again, then alerted)
                log.exception("release_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                              attempt=attempt)
                if attempt < RELEASE_TRIES:
                    self._ctx.clock.wait(threading.Event(), RELEASE_RETRY_S)
                continue
            if isinstance(released, AlreadyReleased) and attempt == 1:
                log.warning("release_found_nothing", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            return
        self._alert("release_failed")

    def _keep_result(self, outcome: _Outcome) -> None:
        """Once the end has committed, the attempt's folder keeps its result only (the owner's bound): a Submit
        compile.txt, and once judged cases.json and its first failing output cut to OUTPUT_KEPT_BYTES; a Run, a
        python_ml or a benchmark job result.json, python_ml also out/ (its output files, section 3)."""
        run, job = self._run, self._job
        if run is None or job is None:
            return
        keep = {run.result.name}
        if self._plan == "cases":
            keep = {run.compile_log.name}
            if outcome.state == "completed":
                keep.add(run.cases.name)
                if self._first_failing is not None:
                    output = run.case_output(self._first_failing)
                    keep.add(output.name)
                    try:
                        cut_to(output, OUTPUT_KEPT_BYTES)
                    except OSError:
                        log.exception("attempt_cleanup_failed", engine="E1", job_id=self.job_id,
                                      attempt_id=self.attempt_id, path=str(output))
        elif job.type_code == PYTHON_ML:
            keep.add(run.out.name)
        prune(run, keep, job_id=self.job_id, attempt_id=self.attempt_id)

    def _remove_older(self, job: _Job) -> None:
        """After a Run, a python_ml or a benchmark job has ended, so that a user keeps the results of the latest
        RESULTS_KEPT of each type that ran (D-215): the ended attempts of the jobs ranked RESULTS_KEPT + 1 onwards, as
        many jobs as RESULTS_SWEPT plus those of the type running now and those newer than this one that ran (each may
        have pushed a kept result down one rank), and this job's own result when it is itself past the latest
        RESULTS_KEPT (it ended after newer ones ran). Never raises."""
        if self._plan == "cases":
            return
        try:
            older = retrying(partial(_older_results, job.user_id, job.type_code, self.job_id))
        except Exception:  # noqa: BLE001 (the bound is kept by the next ending of the type; this one is logged)
            log.exception("results_cleanup_failed", engine="E1", job_id=self.job_id)
            return
        for job_id, attempt_no, attempt_id in older:
            self._ctx.files.remove_run(job_id, attempt_no, attempt_id)

    # ---- an attempt that never ran ---------------------------------------------------------------------------

    def _not_run(self, reason: str, error: BaseException | None, *, counted: bool = True) -> None:
        """A job that ends before its sandbox ran (D-06, section 22 row 18): whatever started is stopped and
        confirmed gone, the job is cancelled with reason and released, and never requeued; its payload's files and
        its attempt's folder go after that COMMIT. A counted failure (the sandbox, or a disk every job meets) feeds the
        breaker, whose pause and alert leave after that COMMIT, or at once when the stop cannot be confirmed (Docker
        down is when it is needed most). A job's or a problem's own files that are not as they should be are no such
        failure: an ERROR line and an alert for that job, and admission stays open (code review of E1-2)."""
        trip = False
        stack = "" if error is None else "".join(traceback.format_exception(error))
        if counted:
            log.error("sandbox_start_failed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      reason=reason, error=repr(error), traceback=stack)
            breaker = self._ctx.breaker
            trip = breaker.failed(self._admission_paused() if breaker.tripped else None)
        elif error is not None:
            log.error("job_files_refused", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      reason=reason, error=repr(error), traceback=stack)
            self._alert("job_files_refused", error)
        else:
            log.warning("attempt_not_run", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id, reason=reason)
        try:
            if not self._stop_and_confirm():
                return
            job = self._cancel(reason, "not_started" if error is None else "crash")
            if job is None:
                return
            type_code, user_id = job
            if counted:
                self._ctx.faults.ended(user_id, by_server=True)
            self._release()
            self._ctx.files.drop_ended_job_files(self.job_id, type_code, self.file_ref)
            self._remove_run()
        finally:
            if trip:
                self._pause_admission(error)

    def _cancel(self, reason: str, end_reason: str) -> tuple[str, str] | None:
        """The attempt's end and allocated to cancelled, in one tx("E1"); the job's type and user, or None when the job
        was no longer allocated (then it is not E1's to end, and the attempt closes as not_started)."""
        try:
            return retrying(partial(self._cancel_once, reason, end_reason))
        except IllegalTransition:
            log.warning("attempt_not_started", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id)
            retrying(partial(self._close, "not_started", None))
            self._remove_run()
            return None

    def _cancel_once(self, reason: str, end_reason: str) -> tuple[str, str]:
        with tx("E1") as t:
            row = t.execute("SELECT type_code, user_id FROM jobs WHERE job_id = %s", (self.job_id,)).fetchone()
            if row is None:
                raise NotFound(f"job {self.job_id}")
            t.execute(_CLOSE, (end_reason, None, None, self.attempt_id))
            transition(t, self.job_id, "cancelled", "E1", reason, expected="allocated")
            return row[0], row[1]

    def _admission_paused(self) -> bool | None:
        """E2's admission state, for a tripped breaker, read outside every lock; None when E2 cannot say, which keeps
        the breaker tripped."""
        try:
            return engines().e2.admission_state().paused
        except Exception:  # noqa: BLE001 (logged; the breaker stays tripped, the safe side)
            log.exception("admission_state_failed", engine="E1", job_id=self.job_id)
            return None

    def _pause_admission(self, error: BaseException | None) -> None:
        """The breaker tripped (section 20): admission is paused, unless it is paused already, and staff alerted, with the
        last failure's words: Docker and a full disk both pause as SANDBOX_FAILING (C-1c's code review); then the breaker
        reads admission's state at each failure. A pause that cannot be made is alerted as such (admission_pause_failed, not
        sandbox_failing) with its own failure too, and the next failure tries it again (the silent-failure review of
        E1-2)."""
        log.error("sandbox_failing", engine="E1", job_id=self.job_id, failures=BREAKER_FAILURES,
                  window_s=BREAKER_WINDOW_S)
        paused, refused = False, None
        try:
            e2 = engines().e2
            if not e2.admission_state().paused:
                e2.pause_admission(SANDBOX_FAILING)
            paused = True
        except Exception as exc:  # noqa: BLE001 (logged and alerted below; the next failure tries again)
            refused = exc
            log.exception("admission_pause_failed", engine="E1", job_id=self.job_id)
        finally:
            if paused:
                self._ctx.breaker.paused()
            else:
                self._ctx.breaker.pause_failed()
        self._alert("sandbox_failing" if paused else "admission_pause_failed", error, refused)

    # ---- shared ----------------------------------------------------------------------------------------------

    def _stop_and_confirm(self) -> bool:
        config = self._ctx.config
        try:
            stop_and_confirm(self._ctx.runner, self._ctx.clock, self.job_id, config.stop_grace_s,
                             config.stop_confirm_timeout_s)
        except StopNotConfirmed as exc:
            log.error("stop_not_confirmed", engine="E1", job_id=self.job_id, attempt_id=self.attempt_id,
                      error=str(exc))
            self._alert("stop_not_confirmed", exc)
            return False
        return True

    def _alert(self, kind: str, *errors: BaseException | None) -> None:
        """An alert event for staff (section 20), shaped as plan 10.6's, with the first line of each error as its detail;
        outside every transaction. Never raises."""
        event: dict[str, object] = {"type": "alert", "kind": kind, "job_id": self.job_id}
        why = [f"{type(error).__name__}: {(str(error).strip().splitlines() or [''])[0]}" for error in errors
               if error is not None]
        if why:
            event["detail"] = "; ".join(why)
        try:
            engines().e4.publish(event)
        except Exception:  # noqa: BLE001 (a hub that is down must not stop the attempt's end)
            log.exception("alert_failed", engine="E1", job_id=self.job_id, kind=kind)

    def _remove_run(self) -> None:
        """The attempt's folder, whether or not new_run() finished making it (remove_run() takes what is there)."""
        self._ctx.files.remove_run(self.job_id, self.attempt_no, self.attempt_id)


def _older_results(user_id: str, type_code: str, job_id: int) -> list[tuple[int, int, int]]:
    """(job_id, attempt_no, attempt_id) of each ended attempt whose result goes, in one read-only tx("E1")."""
    with tx("E1") as t:
        running_row = t.execute(RUNNING_OF_TYPE, (user_id, type_code)).fetchone()
        running: int = 0 if running_row is None else running_row[0]
        newer_row = t.execute(NEWER_THAT_RAN, (user_id, type_code, job_id)).fetchone()
        newer: int = 0 if newer_row is None else newer_row[0]
        rows = t.execute(OLDER_RESULTS, (user_id, type_code, RESULTS_KEPT, RESULTS_SWEPT + running + newer)).fetchall()
        if newer >= RESULTS_KEPT:  # it ended after RESULTS_KEPT newer ones ran: its own result goes too
            rows += t.execute(_ENDED_ATTEMPTS, (job_id,)).fetchall()
    return sorted({(older, attempt_no, attempt_id) for older, attempt_no, attempt_id in rows})
