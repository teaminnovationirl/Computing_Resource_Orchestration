"""Stopping on real containers (E1-3a, plan "Tests"; design 5): SIGTERM to every job process, then the container's
kill after the grace; no SIGTERM without a grace; a program's kill(-1, SIGKILL) cannot end its sandbox; a job process
that outlives its command is gone when exec() returns (E13-SR-1, D-286); remove() is idempotent and exists() is False
after it."""
from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

from app.e1_execution.sandbox import SandboxError
from tests.e1.boxes import Box, Boxes, Said, docker

pytestmark = pytest.mark.docker

TRAPPER = "trap 'echo got-term; exit 0' TERM; sleep 30 & wait"
IGNORER = "trap '' TERM; sleep 30"
KILLER = "while :; do kill -9 -1; done"  # every process of its user, again and again (dash's builtin: no fork)
LEFTOVER = "(trap '' TERM; exec sleep 30) </dev/null >/dev/null 2>&1 & echo left"  # holds no output: the command ends


def running(box: Box, script: str, out: Path, pool: ThreadPoolExecutor) -> Future[Said]:
    """script started as a job command in a thread, once its sleep shows in the box (docker top: no exec, whose
    prologue would kill it)."""
    started = pool.submit(box.run, "/bin/sh", "-c", script, timeout_s=60, out=out)
    deadline = time.monotonic() + 30  # real seconds bound a failing test
    while "sleep 30" not in docker("top", box.container):
        assert time.monotonic() < deadline, "the command never started"
    return started


def test_a_trapper_gets_sigterm_prints_its_marker_and_stop_returns_early(boxes: Boxes, tmp_path: Path) -> None:
    box, out = boxes.start(), tmp_path / "trapper.out"
    with ThreadPoolExecutor(1) as pool:
        command = running(box, TRAPPER, out, pool)
        began = time.monotonic()
        boxes.runner.stop(box.name, 2.0)
        took = time.monotonic() - began
        with pytest.raises(SandboxError, match="was stopped"):
            command.result(timeout=30)
    assert took < 2.0
    assert out.read_bytes() == b"got-term\n"
    assert docker("container", "inspect", "--format", "{{.State.Running}}", box.container).strip() == "false"


def test_an_ignorer_is_killed_after_the_2_s_grace(boxes: Boxes, tmp_path: Path) -> None:
    box = boxes.start()
    with ThreadPoolExecutor(1) as pool:
        command = running(box, IGNORER, tmp_path / "ignorer.out", pool)
        began = time.monotonic()
        boxes.runner.stop(box.name, 2.0)
        took = time.monotonic() - began
        with pytest.raises(SandboxError, match="was stopped"):
            command.result(timeout=30)
    assert 2.0 <= took < 2.0 + 1.5
    assert docker("container", "inspect", "--format", "{{.State.Running}}", box.container).strip() == "false"


def test_no_grace_sends_no_sigterm(boxes: Boxes, tmp_path: Path) -> None:
    box, out = boxes.start(), tmp_path / "trapper.out"
    with ThreadPoolExecutor(1) as pool:
        command = running(box, TRAPPER, out, pool)
        began = time.monotonic()
        boxes.runner.stop(box.name, 0)
        took = time.monotonic() - began
        with pytest.raises(SandboxError, match="was stopped"):
            command.result(timeout=30)
    assert took < 1.5
    assert out.read_bytes() == b""


def test_a_programs_kill_of_every_process_it_may_signal_leaves_its_sandbox_working(boxes: Boxes) -> None:
    """Catches the idle processes run as the job's user (planted bug 3): kill(-1, SIGKILL) then ends the box."""
    box = boxes.start()
    said = box.sh("kill -9 -1; echo after")
    assert said.result.exit_code != 0  # GNU time, the command's first process, was killed with the rest
    assert box.sh("echo alive").out == b"alive\n"


def test_a_program_that_kills_again_and_again_times_out_and_leaves_no_killer(boxes: Boxes) -> None:
    """E13-CR-1: every killer in the box is the job's user (the timeout's kill, the helper), so a program that loops
    kill(-1, SIGKILL) ends each before it acts, and its TLE became a SandboxError, a failure of the server."""
    box = boxes.start()
    said = box.run("/bin/sh", "-c", KILLER, timeout_s=1.0)
    assert said.result.timed_out
    assert "kill -9 -1" not in docker("top", box.container)  # from the host: an exec would meet the killer
    assert box.sh("echo next").out == b"next\n"


def test_a_killer_that_outlives_its_command_does_not_fail_the_next_one(boxes: Boxes) -> None:
    """E13-CR-1: the killer ends GNU time at once, so its command ends (137) after Docker's 2 s output wait while the
    killer goes on; the next command's prologue, the job's user, is killed before its marker, then the rescue's."""
    box = boxes.start()
    said = box.run("/bin/sh", "-c", KILLER, timeout_s=10.0)
    assert (said.result.exit_code, said.result.timed_out) == (137, False)
    assert box.sh("echo next").out == b"next\n"
    assert "kill -9 -1" not in docker("top", box.container)


def test_a_job_process_that_outlives_its_command_is_gone_when_exec_returns(boxes: Boxes) -> None:
    """E13-SR-1: only a timeout, a flood or a failed write killed after a command, so a job process that a command
    ending by itself left (its output closed, TERM ignored) ran on until the next prologue's kill -9 -1, which is its
    user's: it could stop that prologue before the kill and work while no timer ran. The control read finds it, and the
    helper kills it with the box paused (the owner's decision, D-286), before exec() returns."""
    box = boxes.start()
    said = box.sh(LEFTOVER)
    assert (said.result.exit_code, said.out) == (0, b"left\n")
    assert "sleep 30" not in docker("top", box.container)  # from the host: an exec's prologue would kill it
    assert box.sh("echo next").out == b"next\n"


def test_remove_is_idempotent_and_the_box_is_gone_after(boxes: Boxes) -> None:
    box, runner = boxes.start(), boxes.runner
    assert runner.exists(box.name)
    runner.stop(box.name, 0)
    assert runner.exists(box.name)  # stopped, still there until removed
    runner.remove(box.name)
    runner.remove(box.name)
    runner.stop(box.name, 0)  # a stop of what is gone changes nothing
    assert not runner.exists(box.name)
    assert runner.list_sandboxes() == []
    with pytest.raises(SandboxError):
        box.sh("true")
