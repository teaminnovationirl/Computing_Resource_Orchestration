"""The main pool's bounds (slice C-1b, approved 2026-12-05; D-127's open item): idle_in_transaction_session_timeout 30 s,
statement_timeout 30 s and lock_timeout 5 s on every connection the server opens, while the liveness pool keeps its own.
Each bound ends as a database error, which invariant 10 governs: a lock wait in an admission cycle fails that cycle,
logged, and the next one admits."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import psycopg
import pytest

from app.common import db as db_module
from app.common.db import close_pool, init_pool
from app.main import MAIN_POOL_OPTIONS
from tests.helpers import logged
from tests.system.support import (ECHO_C, STUDENT, STUDENT_PASSWORD, Served, SysDb, finished, login,
                                  settled_invariants, submit, submitted, wait_for)

pytestmark = pytest.mark.system
BOUNDS = ("idle_in_transaction_session_timeout", "statement_timeout", "lock_timeout")


def test_every_connection_of_the_main_pool_carries_the_bounds(serve: Callable[..., Served], sysdb: SysDb):
    """Catches the main pool opened without its options: a hung statement or a forgotten transaction would then hold
    E2's lock or a resource row without end."""
    served = serve()
    pool = db_module._pool
    assert pool is not None
    with ExitStack() as held:
        connections = [held.enter_context(pool.connection()) for _ in range(served.config.db_pool_min)]
        assert len({id(conn) for conn in connections}) == served.config.db_pool_min
        for conn in connections:
            assert [conn.execute(f"SHOW {name}").fetchone() for name in BOUNDS] == [("30s",), ("30s",), ("5s",)]
    with served.running.liveness._pool.connection() as conn:  # decision 7's own: 5 s and 2 s, no lock bound
        assert [conn.execute(f"SHOW {name}").fetchone() for name in BOUNDS] == [("5s",), ("2s",), ("0",)]
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_lock_wait_fails_one_admission_cycle_and_the_next_admits(serve: Callable[..., Served], sysdb: SysDb,
                                                                  data_dir: Path):
    """Catches a lock wait without bound: E2's cycle would hang behind a held resource row, holding E2's lock, with
    nothing logged. With lock_timeout it fails at 5 s (55P03), is logged, and the cycle after the row is free admits."""
    served = serve()
    with psycopg.connect(sysdb.owner_url) as holder:
        holder.execute("SELECT 1 FROM resources WHERE resource_id = 1 FOR UPDATE")  # the CPU row, as a long allocate
        with served.client() as client:
            token = login(client, STUDENT, STUDENT_PASSWORD)
            job_id = submitted(submit(client, token, "code_run", "echo.c", ECHO_C, inputs=[b"hi\n"]))
        log = data_dir / "logs" / "server.log"
        wait_for(lambda: bool(logged(log, "admission_cycle_failed")), 20, "a cycle failed by its lock wait")
        holder.rollback()
    wait_for(lambda: finished(job_id), 30, "the job's end once the row was free")
    [failed] = logged(log, "admission_cycle_failed")
    assert "lock timeout" in failed["error"]
    assert len(logged(log, "admission_cycle_recovered")) == 1
    served.stop()
    settled_invariants(sysdb.app_url)


@pytest.mark.slow
def test_a_transaction_left_idle_is_ended_and_its_waiter_goes_on(sysdb: SysDb):
    """A holder idle in its transaction for 30 s is ended by the server (25P03), so a row it locked is free again;
    the waiter here is outside the main pool, so lock_timeout does not end it first."""
    init_pool(sysdb.app_url, 1, 1, options=MAIN_POOL_OPTIONS)
    try:
        pool = db_module._pool
        assert pool is not None
        got: list[float] = []
        with pool.connection() as idle:
            idle.execute("SET ROLE e3_role")  # as tx("E3") acts: the login alone may not lock a row
            idle.execute("SELECT 1 FROM resources WHERE resource_id = 1 FOR UPDATE")
            started = time.monotonic()

            def wait_for_the_row() -> None:
                with psycopg.connect(sysdb.owner_url) as waiter:
                    waiter.execute("SELECT 1 FROM resources WHERE resource_id = 1 FOR UPDATE")
                    got.append(time.monotonic() - started)

            waiting = threading.Thread(target=wait_for_the_row)
            waiting.start()
            waiting.join(45)
            assert got and 29 <= got[0] <= 40, got
            with pytest.raises(psycopg.errors.IdleInTransactionSessionTimeout):
                idle.execute("SELECT 1")
    finally:
        close_pool()
    settled_invariants(sysdb.app_url)
