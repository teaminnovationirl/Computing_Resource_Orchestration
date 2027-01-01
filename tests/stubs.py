"""Stub engines, so each engine can be built and tested alone (plan 5.6; replaced in the order of
plan 12.2). Every stub records its calls and, like the real engines, refuses to run inside a
transaction (invariant 3). Import this module as tests.stubs only.
"""
from __future__ import annotations

import itertools
import threading
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from app.common.db import assert_outside_tx
from app.common.events import Hub
from app.common.ports import Engines, install
from app.common.types import (AdmissionState, AlreadyReleased, Committed, Extended, Limits, QueueEntry, Refused, Released,
                              Sitting, Snapshot, SubmitRequest, SubmitResult, User, Vector)

def s0_free() -> Snapshot:
    """The free capacity of the S0 seed, a fresh copy each time (its gpu_free dict is mutable)."""
    return Snapshot(cpu_free=28800, ram_free=117964, gpu_free={0: 14745, 1: 14745})


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._lock = threading.Lock()

    def _record(self, name: str, *args: object) -> None:
        assert_outside_tx(f"{type(self).__name__}.{name}")
        with self._lock:
            self.calls.append((name, args))


class StubE1(_Recorder):
    """Records dispatch, stop and cancel; dispatch returns attempt ids 1, 2, ...; set stop_error
    (for example StopNotConfirmed()) to make stop() fail, and cancel_error (for example E1's ApiError 409 until
    X-1, D-212) to make cancel() fail, and sandbox_error (E1's ApiError 409) for sandboxes that cannot start."""

    def __init__(self) -> None:
        super().__init__()
        self._attempt_ids = itertools.count(1)
        self.stop_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.sandbox_error: Exception | None = None

    def dispatch(self, job_id: int, allocation_id: int, limits: Limits, file_ref: str) -> int:
        self._record("dispatch", job_id, allocation_id, limits, file_ref)
        with self._lock:
            return next(self._attempt_ids)

    def stop(self, job_id: int) -> None:
        self._record("stop", job_id)
        if self.stop_error is not None:
            raise self.stop_error

    def cancel(self, job_id: int, by: str) -> None:
        self._record("cancel", job_id, by)
        if self.cancel_error is not None:
            raise self.cancel_error

    def check_sandboxes(self) -> None:
        self._record("check_sandboxes")
        if self.sandbox_error is not None:
            raise self.sandbox_error

    def publish_problems(self, problem_ids: Sequence[int], by: str) -> None:
        self._record("publish_problems", problem_ids, by)


