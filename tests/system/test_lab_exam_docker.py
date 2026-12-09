"""Plan 12.3's test_lab_exam on Docker (E1-3a, plan "Tests"; D-254: once before the review): test_lab_exam_fake's
scenario through the real server on SANDBOX_BACKEND=docker, real gcc in judge-c:1. A Submit of problem 12 in C gets
Accepted 10/10 and a Run echoes its input; the page sees each job's states in order, the job starts within 5 s of its
submit and is released within 2 s of its end (plan 12.3), and both invariant queries are clean.

The server sets its capacity from docker info at its start (design 13), and the sandboxes step finds nothing; every
container of the test's DATA_DIR is gone when the jobs end, and the fixture removes any left by a failing run."""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest

from tests.e1.boxes import Boxes
from tests.helpers import logged
from tests.system.support import (ECHO, LIFECYCLE, PROBLEM, STUDENT, STUDENT_PASSWORD, SUM, Page, Served, SysDb, bearer,
                                  history, login, publish_problem, settled_invariants, submit, submitted)

pytestmark = [pytest.mark.docker, pytest.mark.system]


def test_the_lab_exam_and_a_run_on_real_containers(docker_serve: Callable[..., Served], sysdb: SysDb,
                                                    data_dir: Path):
    """Catches a wiring gap between the server and DockerRunner (the worker child, its environment, the capacity
    step), a verdict lost on its way from a real container to the API, and a start or a release slower than plan
    12.3 allows on Docker."""
    served = docker_serve()
    publish_problem()
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        with Page.open(served.ws_url, token) as page:
            job_id = submitted(submit(client, token, "code_eval", "sum.c", SUM["prog.c"], problem_id=PROBLEM))
            page.until(lambda: "released" in page.states(job_id), 90, "the Submit's release")
            detail = client.get(f"/api/jobs/{job_id}", headers=bearer(token)).json()
            moves = history(job_id)
            run_id = submitted(submit(client, token, "code_run", "echo.c", ECHO["prog.c"], inputs=[b"hello\n"]))
            page.until(lambda: "released" in page.states(run_id), 90, "the Run's release")
            result = client.get(f"/api/jobs/{run_id}/run", headers=bearer(token)).json()
    leftover = Boxes(data_dir).runner.list_sandboxes()
    served.stop()

    for job in (job_id, run_id):
        states = page.states(job)
        assert states == sorted(states, key=LIFECYCLE.index) and len(set(states)) == len(states), states
        assert states[-2:] == ["completed", "released"], states
    assert [state for state, _ in moves] == list(LIFECYCLE)
    at = dict(moves)
    assert at["running"] - at["queued"] <= timedelta(seconds=5)
    assert at["released"] - at["completed"] <= timedelta(seconds=2)
    assert detail["verdict"] == "Accepted 10/10", detail
    assert [(case["case_no"], case["verdict"]) for case in detail["attempts"][-1]["cases"]] == [
        (n, "AC") for n in range(1, 11)]
    assert [(run["k"], run["stdout"]) for run in result["runs"]] == [(1, "hello\n")]
    assert leftover == []  # each job's container went with its end
    log = data_dir / "logs" / "server.log"
    [applied] = logged(log, "capacity_applied")
    assert applied["rows"][0]["kind"] == "cpu" and applied["rows"][0]["total"] > 0
    assert logged(log, "sandboxes_removed") == []
    settled_invariants(sysdb.app_url)
