"""scripts/add_problem.py beside a running server (slice E1-4), as the owner uses it: the command in a process of its own,
then a student opens the problem, runs its sample and submits. On FakeRunner in every run, on real containers with
-m docker."""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from app.config import Config
from tests.helpers import ROOT
from tests.system.support import (ACCEPTED_C, STUDENT, STUDENT_PASSWORD, SUM, Page, Served, SysDb, bearer, login,
                                  settled_invariants, submit, submitted)

pytestmark = pytest.mark.system


def _folder(folder: Path) -> Path:
    """Seed problem 12's statement and sample 1 with three cases of our own."""
    seed = ROOT / "seed_data" / "problems" / "12"
    (folder / "samples").mkdir(parents=True)
    (folder / "problem.toml").write_bytes(b'title = "Till"\ntime_limit_ms = 1000\nvisibility = "bank"\ntags = ["math"]\n')
    for name in ("statement.md", "samples/1.in", "samples/1.out"):
        (folder / name).write_bytes((seed / name).read_bytes())
    for n, (given, expected) in enumerate(((b"1\n5\n", b"5\n"), (b"2\n1 -3\n", b"-2\n"), (b"1\n0\n", b"0\n")), 1):
        (folder / f"{n:02d}.in").write_bytes(given)
        (folder / f"{n:02d}.out").write_bytes(expected)
    return folder


def _add_run_and_submit(served: Served, sysdb: SysDb, config: Config, folder: Path, program: bytes) -> tuple[str, str]:
    """The verdicts of the Run's sample and of the Submit, for a problem added while the server runs."""
    done = subprocess.run([sys.executable, "-m", "scripts.add_problem", str(folder), "--owner", "FAC001"], cwd=ROOT,
                          env=os.environ | {"DATABASE_URL": sysdb.app_url, "DATA_DIR": str(config.data_dir)},
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    problem_id = int(done.stdout.split()[2].rstrip(","))
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        shown = client.get(f"/api/problems/{problem_id}", headers=bearer(token)).json()
        [sample] = shown["samples"]
        assert shown["title"] == "Till" and shown["statement"].startswith("# Sum of N integers")
        with Page.open(served.ws_url, token) as page:
            run_id = submitted(client.post("/api/jobs", headers=bearer(token), data={
                "workload_type": "code_run", "problem_id": str(problem_id), "sample_1": "1"}, files=[
                ("source", ("sum.c", program, "text/plain")),
                ("input_1", ("input_1.txt", sample["input"].encode(), "text/plain"))]))
            page.until(lambda: "released" in page.states(run_id), 90, "the Run's release")
            ran = client.get(f"/api/jobs/{run_id}/run", headers=bearer(token)).json()
            job_id = submitted(submit(client, token, "code_eval", "sum.c", program, problem_id=problem_id))
            page.until(lambda: "released" in page.states(job_id), 90, "the Submit's release")
            detail = client.get(f"/api/jobs/{job_id}", headers=bearer(token)).json()
    served.stop()
    settled_invariants(sysdb.app_url)
    return ran["runs"][0]["verdict"], detail["verdict"]


def test_a_problem_added_beside_a_running_server_is_judged(serve: Callable[..., Served], sysdb: SysDb, config: Config,
                                                           tmp_path: Path):
    """Catches a path or a row that the script writes and the server does not find."""
    _, verdict = _add_run_and_submit(serve(), sysdb, config, _folder(tmp_path / "till"), ACCEPTED_C)
    assert verdict == "Accepted 3/3"


@pytest.mark.docker
def test_a_problem_added_beside_a_running_server_is_judged_on_docker(docker_serve: Callable[..., Served], sysdb: SysDb,
                                                                     docker_config: Config, tmp_path: Path):
    """The same with a real program, whose Run of the shown sample is AC: what the page shows is the sample's own bytes."""
    verdicts = _add_run_and_submit(docker_serve(), sysdb, docker_config, _folder(tmp_path / "till"), SUM["prog.c"])
    assert verdicts == ("AC", "Accepted 3/3")
