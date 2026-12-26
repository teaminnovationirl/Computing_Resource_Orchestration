"""Helpers of E4-5+6+7's tests: workers with real rows, last beats and job histories moved back instead of slept
(plan 15.6), the alerts the stub hub received, and Beats, a Liveness whose beats a test drops or holds up around the
beat's own statement."""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import TupleRow
from psycopg_pool import ConnectionPool

from app.common.clock import Clock
from app.common.db import Tx, tx
from app.e4_monitoring.liveness import Liveness
from tests.helpers import TempDb, make_job

LOST_AFTER_S = 6.0  # FR-12, as Config has it
Pool = ConnectionPool[psycopg.Connection[TupleRow]]


def open_attempt(job_id: int, attempt_no: int = 1) -> int:
    """The job's attempt attempt_no, started and open, written by E1; returns its attempt_id."""
    with tx("E1") as cur:
        row = cur.execute("INSERT INTO attempts (job_id, attempt_no, sandbox_name, started_at) "
                          "VALUES (%s, %s, %s, clock_timestamp()) RETURNING attempt_id",
                          (job_id, attempt_no, f"job-{job_id}-a{attempt_no}")).fetchone()
    assert row is not None
    return row[0]


def running_attempt() -> tuple[int, int]:
    """A running job of a new student and its open attempt, written by E1; returns (job_id, attempt_id)."""
    job_id = make_job("running")
    return job_id, open_attempt(job_id)


def row_of(db: TempDb, attempt_id: int) -> tuple[str, datetime] | None:
    """(status, last_beat_at) of the attempt's liveness row, read on a connection of its own."""
    with psycopg.connect(db.owner_url) as conn:
        row = conn.execute("SELECT status, last_beat_at FROM worker_liveness WHERE attempt_id = %s",
                           (attempt_id,)).fetchone()
    return None if row is None else (row[0], row[1])


def age(db: TempDb, attempt_id: int, seconds: float, status: str = "alive") -> None:
    """Set the row's last beat seconds before now, with the status given (plan 15.6: no sleep)."""
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        done = conn.execute("UPDATE worker_liveness SET status = %s, "
                            "last_beat_at = clock_timestamp() - make_interval(secs => %s) WHERE attempt_id = %s",
                            (status, seconds, attempt_id)).rowcount
    assert done == 1, f"no liveness row for attempt {attempt_id}"


def age_job(db: TempDb, job_id: int, seconds: float) -> None:
    """Move the job's history seconds back (plan 15.6: no sleep). The history is append-only, so the owner turns
    triggers off for this one transaction, as tests/schema/test_capacity.py does."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        done = conn.execute("UPDATE job_state_history SET at = at - make_interval(secs => %s) WHERE job_id = %s",
                            (seconds, job_id)).rowcount
    assert done > 0, f"no history for job {job_id}"


def alerts(db: TempDb, kind: str) -> list[dict[str, Any]]:
    """The alerts of one kind the stub hub received, in order."""
    return [e for e in db.stubs.hub.events if e.get("type") == "alert" and e.get("kind") == kind]


def alerts_and_ends(db: TempDb, *kinds: str) -> list[tuple[str, str, int | None]]:
    """The alerts of the kinds given and their ends (alert_over) that the stub hub received, in order, as (type, kind,
    job_id)."""
    return [(e["type"], e["kind"], e["job_id"]) for e in db.stubs.hub.events
            if e.get("type") in ("alert", "alert_over") and e.get("kind") in kinds]


def end_backend(t: Tx, owner_url: str) -> None:
    """End the backend of t's connection from the owner's connection, which waits until it is gone, so t's next
    statement fails as a dropped connection does (E1's DropTheDatabase does the same to a save)."""
    row = t.execute("SELECT pg_backend_pid()").fetchone()
    assert row is not None
    with psycopg.connect(owner_url, autocommit=True) as owner:
        assert owner.execute("SELECT pg_terminate_backend(%s, 5000)", (row[0],)).fetchone() == (True,)


def wait_until_unlocked(db: TempDb, attempt_id: int, timeout_s: float = 10.0) -> None:
    """Return once nobody holds the attempt's liveness row: a lock wait of the owner's own, bounded by
    lock_timeout, so a row that stays locked fails the test (55P03) instead of hanging it."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(f"{int(timeout_s * 1000)}ms")))
        conn.execute("SELECT 1 FROM worker_liveness WHERE attempt_id = %s FOR UPDATE", (attempt_id,))
        conn.rollback()


class Beats(Liveness):
    """Liveness whose beats a test drops or holds up, around the beat's own statement: an attempt in block_before
    waits for release before its UPDATE, one in drop then has its transaction's backend ended (so its UPDATE fails
    at once), and one in block_after waits for release after its UPDATE. Each wait sets blocked first."""

    def __init__(self, pool: Pool, clock: Clock, owner_url: str, lost_after_s: float = LOST_AFTER_S) -> None:
        super().__init__(pool, clock, lost_after_s)
        self.owner_url = owner_url
        self.drop: set[int] = set()
        self.block_before: set[int] = set()
        self.block_after: set[int] = set()
        self.blocked = threading.Event()
        self.release = threading.Event()

    def _beat(self, t: Tx, attempt_id: int) -> bool:
        if attempt_id in self.block_before:
            self._hold_up()
        if attempt_id in self.drop:
            end_backend(t, self.owner_url)
        alive = super()._beat(t, attempt_id)
        if attempt_id in self.block_after:
            self._hold_up()
        return alive

    def _hold_up(self) -> None:
        self.blocked.set()
        assert self.release.wait(10), "Beats: never released"  # real seconds bound a failing test