class StubE2(_Recorder):
    """Records every call; submit returns the scripted submit_results in order and raises an item that is an
    exception; cancel_queued returns cancel_result, or raises it when it is an exception. join, start and end_sitting
    return sitting, or raise it when it is an exception; bind and record_flags return bound and flagged. The teacher's
    controls return given, sitting, ended, problems or rejudged, or raise control_error while one is set."""

    def __init__(self) -> None:
        super().__init__()
        self.submit_results: list[SubmitResult | Exception] = []
        self.requeue_result = True
        self.cancel_result: bool | Exception = True
        self.queue: list[QueueEntry] = []
        self.admission = AdmissionState(False, None, "fcfs", None, None, None)
        self.active: int | None = None  # what active_job() answers
        now = datetime(2027, 1, 15, 10, tzinfo=UTC)
        self.sitting: Sitting | Exception = Sitting(1, 7, "exam", now + timedelta(hours=1), None, now)
        self.bound = self.flagged = True
        self.given = Extended(now + timedelta(hours=1), 1, 0, 0)
        self.ended = 1
        self.problems = [12]
        self.rejudged = [1042]
        self.control_error: Exception | None = None

    def submit(self, user: User, req: SubmitRequest, source: Path) -> SubmitResult:
        self._record("submit", user, req, source)
        with self._lock:
            if not self.submit_results:
                raise AssertionError("StubE2.submit: no result scripted")
            result = self.submit_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def capacity_changed(self) -> None:
        self._record("capacity_changed")

    def requeue(self, job_id: int) -> bool:
        self._record("requeue", job_id)
        return self.requeue_result

    def cancel_queued(self, job_id: int, by: str) -> bool:
        self._record("cancel_queued", job_id, by)
        if isinstance(self.cancel_result, Exception):
            raise self.cancel_result
        return self.cancel_result

    def pause_admission(self, reason: str) -> None:
        self._record("pause_admission", reason)

    def resume_admission(self) -> None:
        self._record("resume_admission")

    def set_policy(self, policy: Literal["fcfs", "need"]) -> None:
        self._record("set_policy", policy)

    def queue_view(self) -> list[QueueEntry]:
        self._record("queue_view")
        with self._lock:
            return list(self.queue)

    def admission_state(self) -> AdmissionState:
        self._record("admission_state")
        return self.admission

    def active_job(self, user: User, workload_type: str) -> int | None:
        self._record("active_job", user, workload_type)
        return self.active

    def _sitting(self) -> Sitting:
        if isinstance(self.sitting, Exception):
            raise self.sitting
        return self.sitting

    def join(self, user: User, lab_session_id: int, token_hash: str, client_ip: str) -> Sitting:
        self._record("join", user, lab_session_id, token_hash, client_ip)
        return self._sitting()

    def start(self, user: User, lab_session_id: int) -> Sitting:
        self._record("start", user, lab_session_id)
        return self._sitting()

    def end_sitting(self, sitting_id: int, by: str) -> Sitting:
        self._record("end_sitting", sitting_id, by)
        return self._sitting()

    def bind(self, sitting_id: int, token_hash: str) -> bool:
        self._record("bind", sitting_id, token_hash)
        return self.bound

    def record_flags(self, sitting_id: int, counts: Mapping[str, int]) -> bool:
        self._record("record_flags", sitting_id, counts)
        return self.flagged

    def _control(self, name: str, *args: object) -> None:
        self._record(name, *args)
        if self.control_error is not None:
            raise self.control_error

    def extend(self, lab_session_id: int, seconds: int, by: str, request_id: UUID, user_id: str | None = None) -> Extended:
        self._control("extend", lab_session_id, seconds, by, request_id, user_id)
        return self.given

    def give_time_back(self, lab_session_id: int, by: str, request_id: UUID) -> Extended:
        self._control("give_time_back", lab_session_id, by, request_id)
        return self.given

    def end_now(self, lab_session_id: int, by: str, request_id: UUID) -> int:
        self._control("end_now", lab_session_id, by, request_id)
        return self.ended

    def undo_end_now(self, lab_session_id: int, by: str, request_id: UUID) -> Extended:
        self._control("undo_end_now", lab_session_id, by, request_id)
        return self.given

    def reschedule(self, lab_session_id: int, opens_at: datetime, closes_at: datetime, by: str, request_id: UUID) -> None:
        self._control("reschedule", lab_session_id, opens_at, closes_at, by, request_id)

    def cancel_evaluation(self, lab_session_id: int, by: str, request_id: UUID) -> None:
        self._control("cancel_evaluation", lab_session_id, by, request_id)

    def lock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None:
        self._control("lock_sitting", sitting_id, by, request_id)

    def unlock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None:
        self._control("unlock_sitting", sitting_id, by, request_id)

    def move(self, sitting_id: int, by: str, request_id: UUID) -> None:
        self._control("move", sitting_id, by, request_id)

    def reopen(self, sitting_id: int, by: str, request_id: UUID, seconds: int = 0) -> Sitting:
        self._control("reopen", sitting_id, by, request_id, seconds)
        return self._sitting()

    def announce(self, lab_session_id: int, text: str, by: str, request_id: UUID) -> None:
        self._control("announce", lab_session_id, text, by, request_id)

    def release_evaluation(self, lab_session_id: int, results: bool | None, cases: bool, by: str, request_id: UUID) -> None:
        self._control("release_evaluation", lab_session_id, results, cases, by, request_id)

    def rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> list[int]:
        self._control("rejudge", lab_session_id, problem_id, by, request_id)
        return self.rejudged

    def cancel_rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> int:
        self._control("cancel_rejudge", lab_session_id, problem_id, by, request_id)
        return len(self.rejudged)

    def record_publication(self, lab_session_id: int, by: str) -> list[int]:
        self._control("record_publication", lab_session_id, by)
        return self.problems


