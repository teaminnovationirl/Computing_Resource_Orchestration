"""Plan 12.3's test_restart on the real server (slice C-1b): the server stops with jobs waiting and running and starts
again on the same database and DATA_DIR. Its reconciliation ends each job as plan 10.7's table says before uvicorn takes
a request, E2's rebuild restores the queue in arrival order (a requeued job keeps its submitted_at, invariant 8), every
job then completes, and both invariant queries are clean, with one release audit row for each allocation.

Two stops (Must 2 of the plan's review): a graceful one, through the lifespan, with one FakeRunner shared by both
servers as Docker's containers outlive the server; and a hard kill of `python -m app.main` run as a child process (F2's
rehearsal), whose sandboxes die with it. The CPU row is cut to one job's worth, so one job runs and the others wait. A
graceful stop leaves no job admitted or allocated (admission stops first), so one job is set admitted while the server
is down, as a crash between E2's admission and E3's allocation leaves it. tests/e4/test_reconcile.py covers the other
rows of the table."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Final

import httpx
import psycopg
import pytest

from app.common.clock import RealClock
from app.common.db import tx
from app.e1_execution.fake_runner import FakeRunner
from app.e4_monitoring.state import transition
from tests.e4.support import make_accounts, session_for
from tests.helpers import ROOT, logged
from tests.system.support import (ECHO_C, SLEEP_C, Served, SysDb, finished, pool_on, settled_invariants, state_of,
                                  submit, submitted, wait_for)

pytestmark = [pytest.mark.system, pytest.mark.slow]
LOST_AT_RESTART: Final = [("failed", "E4", "worker lost at restart"), ("released", "E3", "release committed"),
                          ("queued", "E2", "requeue 1 of 2")]
PLANTED: Final = "test: the crash came before E3's allocation"
RUNNING: Final = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+)")


def cut_cpu(owner_url: str) -> None:
    """One 1000-millicore job at a time: 1,800 allocatable millicores."""
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute("UPDATE resources SET total = 2000, reserved = 200 WHERE resource_id = 1")


def students(count: int) -> list[str]:
    """count new students, each with a session made as login makes one; their tokens."""
    return [session_for(user_id) for user_id, _ in make_accounts(count)]


def first_then_waiting(client: httpx.Client, tokens: list[str]) -> list[int]:
    """The first student's job, running (5 s: the Run's cap for each input ends its sleep), then a Run of each other
    student, waiting for the one CPU slot."""
    first = submitted(submit(client, tokens[0], "code_run", "sleep.c", SLEEP_C))
    wait_for(lambda: state_of(first) == "running", 30, "the first job's start")
    return [first] + [submitted(submit(client, token, "code_run", "echo.c", ECHO_C, inputs=[b"hi\n"]))
                      for token in tokens[1:]]


def moves(job_id: int) -> list[tuple[str, str, str]]:
    with tx("E4") as t:
        rows = t.execute("SELECT to_state::text, actor, reason FROM job_state_history WHERE job_id = %s "
                         "ORDER BY event_id", (job_id,)).fetchall()
    return [(state, actor, reason) for state, actor, reason in rows]


def attempts(job_id: int) -> list[tuple[int, bool, str | None]]:
    """(attempt_no, still open, its worker row's status) of each attempt of the job."""
    with tx("E4") as t:
        rows = t.execute("SELECT a.attempt_no, a.ended_at IS NULL, w.status::text FROM attempts a "
                         "LEFT JOIN worker_liveness w ON w.attempt_id = a.attempt_id WHERE a.job_id = %s "
                         "ORDER BY a.attempt_no", (job_id,)).fetchall()
    return [(no, open_, status) for no, open_, status in rows]


def db_now() -> datetime:
    with tx("E4") as t:
        row = t.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    now: datetime = row[0]
    return now


def admitted_since(at: datetime, jobs: list[int]) -> list[int]:
    """The jobs in the order E2 admitted them after at."""
    with tx("E4") as t:
        rows = t.execute("SELECT job_id FROM job_state_history WHERE to_state = 'admitted' AND at > %s "
                         "AND job_id = ANY(%s) ORDER BY event_id", (at, jobs)).fetchall()
    return [job_id for (job_id,) in rows]


def released_twice() -> list[int]:
    """Allocations with more than one release audit row (FR-13: a release happens once)."""
    with tx("E3") as t:
        rows = t.execute("SELECT allocation_id FROM allocation_audit WHERE action = 'release' "
                         "GROUP BY allocation_id HAVING count(*) > 1").fetchall()
    return [allocation_id for (allocation_id,) in rows]


def check_the_restart(sysdb: SysDb, log: Path, jobs: list[int], restarted_at: datetime) -> None:
    """Plan 10.7 for the running job (its worker lost at the restart, failed by E4, released, queued again), the queue
    in arrival order, the reconciliation's counts, every job completed, one release audit row each."""
    first = jobs[0]
    with pool_on(sysdb.app_url):
        made = moves(first)
        lost = made.index(LOST_AT_RESTART[0])
        assert made[lost - 1][:2] == ("running", "E1") and made[lost:lost + 3] == LOST_AT_RESTART
        assert admitted_since(restarted_at, jobs) == jobs  # the requeued first job keeps its place
        assert attempts(first) == [(1, False, "lost"), (2, False, "closed")]
        assert all(finished(job) for job in jobs)
        assert released_twice() == []
    done = logged(log, "reconcile_done")[-1]
    assert (done["running"], done["workers_lost"], done["unfinished"], done["violations"]) == (1, 1, 0, 0), done
    settled_invariants(sysdb.app_url)


def test_a_graceful_stop_then_a_restart_reconciles_each_job_and_restores_the_queue(serve: Callable[..., Served],
                                                                                   sysdb: SysDb, data_dir: Path):
    """Catches a stop that writes an end for an abandoned job, a restart that admits before its reconciliation (the
    admitted job would be allocated twice or stay admitted), a leftover sandbox not stopped before the release
    (invariant 4), and a rebuild that loses the requeued job's place."""
    cut_cpu(sysdb.owner_url)
    runner = FakeRunner(RealClock())  # the sandboxes outlive the server, as Docker's containers do
    first = serve(runner=runner)
    tokens = students(4)
    with first.client() as client:
        jobs = first_then_waiting(client, tokens)
    first.stop()
    log = data_dir / "logs" / "server.log"
    assert [line["abandoned"] for line in logged(log, "e1_shutdown")] == [[jobs[0]]]
    sandbox = f"job-{jobs[0]}-a1"
    assert sandbox in runner.list_sandboxes()
    with pool_on(sysdb.app_url):
        assert [state_of(job) for job in jobs] == ["running", "queued", "queued", "queued"]
        assert attempts(jobs[0]) == [(1, True, "alive")]
        with tx("E2") as t:
            transition(t, jobs[3], "admitted", "E2", PLANTED, expected="queued")
        restarted_at = db_now()

    second = serve(runner=runner)
    wait_for(lambda: all(finished(job) for job in jobs), 60, "every job's end")
    second.stop()
    assert sandbox not in runner.list_sandboxes()
    with pool_on(sysdb.app_url):
        assert moves(jobs[3])[1:3] == [("admitted", "E2", PLANTED), ("queued", "E4", "reconcile: restart")]
    assert logged(log, "reconcile_done")[-1]["admitted"] == 1
    check_the_restart(sysdb, log, jobs, restarted_at)


def served_port(log: Path, child: subprocess.Popen[bytes]) -> int:
    """The port the child server bound, from uvicorn's line in server.log."""
    found: list[int] = []

    def up() -> bool:
        assert child.poll() is None, f"the server exited with {child.returncode}"
        match = RUNNING.search(log.read_text(encoding="utf-8")) if log.is_file() else None
        if match is not None:
            found.append(int(match.group(1)))
        return bool(found)

    wait_for(up, 60, "the child server's startup")
    return found[0]


def advisory_locks(sysdb: SysDb) -> int:
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        row = conn.execute("SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                           "WHERE l.locktype = 'advisory' AND d.datname = %s", (sysdb.name,)).fetchone()
    assert row is not None
    count: int = row[0]
    return count


def test_a_killed_server_restarted_on_its_database_reconciles_each_job_and_restores_the_queue(
        serve: Callable[..., Served], sysdb: SysDb, data_dir: Path):
    """F2's rehearsal: `python -m app.main` killed with a job running and two waiting, then started again. Catches an
    instance lock that outlives its process (the restart would be refused), and a running job left running or holding
    after the restart, whose sandbox died with the server."""
    cut_cpu(sysdb.owner_url)
    log = data_dir / "logs" / "server.log"
    env = {**os.environ, "DATABASE_URL": sysdb.app_url, "DATA_DIR": str(data_dir), "SANDBOX_BACKEND": "fake"}
    with (data_dir.parent / "child.out").open("wb") as sink:
        child = subprocess.Popen([sys.executable, "-m", "app.main", "--port", "0"], cwd=ROOT, env=env, stdout=sink,
                                 stderr=subprocess.STDOUT)
    try:
        port = served_port(log, child)
        with pool_on(sysdb.app_url):
            tokens = students(3)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
                jobs = first_then_waiting(client, tokens)
            child.kill()
            child.wait(30)
            wait_for(lambda: advisory_locks(sysdb) == 0, 30, "the killed server's instance lock to go")
            assert [state_of(job) for job in jobs] == ["running", "queued", "queued"]
            assert attempts(jobs[0]) == [(1, True, "alive")]
            restarted_at = db_now()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(30)

    second = serve()
    wait_for(lambda: all(finished(job) for job in jobs), 60, "every job's end")
    second.stop()
    check_the_restart(sysdb, log, jobs, restarted_at)
