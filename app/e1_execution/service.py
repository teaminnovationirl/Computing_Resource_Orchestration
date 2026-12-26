"""E1's port (plan 9.7): dispatch, stop and cancel. One E1Service per process, which main.py builds with its runner
and launcher and installs (C-1): FakeRunner with the ThreadLauncher, or E1-3's DockerRunner with the
SubprocessLauncher.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from functools import partial
from typing import Final

from app.common.clock import Clock, RealClock
from app.common.db import assert_outside_tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.ports import engines
from app.common.types import Limits
from app.config import Config
from app.e1_execution.files import Files
from app.e1_execution.launcher import Launcher
from app.e1_execution.problems import publish_problems
from app.e1_execution.sandbox import SandboxError, SandboxRunner
from app.e1_execution.supervisor import (WORKER_JOIN_S, Context, ServerFaults, StartBreaker, Supervisor,
                                         stop_and_confirm)

SUPERVISOR_JOIN_S: Final = 5.0  # real seconds: an abandoned supervisor's thread ends at its next look
_SANDBOX_NAME: Final = re.compile(r"job-([0-9]{1,18})-a[0-9]{1,3}")  # Supervisor.name: the job's id, then the attempt
_REAL: Final = RealClock()  # shutdown()'s wait bounds threads and processes, in real time whatever the clock


class E1Service:
    """E1 for one process: the E1Port (app/common/ports.py)."""

    def __init__(self, config: Config, runner: SandboxRunner, launcher: Launcher, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else RealClock()
        self._lock = threading.Lock()  # guards the registry and _closed only; nothing else is done while it is held
        self._supervisors: dict[int, Supervisor] = {}
        self._closed = False
        self._dispatched = False  # this server has started an attempt of its own (stop() reads it)
        files = Files(config.data_dir, max_inputs=config.run_max_inputs, max_input_bytes=config.stdin_max_bytes)
        self._ctx = Context(config, runner, launcher, self._clock, files, StartBreaker(self._clock),
                            ServerFaults(), self._forget)

    def dispatch(self, job_id: int, allocation_id: int, limits: Limits, file_ref: str) -> int:
        """Message 5 (plan 9.7): the job's next attempt, numbered 1 to 3, is inserted and handed to a supervisor
        thread, and dispatch() returns its attempt_id at once: it runs on E2's admission thread, right after
        allocate()'s COMMIT (D-72). RuntimeError inside a transaction, and after shutdown(): with nothing written when
        shutdown() came first, with the attempt inserted, open and not started when it came during the insert. Either
        way the job stays allocated for the next start's reconciliation, which closes the attempt. A shutdown() after
        the registry's insert abandons the supervisor before its thread starts, and the thread then ends at once. A
        database error (a fourth attempt, a second open one) raises with nothing started. Whatever happens to the
        attempt later, the supervisor ends it."""
        assert_outside_tx("e1.dispatch")
        with self._lock:
            if self._closed:
                raise RuntimeError(f"job {job_id}: E1 is shut down")
        attempt_id, attempt_no = retrying(partial(_insert_attempt, job_id))
        supervisor = Supervisor(self._ctx, job_id, attempt_id, attempt_no, limits, file_ref)
        with self._lock:
            if self._closed:  # shutdown() came while the attempt was inserted: it starts no supervisor
                raise RuntimeError(f"job {job_id}: E1 is shut down")
            self._supervisors[job_id] = supervisor
            self._dispatched = True
        try:
            supervisor.start()
        except Exception:  # noqa: BLE001 (no thread to run it: the attempt ends here, logged and alerted)
            log.exception("dispatch_failed", engine="E1", job_id=job_id, attempt_id=attempt_id)
            self._forget(supervisor)
            supervisor.end_unstarted()
            return attempt_id
        log.info("dispatch", engine="E1", job_id=job_id, allocation_id=allocation_id, attempt_id=attempt_id,
                 attempt_no=attempt_no)
        return attempt_id

    def stop(self, job_id: int) -> None:
        """Message 9 (plan 9.7): stop and confirm, for E4, which then fails the job, releases it and requeues it
        (plan 10.6). The job's supervisor, if one runs, is abandoned and its worker killed; every sandbox of the job
        is stopped and removed, and StopNotConfirmed is raised, with nothing written, unless none is left. Then the
        open attempt closes as worker_lost (not_started when it never started), and its folder goes after that
        COMMIT: a lost attempt has no result. The payload stays: the job may be requeued (D-199). Since no result is
        kept, the sandboxes are killed at once, with no grace (E1-3's design 6, D-251 item 5, D-252 c); a supervisor's
        own stop at a deadline keeps STOP_GRACE_S. Each attempt closed counts as the server's fault (faults()), but not
        before this server has dispatched one: the reconciliation at its start stops what the last server left open."""
        assert_outside_tx("e1.stop")
        with self._lock:
            supervisor = self._supervisors.pop(job_id, None)
        if supervisor is not None:
            supervisor.abandon()
            if not supervisor.join(SUPERVISOR_JOIN_S):
                log.warning("supervisor_not_ended", engine="E1", job_id=job_id)
        stop_and_confirm(self._ctx.runner, self._clock, job_id, 0.0, self._ctx.config.stop_confirm_timeout_s)
        if supervisor is not None and not supervisor.join_worker(WORKER_JOIN_S):
            log.warning("worker_not_joined", engine="E1", job_id=job_id)
        closed = retrying(partial(_close_open_attempts, job_id))
        for attempt_no, attempt_id, user_id in closed:
            if self._dispatched:
                self._ctx.faults.ended(user_id, by_server=True)
            self._ctx.files.remove_run(job_id, attempt_no, attempt_id)
        log.info("stop", engine="E1", job_id=job_id, closed=[attempt_no for attempt_no, _, _ in closed])

    def faults(self) -> tuple[int, int]:
        """How many attempts in a row have ended by the server's fault, and of how many users (C-1c)."""
        return self._ctx.faults.in_a_row()

    def remove_leftovers(self) -> list[str]:
        """Plan 10.7's container row (D-244), E1-3's design 7: at startup, after the reconciliation and before E2's
        rebuild, every sandbox of this server whose job is not allocated or running is stopped at once and removed,
        and sandboxes_removed names them; returns them. The reconciliation's recover() has already stopped the
        sandboxes of the jobs it recovered, and those it could not finish stay allocated or running: theirs to stop.
        A name that is not job-<job_id>-a<attempt_no> was not made here: it is left, and sandbox_unknown names it.
        A sandbox the runner cannot stop or remove is left too: one ERROR line sandbox_not_removed names each with its
        error, staff get one alert a job, and the start goes on; the next start tries it again (E13-CR-4a, revising
        ruling 19). SandboxError only when the runner cannot list them: main refuses the start."""
        assert_outside_tx("e1.remove_leftovers")
        runner = self._ctx.runner
        names = runner.list_sandboxes()
        owners = {name: int(found[1]) for name in names if (found := _SANDBOX_NAME.fullmatch(name))}
        unknown = [name for name in names if name not in owners]
        if unknown:
            log.warning("sandbox_unknown", engine="E1", names=unknown)
        if not owners:
            return []
        live = set(retrying(partial(_live_jobs, sorted(set(owners.values())))))
        removed: list[str] = []
        failed: dict[str, str] = {}  # name: the runner's error
        for name in (name for name, job_id in owners.items() if job_id not in live):
            try:
                runner.stop(name, 0.0)
                runner.remove(name)
            except SandboxError as exc:
                failed[name] = str(exc)
            else:
                removed.append(name)
        if removed:
            log.info("sandboxes_removed", engine="E1", names=removed)
        if failed:
            log.error("sandbox_not_removed", engine="E1", names=list(failed), errors=list(failed.values()))
            for job_id in sorted({owners[name] for name in failed}):
                _alert("sandbox_not_removed", job_id,
                       "; ".join(error for name, error in failed.items() if owners[name] == job_id))
        return removed

    def check_sandboxes(self) -> None:
        """For the administrator who resumes admission (D-360): asks the runner what the server's start asks. ApiError 409
        in the runner's words, which name the fix, while no program can start: each start that fails costs a student's
        job (D-06). Up to 20 s when Docker hangs, so never under a lock."""
        assert_outside_tx("e1.check_sandboxes")
        try:
            self._ctx.runner.check()
        except SandboxError as exc:
            raise ApiError(409, str(exc)) from exc

    def cancel(self, job_id: int, by: str) -> None:
        """FR-10, built by X-1 (PRODUCT_SPEC section 9 row 15). Until then a job that has left the queue cannot be
        cancelled: ApiError 409 {error, job_id}, which E4-2+3 maps as it maps E2's 409; E2's cancel_queued()
        cancels a queued job."""
        raise ApiError(409, "a job that has left the queue cannot be cancelled yet", job_id=job_id)

    def publish_problems(self, problem_ids: Sequence[int], by: str) -> None:
        publish_problems(problem_ids, by)

    def supervised(self) -> list[int]:
        """The jobs whose supervisor still runs: each attempt's entry goes when its supervisor ends (D-157)."""
        with self._lock:
            return sorted(self._supervisors)

    def shutdown(self, timeout_s: float) -> bool:
        """Plan 12.1, at the server's stop, once admission and recovery have stopped: dispatch() refuses from now on,
        and every supervisor is abandoned as stop() abandons one (no sandbox started and no worker launched after
        this, its worker killed, nothing written); then the supervisors' threads are waited for, every sandbox of this
        server is killed at once and removed, and the workers are waited for, timeout_s real seconds in all. The kill
        is E13-CR-6, the owner's answer of 2026-12-08, which replaces plan 12.1's "containers keep running" (a spinning
        Run kept its CPU until the next start). Nothing is written and no attempt closed: each job stays as it is for
        the next start's reconciliation (plan 10.7), which then finds no sandbox to stop. A child process ends at its
        kill; a thread worker beside FakeRunner ends once its sandbox stops. The registry is empty afterwards (D-157).
        The bound covers the abandons too: one waits for a sandbox start in progress only within it
        (Supervisor.abandon()); and the kill runs on a thread of its own (_Kill), so a runner call that hangs cannot
        hold the stop past it. True when every thread and worker ended in time and every sandbox went. Otherwise
        WARNING lines say what is left: sandboxes_left names the sandboxes not removed (null when the runner did not
        list them) with the runner's errors; e1_shutdown_timeout names the jobs still starting when the bound passed,
        threads not ended and workers not ended."""
        deadline = _REAL.monotonic() + timeout_s
        with self._lock:
            self._closed = True
            supervisors = list(self._supervisors.values())
            self._supervisors.clear()
        starting = [s.job_id for s in supervisors if not s.abandon(max(0.0, deadline - _REAL.monotonic()))]
        threads = [s.job_id for s in supervisors if not s.join(max(0.0, deadline - _REAL.monotonic()))]
        removed, left, errors = _Kill(self._ctx.runner).run(max(0.0, deadline - _REAL.monotonic()))
        workers = [s.job_id for s in supervisors if not s.join_worker(max(0.0, deadline - _REAL.monotonic()))]
        if left != []:
            log.warning("sandboxes_left", engine="E1", names=left, errors=errors)
        if starting or threads or workers:
            log.warning("e1_shutdown_timeout", engine="E1", timeout_s=timeout_s, starting=starting, supervisors=threads,
                        workers=workers, removed=removed)
            return False
        log.info("e1_shutdown", engine="E1", abandoned=[s.job_id for s in supervisors], removed=removed)
        return left == []

    def _forget(self, supervisor: Supervisor) -> None:
        with self._lock:
            if self._supervisors.get(supervisor.job_id) is supervisor:
                del self._supervisors[supervisor.job_id]


class _Kill:
    """The shutdown's kill (E13-CR-6): every sandbox of this server is stopped at once and removed on a daemon thread,
    so that a runner call that hangs (a docker CLI waits until DOCKER_CALL_S) cannot hold the shutdown past its bound.
    Past it the thread runs on, writing nothing, until the process ends; what it has not removed is the next start's.
    A name that is not job-<job_id>-a<attempt_no> was not made here and is left, as remove_leftovers() leaves it."""

    def __init__(self, runner: SandboxRunner) -> None:
        self._runner = runner
        self._lock = threading.Lock()  # guards the three below: the thread writes them, run() reads them
        self._listed: list[str] | None = None  # None until the runner has listed them
        self._removed: list[str] = []
        self._errors: list[str] = []

    def run(self, timeout_s: float) -> tuple[list[str], list[str] | None, list[str]]:
        """(removed, left, errors) once the thread has ended or timeout_s real seconds have passed: left is every name
        listed and not removed, None when the runner has not listed them."""
        thread = threading.Thread(target=self._main, daemon=True, name="e1-shutdown-kill")
        thread.start()
        thread.join(timeout_s)
        with self._lock:
            left = None if self._listed is None else [name for name in self._listed if name not in self._removed]
            return list(self._removed), left, list(self._errors)

    def _main(self) -> None:
        try:
            names = [name for name in self._runner.list_sandboxes() if _SANDBOX_NAME.fullmatch(name)]
        except Exception as exc:  # noqa: BLE001 (whatever the runner raises is named by the shutdown, never lost)
            with self._lock:
                self._errors.append(str(exc))
            return
        with self._lock:
            self._listed = names
        for name in names:
            try:
                self._runner.stop(name, 0.0)
                self._runner.remove(name)
            except Exception as exc:  # noqa: BLE001 (named by the shutdown; the next sandbox is still tried)
                with self._lock:
                    self._errors.append(str(exc))
            else:
                with self._lock:
                    self._removed.append(name)


def _alert(kind: str, job_id: int, detail: str) -> None:
    """An alert event for staff (section 20), shaped as plan 10.6's; outside every transaction. Never raises."""
    try:
        engines().e4.publish({"type": "alert", "kind": kind, "job_id": job_id, "detail": detail})
    except Exception:  # noqa: BLE001 (a hub that is down must not refuse the start)
        log.exception("alert_failed", engine="E1", job_id=job_id, kind=kind)


def _insert_attempt(job_id: int) -> tuple[int, int]:
    with tx("E1") as t:
        row = t.execute("SELECT count(*) FROM attempts WHERE job_id = %s", (job_id,)).fetchone()
        attempt_no: int = (0 if row is None else row[0]) + 1  # 1 to 3 (the CHECK)
        inserted = t.execute("INSERT INTO attempts (job_id, attempt_no) VALUES (%s, %s) RETURNING attempt_id",
                             (job_id, attempt_no)).fetchone()
        if inserted is None:
            raise RuntimeError(f"job {job_id}: the attempt was not inserted")
        attempt_id: int = inserted[0]
    return attempt_id, attempt_no


def _live_jobs(job_ids: list[int]) -> list[int]:
    """The jobs among job_ids that are allocated or running."""
    with tx("E1") as t:
        rows = t.execute("SELECT job_id FROM jobs WHERE job_id = ANY(%s) AND state IN ('allocated', 'running')",
                         (job_ids,)).fetchall()
    return [job_id for (job_id,) in rows]


def _close_open_attempts(job_id: int) -> list[tuple[int, int, str]]:
    """(attempt_no, attempt_id, the job's user_id) of each attempt it closes."""
    with tx("E1") as t:
        rows = t.execute("UPDATE attempts SET ended_at = clock_timestamp(), "
                         "end_reason = CASE WHEN started_at IS NULL THEN 'not_started' ELSE 'worker_lost' END "
                         "WHERE job_id = %s AND ended_at IS NULL RETURNING attempt_no, attempt_id, "
                         "(SELECT j.user_id FROM jobs j WHERE j.job_id = attempts.job_id)", (job_id,)).fetchall()
    return [(attempt_no, attempt_id, user_id) for attempt_no, attempt_id, user_id in rows]
