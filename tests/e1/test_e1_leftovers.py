"""Slice E1-3a, design 7: plan 10.7's container row (D-244 moved it to E1-3). At startup, after the reconciliation and
before E2's rebuild, E1Service.remove_leftovers() stops at once and removes every sandbox of this server whose job is
not allocated or running; here on FakeRunner, on Docker in test_docker_sandboxes.py.

The oracle is plan 10.7's row "Containers labelled orch.job_id whose job is not allocated or running: remove them",
and design 6: a sandbox with no result to keep is killed with no grace.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.common.clock import FakeClock
from app.common.types import Limits
from app.config import Config
from app.e1_execution.launcher import ThreadLauncher
from app.e1_execution.sandbox import SandboxError, SandboxSpec
from app.e1_execution.service import E1Service
from tests.e1.rig import Runner
from tests.helpers import TempDb, assert_invariants, logged, make_job

STATES = ("queued", "admitted", "allocated", "running", "completed", "failed", "cancelled", "released")


def sandbox(runner: Runner, data: Path, name: str, job_id: int) -> None:
    """A sandbox as a supervisor starts one, left behind by a server that stopped."""
    folder = data / "payloads" / name
    out = data / "runs" / name
    folder.mkdir(parents=True)
    out.mkdir(parents=True)
    runner.start(SandboxSpec(name, Limits(1000, 256, None, 60), folder, out,
                             {"orch.job_id": str(job_id), "orch.attempt_id": "1"}))


def test_only_allocated_and_running_jobs_keep_their_sandboxes(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                              json_log: Path):
    """Catches a leftover kept (a job that ended, or one that no longer exists), a live job's sandbox removed (the
    jobs the reconciliation could not finish recovering stay allocated or running, theirs to stop), and a grace given:
    each removed sandbox is stopped with grace 0, then removed, and sandboxes_removed names them."""
    data = tmp_path / "data"
    runner = Runner(clock)
    e1 = E1Service(Config(data_dir=data), runner, ThreadLauncher(runner, clock), clock)
    jobs = {state: make_job(state) for state in STATES}
    for job_id in jobs.values():
        sandbox(runner, data, f"job-{job_id}-a1", job_id)
    gone = max(jobs.values()) + 1  # no job has this id
    sandbox(runner, data, f"job-{gone}-a2", gone)
    removed = e1.remove_leftovers()
    kept = {f"job-{jobs['allocated']}-a1", f"job-{jobs['running']}-a1"}
    assert set(runner.list_sandboxes()) == kept
    assert sorted(removed) == sorted({f"job-{job_id}-a1" for job_id in jobs.values()} - kept | {f"job-{gone}-a2"})
    assert runner.stops == [(name, 0.0) for name in removed]
    assert [record["names"] for record in logged(json_log, "sandboxes_removed")] == [removed]
    assert_invariants()


@pytest.mark.parametrize("call", ["stop", "remove"])
def test_a_sandbox_the_runner_cannot_stop_or_remove_is_named_and_the_others_still_go(
        db: TempDb, tmp_path: Path, clock: FakeClock, json_log: Path, call: str):
    """E13-CR-4a (review 1 of E1-3a; ruling 19 revised): one sandbox whose stop or remove fails no longer refuses the
    start. Catches a remove_leftovers that raises at the first failure (the leftovers after it stay, the start is
    refused) and one that passes over it unseen: every other leftover is still stopped and removed, one ERROR line
    sandbox_not_removed names each failed sandbox with its error, and staff get one alert a job, not one a sandbox."""
    data = tmp_path / "data"
    runner = Runner(clock)
    e1 = E1Service(Config(data_dir=data), runner, ThreadLauncher(runner, clock), clock)
    done, stuck = make_job("completed"), make_job("failed")
    names = [f"job-{stuck}-a1", f"job-{done}-a1", f"job-{stuck}-a2"]  # a failure first: nothing after it is skipped
    for name, job_id in zip(names, (stuck, done, stuck), strict=True):
        sandbox(runner, data, name, job_id)
    failing = runner.stop_errors if call == "stop" else runner.remove_errors
    for name in (names[0], names[2]):
        failing[name] = SandboxError(f"docker {call} {name}: device or resource busy")
    assert e1.remove_leftovers() == [names[1]]
    assert runner.list_sandboxes() == [names[0], names[2]]
    assert runner.stops == [(name, 0.0) for name in names]
    [error] = logged(json_log, "sandbox_not_removed")
    assert error["level"] == "ERROR" and error["names"] == [names[0], names[2]]
    assert error["errors"] == [f"docker {call} {name}: device or resource busy" for name in (names[0], names[2])]
    assert [line["names"] for line in logged(json_log, "sandboxes_removed")] == [[names[1]]]
    assert [event for event in db.stubs.hub.events if event.get("type") == "alert"] == [
        {"type": "alert", "kind": "sandbox_not_removed", "job_id": stuck,
         "detail": "; ".join(f"docker {call} {name}: device or resource busy" for name in (names[0], names[2]))}]
    assert_invariants()


def test_a_server_with_no_leftovers_removes_nothing(db: TempDb, tmp_path: Path, clock: FakeClock, json_log: Path):
    """FakeRunner's sandboxes live in the server's process, so a fresh start finds none: no query, no log line."""
    runner = Runner(clock)
    e1 = E1Service(Config(data_dir=tmp_path / "data"), runner, ThreadLauncher(runner, clock), clock)
    assert e1.remove_leftovers() == [] and runner.stops == []
    assert logged(json_log, "sandboxes_removed") == []


def test_a_name_no_supervisor_makes_is_left_and_named(db: TempDb, tmp_path: Path, clock: FakeClock, json_log: Path):
    """A sandbox named otherwise than job-<job_id>-a<attempt_no> was not made by this server (DockerRunner refuses
    such a name before any call): it is left as it is, and one WARNING line names it, never a failed start."""
    data = tmp_path / "data"
    runner = Runner(clock)
    e1 = E1Service(Config(data_dir=data), runner, ThreadLauncher(runner, clock), clock)
    sandbox(runner, data, "job-x-a1", 7)
    assert e1.remove_leftovers() == [] and runner.list_sandboxes() == ["job-x-a1"]
    [warning] = logged(json_log, "sandbox_unknown")
    assert warning["level"] == "WARNING" and warning["names"] == ["job-x-a1"]


def test_an_alert_names_the_containers_of_its_own_job_only(db: TempDb, tmp_path: Path, clock: FakeClock):
    """Catches one job's leftover blamed on another: each alert carries the runner's words for its own job."""
    data = tmp_path / "data"
    runner = Runner(clock)
    e1 = E1Service(Config(data_dir=data), runner, ThreadLauncher(runner, clock), clock)
    jobs = [make_job("failed"), make_job("failed")]
    for job_id in jobs:
        sandbox(runner, data, f"job-{job_id}-a1", job_id)
        runner.stop_errors[f"job-{job_id}-a1"] = SandboxError(f"job {job_id}: busy")
    assert e1.remove_leftovers() == []
    assert [(event["job_id"], event["detail"]) for event in db.stubs.hub.events if event.get("type") == "alert"] == [
        (job_id, f"job {job_id}: busy") for job_id in sorted(jobs)]
    assert_invariants()
