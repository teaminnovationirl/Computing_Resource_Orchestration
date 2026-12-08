"""Labels and the instance on real containers (E1-3a, plan "Tests"; design 3): every container carries orch.instance,
orch.job_id and orch.attempt_id; a runner lists, stops and removes only its own instance's containers, so a test server
and the development server sharing Docker Desktop never touch each other's. The startup's sandboxes step (design 7,
plan 10.7's container row) removes the boxes of jobs that are not allocated or running."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.common.clock import RealClock
from app.e1_execution.launcher import ThreadLauncher
from app.e1_execution.service import E1Service
from tests.e1.boxes import Boxes, docker
from tests.helpers import TempDb, assert_invariants, make_job

pytestmark = pytest.mark.docker


def test_a_box_carries_its_instance_job_and_attempt_labels(boxes: Boxes) -> None:
    box = boxes.start("job-1042-a1")
    labels = json.loads(docker("container", "inspect", "--format", "{{json .Config.Labels}}", box.container))
    assert {key: value for key, value in labels.items() if key.startswith("orch.")} == {
        "orch.instance": boxes.runner.instance, "orch.job_id": "1042", "orch.attempt_id": "1"}


def test_list_filters_by_job(boxes: Boxes) -> None:
    boxes.start("job-1-a1")
    boxes.start("job-2-a1")
    assert boxes.runner.list_sandboxes() == ["job-1-a1", "job-2-a1"]
    assert boxes.runner.list_sandboxes(1) == ["job-1-a1"]
    assert boxes.runner.list_sandboxes(3) == []


def test_another_instances_box_of_the_same_name_is_never_listed_stopped_or_removed(boxes: Boxes,
                                                                                  tmp_path: Path) -> None:
    """Catches list_sandboxes without the instance filter (planted bug 6)."""
    other = Boxes(tmp_path / "other" / "data")
    try:
        mine, theirs = boxes.start("job-1-a1"), other.start("job-1-a1")
        assert boxes.runner.instance != other.runner.instance
        assert mine.container != theirs.container
        assert boxes.runner.list_sandboxes() == ["job-1-a1"]
        assert boxes.runner.list_sandboxes(1) == ["job-1-a1"]
        boxes.runner.stop("job-1-a1", 0)
        boxes.runner.remove("job-1-a1")
        assert boxes.runner.list_sandboxes() == []
        assert not boxes.runner.exists("job-1-a1")
        assert other.runner.list_sandboxes() == ["job-1-a1"]
        assert theirs.sh("echo still").out == b"still\n"
    finally:
        other.clean()


def test_remove_leftovers_keeps_the_boxes_of_allocated_and_running_jobs(boxes: Boxes, db: TempDb) -> None:
    """Plan 10.7's container row on Docker: the boxes of ended jobs go, killed at once and removed; an allocated or
    running job's box stays and still works (test_e1_leftovers.py covers every state on FakeRunner)."""
    jobs = {state: make_job(state) for state in ("allocated", "running", "completed", "released")}
    started = {state: boxes.start(f"job-{job_id}-a1") for state, job_id in jobs.items()}
    e1 = E1Service(boxes.config, boxes.runner, ThreadLauncher(boxes.runner, RealClock()))
    removed = e1.remove_leftovers()
    assert sorted(removed) == sorted(started[state].name for state in ("completed", "released"))
    assert boxes.runner.list_sandboxes() == sorted(started[state].name for state in ("allocated", "running"))
    assert not any(boxes.runner.exists(name) for name in removed)
    assert started["running"].sh("echo kept").out == b"kept\n"
    assert_invariants()
