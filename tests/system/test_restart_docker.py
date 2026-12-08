"""Plan 10.7's container row on Docker (E1-3a, plan "Tests"; designs 3 and 7): a hard-killed server's containers after
its restart. `python -m app.main` runs on SANDBOX_BACKEND=docker as a child process and is killed with a Run running.
While it is down, a container is left for a job that ended, as a crash between an end and its container's removal
leaves one, and another server's instance on the same Docker has a container too. The server then starts again on the
same database and DATA_DIR: its reconciliation stops the running job's container and confirms it gone before the job's
release (invariant 4), the sandboxes step removes the ended job's container and logs it, the job runs again and
completes, and the other instance's container is untouched (D-264).

The killed server's worker child outlives it until its command ends (at the Run's 5 s limit, or when the
reconciliation kills the container), then ends on the broken pipe; a worker never removes a container."""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx
import pytest

import app.e3_allocation as e3
from app.common.types import AlreadyReleased, Released
from tests.e1.boxes import Boxes
from tests.helpers import ROOT, logged
from tests.system.support import (ECHO, SLEEPER_C, STUDENT, STUDENT_PASSWORD, Served, SysDb, advisory_locks, finished,
                                  login, moves, pool_on, served_port, settled_invariants, state_of, submit, submitted,
                                  wait_for)

pytestmark = [pytest.mark.docker, pytest.mark.system, pytest.mark.slow]
LOST_AT_RESTART: Final = [("failed", "E4", "worker lost at restart"), ("released", "E3", "release committed"),
                          ("queued", "E2", "requeue 1 of 2")]
BOUND_S: Final = 60.0  # real seconds: a bound on a failing test, never a pause


def test_a_killed_servers_containers_are_stopped_removed_or_left_as_theirs_at_its_restart(
        docker_serve: Callable[..., Served], sysdb: SysDb, data_dir: Path, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch):
    """Catches a restart that releases a running job while its container still exists, a sandboxes step that misses
    an ended job's container or runs before the reconciliation, and one that removes another server's containers."""
    boxes = Boxes(data_dir)  # the server's instance, seen from the test
    other = Boxes(tmp_path / "other" / "data")  # another server's instance on the same Docker
    log = data_dir / "logs" / "server.log"
    env = {**os.environ, "DATABASE_URL": sysdb.app_url, "DATA_DIR": str(data_dir), "SANDBOX_BACKEND": "docker"}
    with (data_dir.parent / "child.out").open("wb") as sink:
        child = subprocess.Popen([sys.executable, "-m", "app.main", "--port", "0"], cwd=ROOT, env=env, stdout=sink,
                                 stderr=subprocess.STDOUT)
    try:
        port = served_port(log, child)
        with pool_on(sysdb.app_url), httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            token = login(client, STUDENT, STUDENT_PASSWORD)
            done = submitted(submit(client, token, "code_run", "echo.c", ECHO["prog.c"], inputs=[b"hi\n"]))
            wait_for(lambda: finished(done), BOUND_S, "the first Run's end")
            job = submitted(submit(client, token, "code_run", "sleeper.c", SLEEPER_C))
            wait_for(lambda: state_of(job) == "running" and boxes.runner.list_sandboxes(job) == [f"job-{job}-a1"],
                     BOUND_S, "the second Run's container")
            child.kill()
            child.wait(30)
            wait_for(lambda: advisory_locks(sysdb) == 0, 30, "the killed server's instance lock to go")
            assert state_of(job) == "running"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(30)
    stray = boxes.start(f"job-{done}-a1").name
    try:
        alien = other.start(f"job-{done}-a1").name
        at_release: list[tuple[int, list[str]]] = []  # each release's job and its containers as it begins
        release = e3.release

        def watched_release(job_id: int) -> Released | AlreadyReleased:
            at_release.append((job_id, boxes.runner.list_sandboxes(job_id)))
            return release(job_id)

        monkeypatch.setattr(e3, "release", watched_release)
        served = docker_serve()
        wait_for(lambda: finished(job), BOUND_S, "the requeued Run's end")
        made = moves(job)
        left = boxes.runner.list_sandboxes()
        theirs = other.runner.list_sandboxes()
        served.stop()
    finally:
        other.clean()

    assert at_release == [(job, []), (job, [])]  # the reconciliation's release, then the second attempt's end
    assert [line["names"] for line in logged(log, "sandboxes_removed")] == [[stray]]
    assert left == []
    assert theirs == [alien]
    lost = [(state, actor, reason) for state, actor, reason, _ in made].index(LOST_AT_RESTART[0])
    assert made[lost - 1][:2] == ("running", "E1")
    assert [(state, actor, reason) for state, actor, reason, _ in made[lost:lost + 3]] == LOST_AT_RESTART
    reconciled = logged(log, "reconcile_done")[-1]
    assert (reconciled["running"], reconciled["workers_lost"], reconciled["unfinished"]) == (1, 1, 0), reconciled
    with pool_on(sysdb.app_url):
        assert finished(done) and finished(job)
    settled_invariants(sysdb.app_url)
