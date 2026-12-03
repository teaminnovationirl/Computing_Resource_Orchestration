"""Request models and response shapes of the REST API (plan 10.2, PRODUCT_SPEC section 17; slice E4-3).

Responses are built field by field from the columns each route reads, never from a whole row, so a new column is never
served by accident. Times are ISO 8601 strings of the database's timestamptz values.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.common.types import AdmissionState, QueueEntry


class PolicyBody(BaseModel):
    """PUT /api/admin/policy."""
    model_config = ConfigDict(extra="forbid", strict=True)
    policy: Literal["fcfs", "need"]


def _at(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def job_summary(row: Sequence[Any]) -> dict[str, object]:
    """One item of GET /api/jobs, from JOB_LIST's columns."""
    job_id, user_id, type_code, problem_id, state, need_class, submitted_at, verdict = row
    return {"job_id": job_id, "user_id": user_id, "type_code": type_code, "problem_id": problem_id, "state": state,
            "need_class": need_class, "submitted_at": _at(submitted_at), "verdict": verdict}


def job_detail(row: Sequence[Any], history: Sequence[Sequence[Any]], attempts: Sequence[Sequence[Any]],
               cases: Sequence[Sequence[Any]], compile_log: str, compile_log_truncated: bool) -> dict[str, object]:
    """GET /api/jobs/{id} (plan 10.2's sample), from JOB's, HISTORY's, ATTEMPTS' and CASES' columns."""
    (job_id, user_id, type_code, problem_id, lab_session_id, cpu, ram, vram, time_limit_s, need_class, state,
     retry_count, submitted_at) = row
    by_attempt: dict[int, list[dict[str, object]]] = {}
    for attempt_id, case_no, verdict, time_ms in cases:
        by_attempt.setdefault(attempt_id, []).append({"case_no": case_no, "verdict": verdict, "time_ms": time_ms})
    shown = [{"attempt_no": attempt_no, "started_at": _at(started_at), "ended_at": _at(ended_at),
              "end_reason": end_reason, "verdict": verdict, "cases": by_attempt.get(attempt_id, [])}
             for attempt_id, attempt_no, started_at, ended_at, end_reason, verdict in attempts]
    return {"job_id": job_id, "user_id": user_id, "type_code": type_code, "problem_id": problem_id,
            "lab_session_id": lab_session_id, "cpu_millicores": cpu, "ram_mib": ram, "vram_mib": vram,
            "time_limit_s": time_limit_s, "need_class": need_class, "state": state, "retry_count": retry_count,
            "submitted_at": _at(submitted_at), "verdict": shown[-1]["verdict"] if shown else None,
            "history": [{"from": from_state, "to": to_state, "actor": actor, "reason": reason, "at": _at(at)}
                        for from_state, to_state, actor, reason, at in history],
            "attempts": shown, "compile_log": compile_log, "compile_log_truncated": compile_log_truncated}


def resource(row: Sequence[Any]) -> dict[str, object]:
    """One item of GET /api/resources (plan 10.2)."""
    resource_id, kind, gpu_index, total, reserved, allocated = row
    return {"resource_id": resource_id, "kind": kind, "gpu_index": gpu_index, "total": total, "reserved": reserved,
            "allocated": allocated, "free": total - reserved - allocated}


def queue_entry(entry: QueueEntry, position: int, now: float, show_user: bool) -> dict[str, object]:
    """One item of GET /api/queue: position from 1 and the wait so far (D-126); another user's user_id is hidden
    from a student (plan 10.2)."""
    return {"position": position, "job_id": entry.job_id, "user_id": entry.user_id if show_user else None,
            "need_class": entry.need_class, "submitted_at": _at(entry.submitted_at),
            "wait_s": max(0.0, round(now - entry.submitted_at.timestamp(), 1)),
            "cpu_millicores": entry.vector.cpu_millicores, "ram_mib": entry.vector.ram_mib,
            "vram_mib": entry.vector.vram_mib}


def admission(state: AdmissionState, queued: int, running: int) -> dict[str, object]:
    """GET /api/admin/status: E2's admission state (D-196), which shows the breaker's pause (D-216), and the counts."""
    return {"paused": state.paused, "reason": state.reason, "policy": state.policy, "in_doubt": state.in_doubt,
            "lock_held_s": state.lock_held_s, "last_cycle_s": state.last_cycle_s, "queued": queued,
            "running": running}
