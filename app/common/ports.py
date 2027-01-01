"""The only way one engine reaches another (plan 5.4; message numbers from context §8).

Every call through a port happens outside a transaction: an engine registers it with
cur.after_commit() (invariant 3). transition() is not a port: it runs inside the caller's
transaction, so engines import it from app.e4_monitoring.state.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path  # at run time: typing.get_type_hints() resolves the port's annotations (test_ports)
from typing import Any, Literal, Protocol
from uuid import UUID

from app.common.types import (AdmissionState, AlreadyReleased, Committed, Extended, Limits, QueueEntry, Refused, Released,
                              Sitting, Snapshot, SubmitRequest, SubmitResult, User, Vector)


class E3Port(Protocol):
    def snapshot(self) -> Snapshot: ...                                            # message 3
    def allocate(self, job_id: int, vector: Vector) -> Committed | Refused: ...   # message 4
    def release(self, job_id: int) -> Released | AlreadyReleased: ...             # messages 7, 10


class E2Port(Protocol):
    def submit(self, user: User, req: SubmitRequest, source: Path) -> SubmitResult:  # message 2
        """source is the spooled upload (D-90), and req.inputs a Run's spooled inputs: plain files directly in
        DATA_DIR/spool that the caller has closed (on Windows os.replace fails on an open file). Moved into the
        job's payload folder on success. Left where they are after a 400, a 409 read before E2's lock, a
        ValueError or any failure before the move, for the caller to delete; a refusal decided after the move
        (a 409 under the lock, a 503) removes the payload folder, and the moved files with it (D-195)."""
        ...
    def capacity_changed(self) -> None: ...                                # message 8
    def requeue(self, job_id: int) -> bool: ...                            # message 11; False = retries used up
    def cancel_queued(self, job_id: int, by: str) -> bool: ...             # message 11; proposal name
    def pause_admission(self, reason: str) -> None: ...                    # message 11
    def resume_admission(self) -> None: ...                                # message 11
    def set_policy(self, policy: Literal["fcfs", "need"]) -> None: ...     # proposal name
    def queue_view(self) -> list[QueueEntry]: ...                          # proposal name
    def admission_state(self) -> AdmissionState: ...                       # PRODUCT_SPEC section 17
    def active_job(self, user: User, workload_type: str) -> int | None:
        """Read-only (D-208): the job a new job of workload_type would collide with (section 15), None if none, for
        E4 to answer 409 before it reads an upload byte; E4 must therefore read workload_type before the file part.
        submit()'s check under E2's lock still decides."""
        ...
    # A sitting's life (E2-8, PRODUCT_SPEC sections 11, 13 and 19). Each call is one transaction; ApiError 404 for an
    # unknown id. Whose evaluation or sitting it is, E4 has checked before the call
    def join(self, user: User, lab_session_id: int, token_hash: str, client_ip: str) -> Sitting: ...
    def start(self, user: User, lab_session_id: int) -> Sitting: ...
    def end_sitting(self, sitting_id: int, by: str) -> Sitting: ...        # by: the user_id of its student or of staff
    def bind(self, sitting_id: int, token_hash: str) -> bool: ...          # False = another login has the sitting
    def record_flags(self, sitting_id: int, counts: Mapping[str, int]) -> bool: ...  # False = not kept: too soon, too many
    # What a teacher does to a lab evaluation (section 13). by is the user_id who asked. A request_id applies once within its
    # evaluation: a repeat gets the first one's answer, another control under it a 409. ApiError 409 when the state does not
    # allow it, with the reason; whose evaluation it is, E4 has checked
    def extend(self, lab_session_id: int, seconds: int, by: str, request_id: UUID, user_id: str | None = None) -> Extended: ...
    def give_time_back(self, lab_session_id: int, by: str, request_id: UUID) -> Extended: ...  # what an outage took
    def end_now(self, lab_session_id: int, by: str, request_id: UUID) -> int: ...              # the sittings it ended
    def undo_end_now(self, lab_session_id: int, by: str, request_id: UUID) -> Extended: ...
    def reschedule(self, lab_session_id: int, opens_at: datetime, closes_at: datetime, by: str, request_id: UUID) -> None: ...
    def cancel_evaluation(self, lab_session_id: int, by: str, request_id: UUID) -> None: ...
    def lock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None: ...
    def unlock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None: ...
    def move(self, sitting_id: int, by: str, request_id: UUID) -> None:
        """The sitting is bound to nobody, so the student's next login binds it. E4 ends the student's logins first, or the
        old PC binds it again."""
        ...
    def reopen(self, sitting_id: int, by: str, request_id: UUID, seconds: int = 0) -> Sitting: ...
    def announce(self, lab_session_id: int, text: str, by: str, request_id: UUID) -> None: ...
    def release_evaluation(self, lab_session_id: int, results: bool | None, cases: bool, by: str, request_id: UUID) -> None:
        """results True shows the students their scores, False holds them, None leaves that as it is. cases True shows the
        hidden cases and ends the evaluation for good."""
        ...
    def rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> list[int]: ...  # the new job_ids
    def cancel_rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> int: ...  # how many waited
    def record_publication(self, lab_session_id: int, by: str) -> list[int]: ...  # the problems for E1's publish_problems()


class E1Port(Protocol):
    def dispatch(self, job_id: int, allocation_id: int, limits: Limits, file_ref: str) -> int: ...  # message 5
    def stop(self, job_id: int) -> None: ...      # message 9: stop and confirm; raises StopNotConfirmed
    def cancel(self, job_id: int, by: str) -> None: ...                    # message 9; proposal name
    def check_sandboxes(self) -> None: ...        # D-360: ApiError 409 in the runner's words while none can start
    def publish_problems(self, problem_ids: Sequence[int], by: str) -> None:
        """The problems become bank problems (PRODUCT_SPEC section 17), all of them or, with NotFound for an unknown id,
        none; a repeat changes nothing. by is the user_id who asked, for the log."""
        ...


class E4Port(Protocol):
    def heartbeat(self, attempt_id: int) -> bool: ...        # message 6; False = ignored (worker not alive)
    def register_worker(self, attempt_id: int) -> None: ...  # proposal name
    def close_worker(self, attempt_id: int) -> bool: ...     # proposal name; True = caller owns the ending
    def reopen_worker(self, attempt_id: int) -> bool:        # D-222, approved by D-224; built in E4-5
        """The caller gives back the ending close_worker() gave it, which it could not save: the worker's row alive
        again with its last beat, so the sweep finds it lost and recovers it (FR-14). True when the row was closed and
        belongs to the open attempt of a running job; False, with nothing changed, for any other row: alive or lost
        (the sweep has it already), an ended attempt, or a job no longer running (E4-5's decision 4)."""
        ...
    def publish(self, event: dict[str, Any]) -> None: ...    # message 12; outside transactions only
    def sittings_ended(self, user_ids: Collection[str]) -> None:
        """E2's lab sittings of these students have ended: their pages' sockets close, since each may see more now than
        its evaluation (PRODUCT_SPEC section 19). Returns at once, whatever their number."""
        ...


@dataclass
class Engines:
    e1: E1Port
    e2: E2Port
    e3: E3Port
    e4: E4Port


_installed: Engines | None = None


def install(e: Engines) -> None:
    """main.py installs the real engines; tests install the stubs of tests/stubs.py."""
    global _installed
    _installed = e


def engines() -> Engines:
    if _installed is None:
        raise RuntimeError("no engines installed: main.py calls install(), tests call install_stubs()")
    return _installed
