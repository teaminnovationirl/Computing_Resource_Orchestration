"""Processes on real containers (E1-3a, plan "Tests"): a fork bomb never has more than pids.max 64 processes; its case
ends as a verdict (TLE from the runner's timer; when no exec can start in the full box, the helper kills); the next
case of the same box passes; another box runs a command meanwhile.

The count is sampled while nothing else runs in the box: pids.peak is no measure of the program, because a docker
exec into a full box moves Docker's own processes in, which the kernel does not hold to pids.max (only fork is):
measured, the bomb alone peaks at 64 and an exec lifts the peak to 70 (D-278)."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.e1_execution.judge import case_verdict
from tests.e1.boxes import Box, Boxes, docker

pytestmark = pytest.mark.docker

BOMB = b"#include <unistd.h>\nint main(void) { for (;;) fork(); }\n"


def cgroup(box: Box, name: str) -> str:
    return box.sh(f"cat /sys/fs/cgroup/{name}").text


def pids_seen_by_docker(box: Box) -> int:
    return int(docker("stats", "--no-stream", "--format", "{{.PIDs}}", box.container).strip())


def test_a_fork_bomb_is_held_at_64_processes_and_its_case_ends_as_tle(boxes: Boxes) -> None:
    bombed = boxes.start("job-1-a1", files={"prog.c": BOMB})
    other = boxes.start("job-2-a1")
    compiled = bombed.run("gcc", "-O2", "-o", "/out/prog", "/job/prog.c", merge=True)
    assert compiled.result.exit_code == 0, compiled.out
    with ThreadPoolExecutor(1) as pool:
        bomb = pool.submit(bombed.run, "/out/prog", timeout_s=15.0)
        deadline = time.monotonic() + 30  # real seconds bound a failing test
        while pids_seen_by_docker(bombed) < 64:
            assert time.monotonic() < deadline, "the bomb never filled its box"
        seen = [pids_seen_by_docker(bombed) for _ in range(2)]
        assert not bomb.done()
        assert other.sh("echo meanwhile").out == b"meanwhile\n"
        assert not bomb.done()  # the other box answered while the bomb held every pid of its own
        said = bomb.result(timeout=60)
    assert seen == [64, 64]  # held at pids.max, never above
    assert (said.result.timed_out, said.result.oom_killed) == (True, False)
    assert case_verdict(said.result, Path("unused"), Path("unused")) == "TLE"
    assert int(cgroup(bombed, "pids.events").split()[1]) > 0  # forks were refused at the limit
    assert bombed.sh("echo next case").out == b"next case\n"
    assert bombed.sh("pgrep -c -x prog; true").text == "0"  # no bomb process is left
