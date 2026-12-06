"""Plan 12.2's stub swaps 1 to 4 on the real server (slice C-1b), each with 12.2's check; steps 5 and 6 are
test_lab_exam_fake's, step 7 test_worker_lost_system's. main.py wires every engine at once, so each swap's message is
checked by what only the real engine on the other side does: E3's allocation after E2's admission (messages 3 and 4),
E1's start after E3's COMMIT (5), E3's release after E1's end and E2's wake by capacity_changed (7 and 8), and the
liveness rows E4 keeps for E1's attempts (6).

The CPU row is cut to one job's worth and the admission period set to 30 s, so a queued job can start only when the
release's capacity_changed() wakes E2: "the next job is admitted at once"."""
from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from app.common.db import tx
from app.config import Config
from tests.helpers import assert_invariants
from tests.system.support import (ECHO_C, NAP_C, OTHER_STUDENT, STUDENT, STUDENT_PASSWORD, Served, SysDb, finished,
                                  login, settled_invariants, state_of, submit, submitted, wait_for)

pytestmark = pytest.mark.system


def moves(job_id: int) -> list[tuple[str, str, Any]]:
    """(to_state, actor, at) of each move of the job."""
    with tx("E4") as t:
        rows = t.execute("SELECT to_state::text, actor, at FROM job_state_history WHERE job_id = %s "
                         "ORDER BY event_id", (job_id,)).fetchall()
    return [(state, actor, at) for state, actor, at in rows]


def liveness(job_id: int) -> list[tuple[str, Any]]:
    """(status, last_beat_at) of the worker row of each attempt of the job."""
    with tx("E4") as t:
        rows = t.execute("SELECT w.status::text, w.last_beat_at FROM worker_liveness w "
                         "JOIN attempts a ON a.attempt_id = w.attempt_id WHERE a.job_id = %s ORDER BY a.attempt_no",
                         (job_id,)).fetchall()
    return [(status, beat) for status, beat in rows]


def test_swaps_1_to_4(serve: Callable[..., Served], sysdb: SysDb, config: Config):
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:  # one 1000-millicore job at a time
        conn.execute("UPDATE resources SET total = 2000, reserved = 200 WHERE resource_id = 1")
    served = serve(dataclasses.replace(config, admission_cycle_s=30.0))
    with served.client() as client:
        first = submitted(submit(client, login(client, STUDENT, STUDENT_PASSWORD), "code_run", "nap.c", NAP_C,
                                 inputs=[b"1\n", b"2\n"]))  # 6 s of runs: beats 2 s and 4 s after the launch
        wait_for(lambda: state_of(first) == "running" and len(liveness(first)) == 1, 30, "the first job's start")
        [(status, beat)] = liveness(first)  # step 4's baseline, read before a beat can pass it
        second = submitted(submit(client, login(client, OTHER_STUDENT, STUDENT_PASSWORD), "code_run", "echo.c",
                                  ECHO_C, inputs=[b"hi\n"]))

    # Steps 1 and 2: admitted by E2, allocated by the real E3, started by the real E1; the invariants hold meanwhile.
    assert [(state, actor) for state, actor, _ in moves(first)] == [
        ("queued", "E2"), ("admitted", "E2"), ("allocated", "E3"), ("running", "E1")]
    assert_invariants()
    assert state_of(second) == "queued"  # no CPU left: it waits

    # Step 4: E1's attempt has its liveness row, beaten while it runs.
    assert status == "alive"
    wait_for(lambda: liveness(first)[0][1] > beat, 10, "a heartbeat")

    # Step 3: E1's end, the real E3's release, and E2 woken by capacity_changed(): the second job is admitted at once.
    wait_for(lambda: finished(first) and finished(second), 60, "both jobs' ends")
    released = next(at for state, _, at in moves(first) if state == "released")
    admitted = next(at for state, _, at in moves(second) if state == "admitted")
    assert timedelta(0) <= admitted - released < timedelta(seconds=2)
    for job in (first, second):
        assert [(state, actor) for state, actor, _ in moves(job)][-2:] == [("completed", "E1"), ("released", "E3")]
        assert [status for status, _ in liveness(job)] == ["closed"]  # closed by E1's end, never lost
    served.stop()
    settled_invariants(sysdb.app_url)
