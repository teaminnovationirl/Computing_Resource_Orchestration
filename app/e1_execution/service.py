"""E1's port (plan 9.7): dispatch, stop and cancel. One E1Service per process, which main.py builds with its runner
and launcher and installs (C-1): FakeRunner with the ThreadLauncher, or E1-3's DockerRunner with the
SubprocessLauncher.
"""
from __future__ import annotations

import threading
from functools import partial
from typing import Final

from app.common.clock import Clock, RealClock
from app.common.db import assert_outside_tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.types import Limits
from app.config import Config
from app.e1_execution.files import Files
from app.e1_execution.launcher import Launcher
from app.e1_execution.sandbox import SandboxRunner
from app.e1_execution.supervisor import WORKER_JOIN_S, Context, StartBreaker, Supervisor, stop_and_confirm

SUPERVISOR_JOIN_S: Final = 5.0  # real seconds: an abandoned supervisor's thread ends at its next look


class E1Service:
    """E1 for one process: the E1Port (app/common/ports.py)."""

    def __init__(self, config: Config, runner: SandboxRunner, launcher: Launcher, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else RealClock()
        self._lock = threading.Lock()  # guards the registry only; nothing else is done while it is held
        self._supervisors: dict[int, Supervisor] = {}
        files = Files(config.data_dir, max_inputs=config.run_max_inputs, max_input_bytes=config.stdin_max_bytes)
        self._ctx = Context(config, runner, launcher, self._clock, files, StartBreaker(self._clock), self._forget)

    def dispatch(self, job_id: int, allocation_id: int, limits: Limits, file_ref: str) -> int:
        """Message 5 (plan 9.7): the job's next attempt, numbered 1 to 3, is inserted and handed to a supervisor
        thread, and dispatch() returns its attempt_id at once: it runs on E2's admission thread, right after
        allocate()'s COMMIT (D-72). RuntimeError inside a transaction; a database error (a fourth attempt, a second
        open one) raises with nothing started. Whatever happens to the attempt later, the supervisor ends it."""
        assert_outside_tx("e1.dispatch")
        attempt_id, attempt_no = retrying(partial(_insert_attempt, job_id))
        supervisor = Supervisor(self._ctx, job_id, attempt_id, attempt_no, limits, file_ref)
        with self._lock:
            self._supervisors[job_id] = supervisor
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
        COMMIT: a lost attempt has no result. The payload stays: the job may be requeued (D-199)."""
        assert_outside_tx("e1.stop")
        with self._lock:
            supervisor = self._supervisors.pop(job_id, None)
        if supervisor is not None:
            supervisor.abandon()
            if not supervisor.join(SUPERVISOR_JOIN_S):
                log.warning("supervisor_not_ended", engine="E1", job_id=job_id)
        config = self._ctx.config
        stop_and_confirm(self._ctx.runner, self._clock, job_id, config.stop_grace_s, config.stop_confirm_timeout_s)
        if supervisor is not None and not supervisor.join_worker(WORKER_JOIN_S):
            log.warning("worker_not_joined", engine="E1", job_id=job_id)
        closed = retrying(partial(_close_open_attempts, job_id))
        for attempt_no, attempt_id in closed:
            self._ctx.files.remove_run(job_id, attempt_no, attempt_id)
        log.info("stop", engine="E1", job_id=job_id, closed=[attempt_no for attempt_no, _ in closed])

    def cancel(self, job_id: int, by: str) -> None:
        """FR-10, built by X-1 (PRODUCT_SPEC section 9 row 15). Until then a job that has left the queue cannot be
        cancelled: ApiError 409 {error, job_id}, which E4-2+3 maps as it maps E2's 409; E2's cancel_queued()
        cancels a queued job."""
        raise ApiError(409, "a job that has left the queue cannot be cancelled yet", job_id=job_id)

    def supervised(self) -> list[int]:
        """The jobs whose supervisor still runs: each attempt's entry goes when its supervisor ends (D-157)."""
        with self._lock:
            return sorted(self._supervisors)

    def _forget(self, supervisor: Supervisor) -> None:
        with self._lock:
            if self._supervisors.get(supervisor.job_id) is supervisor:
                del self._supervisors[supervisor.job_id]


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


def _close_open_attempts(job_id: int) -> list[tuple[int, int]]:
    """(attempt_no, attempt_id) of each attempt it closes."""
    with tx("E1") as t:
        rows = t.execute("UPDATE attempts SET ended_at = clock_timestamp(), "
                         "end_reason = CASE WHEN started_at IS NULL THEN 'not_started' ELSE 'worker_lost' END "
                         "WHERE job_id = %s AND ended_at IS NULL RETURNING attempt_no, attempt_id", (job_id,)).fetchall()
    return [(attempt_no, attempt_id) for attempt_no, attempt_id in rows]
