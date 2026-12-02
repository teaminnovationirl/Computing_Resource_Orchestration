"""Slice E1-2: dispatch() (plan 9.7 and 9.9): attempt_no counts 1 to 3, a call inside a transaction is refused, and
dispatch returns at once, with the supervisor running in a thread of its own.

The oracle is plan 9.7, the attempts CHECK and unique index of db/schema.sql, and D-72 (dispatch runs on E2's
admission thread, right after allocate()'s COMMIT, and must return at once).
"""
from __future__ import annotations

import psycopg
import pytest

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.types import Limits
from tests.e1.rig import Rig, text
from tests.helpers import assert_invariants

LIMITS = Limits(1000, 256, None, 28)


def test_attempt_no_counts_1_to_3(rig: Rig):
    """Each dispatch inserts the next attempt; a fourth is refused by the CHECK, with no supervisor started. A job
    that is not allocated closes each attempt as not_started (plan 9.5 step 1), which lets the next one open."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    ids = []
    for _ in range(3):
        ids.append(rig.dispatch(job, LIMITS))
        rig.settle(job)
    assert [row[0] for row in rig.attempts(job)] == [1, 2, 3] and len(set(ids)) == 3
    with pytest.raises(psycopg.errors.CheckViolation):
        rig.dispatch(job, LIMITS)
    assert rig.e1.supervised() == [] and len(rig.attempts(job)) == 3


def test_dispatch_inside_a_transaction_is_refused(rig: Rig):
    """Invariant 3: nothing reaches E1 while a lock may be held."""
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    with pytest.raises(RuntimeError, match="inside an open transaction"), tx("E2"):
        rig.e1.dispatch(job.job_id, 0, LIMITS, job.payload)
    assert rig.attempts(job) == [] and rig.e1.supervised() == []


def test_dispatch_returns_at_once_and_the_supervisor_runs_on(rig: Rig, clock: FakeClock):
    """D-72: dispatch runs on E2's admission thread; it returns the attempt's id while the attempt runs."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=3)
    rig.start(job)
    assert rig.e1.supervised() == [job.job_id] and rig.attempts(job)[0][3] is None
    assert rig.calls("e1.dispatch") == []  # the real E1 got it, not the stub
    clock.wait_for_waiters(3)
    clock.advance(3.0)
    rig.settle(job)
    assert rig.e1.supervised() == [] and rig.attempts(job)[0][3] == "timeout"
    assert_invariants(settled=True)


def test_a_second_open_attempt_is_refused(rig: Rig, clock: FakeClock):
    """The unique index on open attempts: a job dispatched again while its attempt runs raises, and the running
    attempt goes on to its end."""
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 100"), time_limit_s=3)
    rig.start(job)
    with pytest.raises(psycopg.errors.UniqueViolation):
        rig.dispatch(job, LIMITS)
    assert rig.e1.supervised() == [job.job_id]
    clock.wait_for_waiters(3)
    clock.advance(3.0)
    rig.settle(job)
    assert [row[3] for row in rig.attempts(job)] == ["timeout"]
