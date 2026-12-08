"""The review's goal on Docker (E1-3a, plan "Tests"): a Submit of problem 12 in each of C, C++, Java and Python gets
Accepted 10/10 through the server, and a Run in each echoes its input, on real compilers in judge-c:1.

Each language's Submit is timed end to end (design 15): from the POST to the page's completed event, the moment its
verdict can be read. The line submit_timing is printed for SUMMARY (run with -rP to see it), with the history's two
parts: queued to running (admission, allocation, the container's start) and running to completed (the compile and the
ten cases). With BUSY_RUNS=n in the environment (docs/NEW_MACHINE.md's queue-full timing, never in the suite's runs)
n Runs that spin, one per fresh student, run first, and the Submit is timed beside them."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx
import pytest

from tests.e1.boxes import Boxes
from tests.e4.support import make_accounts, session_for
from tests.system.support import (ECHO, PROBLEM, STUDENT, STUDENT_PASSWORD, SUM, Page, Served, SysDb, bearer, finished,
                                  history, login, publish_problem, settled_invariants, state_of, submit, submitted,
                                  wait_for)

pytestmark = [pytest.mark.docker, pytest.mark.system]

UPLOAD = {"prog.c": "sum.c", "prog.cpp": "sum.cpp", "Main.java": "Sum.java", "prog.py": "sum.py"}  # as a page names them
RUN_INPUT = b"hello\nworld 42\n"
BUSY_RUNS: Final = int(os.environ.get("BUSY_RUNS", "0"))  # design 15's queue full; unset, the Submit runs alone
SPIN_C: Final = b"int main(void) { for (;;) {} }\n"  # C11 6.8.5p6: a constant condition is not assumed to end
SPIN_INPUTS: Final = [b""] * 5  # five inputs, each ended at its 5 s: about 25 s of one busy CPU
BOUND_S: Final = 120.0  # real seconds: a bound on a failing test, never a pause


def busy(client: httpx.Client, count: int) -> list[int]:
    """count Runs that spin, each from a fresh student, all running before the timed Submit."""
    jobs = [submitted(submit(client, session_for(user_id), "code_run", "spin.c", SPIN_C, inputs=SPIN_INPUTS))
            for user_id, _ in make_accounts(count)]
    wait_for(lambda: all(state_of(job) == "running" for job in jobs), BOUND_S, f"{count} busy Runs running")
    return jobs


@pytest.mark.parametrize("stored", list(UPLOAD))
def test_a_submit_and_a_run_in_each_language(stored: str, docker_serve: Callable[..., Served], sysdb: SysDb,
                                             data_dir: Path):
    """Catches a language the image or the judge cannot compile or run (a missing compiler, a stored name the judge
    does not know, a Java class path, Python's flags), and a Submit's verdict lost on the way to the API."""
    served = docker_serve()
    publish_problem()
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        spinning = busy(client, BUSY_RUNS) if BUSY_RUNS else []
        with Page.open(served.ws_url, token) as page:
            started = time.monotonic()
            job_id = submitted(submit(client, token, "code_eval", UPLOAD[stored], SUM[stored], problem_id=PROBLEM))
            page.until(lambda: "completed" in page.states(job_id), 120, "the Submit's verdict")
            took = time.monotonic() - started
            page.until(lambda: "released" in page.states(job_id), 30, "the Submit's release")
            detail = client.get(f"/api/jobs/{job_id}", headers=bearer(token)).json()
            at = dict(history(job_id))
            run_id = submitted(submit(client, token, "code_run", UPLOAD[stored], ECHO[stored], inputs=[RUN_INPUT]))
            page.until(lambda: "released" in page.states(run_id), 120, "the Run's release")
            result = client.get(f"/api/jobs/{run_id}/run", headers=bearer(token)).json()
        wait_for(lambda: all(finished(job) for job in spinning), BOUND_S, "the busy Runs' ends")
    leftover = Boxes(data_dir).runner.list_sandboxes()
    served.stop()

    assert detail["verdict"] == "Accepted 10/10", detail
    assert [case["verdict"] for case in detail["attempts"][-1]["cases"]] == ["AC"] * 10
    assert [(run["k"], run["stdout"]) for run in result["runs"]] == [(1, RUN_INPUT.decode())], result
    assert leftover == []
    print(f"submit_timing {stored}: {took:.2f} s end to end; queued to running "
          f"{(at['running'] - at['queued']).total_seconds():.2f} s, running to completed "
          f"{(at['completed'] - at['running']).total_seconds():.2f} s; beside {BUSY_RUNS} busy Runs")
    settled_invariants(sysdb.app_url)