class StubE3(_Recorder):
    """snapshot gives snapshot_value (the S0 seed), or raises snapshot_error while one is set; allocate
    gives the scripted allocate_results in order and raises an item that is an exception; release gives
    Released once per committed job, then AlreadyReleased (invariant 4)."""

    def __init__(self) -> None:
        super().__init__()
        self.snapshot_value = s0_free()
        self.snapshot_error: Exception | None = None
        self.allocate_results: list[Committed | Refused | Exception] = []
        self._open: dict[int, int] = {}  # job_id -> allocation_id

    def snapshot(self) -> Snapshot:
        self._record("snapshot")
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.snapshot_value

    def allocate(self, job_id: int, vector: Vector) -> Committed | Refused:
        self._record("allocate", job_id, vector)
        with self._lock:
            if not self.allocate_results:
                raise AssertionError("StubE3.allocate: no result scripted")
            result = self.allocate_results.pop(0)
            if isinstance(result, Exception):
                raise result
            if isinstance(result, Committed):
                self._open[job_id] = result.allocation_id
            return result

    def release(self, job_id: int) -> Released | AlreadyReleased:
        self._record("release", job_id)
        with self._lock:
            allocation_id = self._open.pop(job_id, None)
        return AlreadyReleased() if allocation_id is None else Released(allocation_id)


class RecordingHub:
    """Keeps every published event (message 12), and whose sockets were asked to close, one entry a call."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.closed: list[list[str]] = []
        self._lock = threading.Lock()

    def publish(self, event: dict[str, Any]) -> None:
        assert_outside_tx("RecordingHub.publish")
        with self._lock:
            self.events.append(event)

    def close_users(self, user_ids: Collection[str]) -> None:
        with self._lock:
            self.closed.append(list(user_ids))


class StubE4(_Recorder):
    """Records heartbeats and worker calls; heartbeat gives alive; close_worker is True once per
    attempt until reopen_worker gives it back; publish goes to the hub (a test may put E4-4's real hub there)."""

    def __init__(self, hub: RecordingHub) -> None:
        super().__init__()
        self.hub: Hub = hub
        self.alive = True
        self._closed: set[int] = set()

    def heartbeat(self, attempt_id: int) -> bool:
        self._record("heartbeat", attempt_id)
        return self.alive

    def register_worker(self, attempt_id: int) -> None:
        self._record("register_worker", attempt_id)

    def close_worker(self, attempt_id: int) -> bool:
        self._record("close_worker", attempt_id)
        with self._lock:
            first = attempt_id not in self._closed
            self._closed.add(attempt_id)
        return first

    def reopen_worker(self, attempt_id: int) -> bool:
        self._record("reopen_worker", attempt_id)
        with self._lock:
            closed = attempt_id in self._closed
            self._closed.discard(attempt_id)
        return closed

    def publish(self, event: dict[str, Any]) -> None:
        self._record("publish", event)
        self.hub.publish(event)

    def sittings_ended(self, user_ids: Collection[str]) -> None:
        self._record("sittings_ended", user_ids)


@dataclass(frozen=True)
class Stubs:
    e1: StubE1
    e2: StubE2
    e3: StubE3
    e4: StubE4
    hub: RecordingHub


def install_stubs() -> Stubs:
    """Fresh stubs for every engine, installed as app.common.ports.engines()."""
    hub = RecordingHub()
    stubs = Stubs(e1=StubE1(), e2=StubE2(), e3=StubE3(), e4=StubE4(hub), hub=hub)
    install(Engines(e1=stubs.e1, e2=stubs.e2, e3=stubs.e3, e4=stubs.e4))
    return stubs
