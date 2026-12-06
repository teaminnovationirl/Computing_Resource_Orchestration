"""Plan 12.2 steps 5 and 6, plan 12.3's test_lab_exam_fake (slice C-1b): the section 12 sample through the real server,
over HTTP and the hub, on FakeRunner. It runs outside a sitting until E2-8 and E4-8 add sittings (D-253), so problem 12
goes into the bank first: outside a sitting a student may submit only a bank problem.

The hub keeps one entry a job in a socket's queue, a newer state replacing one not yet sent (D-237), and only the end
state keeps its own entry (D-239). So a page sees its job's states in order, never one twice, always completed and
released; job_state_history holds all six (plan 12.3's order)."""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest

from tests.system.support import (ACCEPTED_C, ECHO_C, LIFECYCLE, PROBLEM, STUDENT, STUDENT_PASSWORD, Page, Served,
                                  SysDb, bearer, history, login, publish_problem, settled_invariants, submit, submitted)

pytestmark = pytest.mark.system


def test_the_lab_exam_and_a_run_through_http_and_the_hub(serve: Callable[..., Served], sysdb: SysDb):
    """Catches a wiring gap between the engines (the swaps of plan 12.2), an event the hub does not deliver or delivers
    out of order, a verdict lost on its way to the API, and a start or a release slower than plan 12.3 allows."""
    served = serve()
    publish_problem()
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        with Page.open(served.ws_url, token) as page:
            job_id = submitted(submit(client, token, "code_eval", "prog.c", ACCEPTED_C, problem_id=PROBLEM))
            page.until(lambda: "released" in page.states(job_id), 30, "the Submit's release")
            detail = client.get(f"/api/jobs/{job_id}", headers=bearer(token)).json()
            moves = history(job_id)
            run_id = submitted(submit(client, token, "code_run", "echo.c", ECHO_C, inputs=[b"hello\n"]))
            page.until(lambda: "released" in page.states(run_id), 30, "the Run's release")
            result = client.get(f"/api/jobs/{run_id}/run", headers=bearer(token)).json()
    served.stop()

    for job in (job_id, run_id):
        states = page.states(job)
        assert states == sorted(states, key=LIFECYCLE.index) and len(set(states)) == len(states), states
        assert states[-2:] == ["completed", "released"], states
        seqs = [event["seq"] for event in page.events[job]]
        assert seqs == sorted(seqs), seqs
    assert [state for state, _ in moves] == list(LIFECYCLE)
    at = dict(moves)
    assert at["running"] - at["queued"] <= timedelta(seconds=5)
    assert at["released"] - at["completed"] <= timedelta(seconds=2)
    assert detail["verdict"] == "Accepted 10/10"
    assert [(case["case_no"], case["verdict"]) for case in detail["attempts"][-1]["cases"]] == [
        (n, "AC") for n in range(1, 11)]
    assert [(run["k"], run["stdout"]) for run in result["runs"]] == [(1, "hello\n")]
    settled_invariants(sysdb.app_url)
