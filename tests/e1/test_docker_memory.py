"""Memory limits on real containers (E1-3a, plan "Tests"): the memory verdict is oom_kill rising in the box's
memory.events, never exit 137. A job that uses twice its memory fails with memory_limit, in C and in Python; a program
that kills itself with SIGKILL gets RE; a slow allocator that reaches the limit near its time limit is memory_limit,
not timeout."""
from __future__ import annotations

import pytest

from app.common.types import Vector
from tests.e1.boxes import Box, Boxes
from tests.e1.rig import Rig
from tests.helpers import assert_invariants

pytestmark = pytest.mark.docker

HOG_C = """\
#include <stdlib.h>
int main(void) { /* volatile stores touch every page: -O2 drops memory nothing reads */
    size_t size = (size_t)256 << 20;
    volatile char *p = malloc(size);
    if (p == NULL) return 3;
    for (size_t i = 0; i < size; i += 4096) p[i] = 1;
    return 0;
}
"""
HOG_PY = "x = b'x' * (256 << 20)\nprint(len(x))\n"
SELF_KILL_C = "#include <signal.h>\nint main(void) { raise(SIGKILL); return 0; }\n"
SLOW_C = """\
#include <stdlib.h>
#include <unistd.h>
int main(void) {
    for (int i = 0; i < 64; i++) { /* 8 MiB every 100 ms: past 128 MiB after about 1.6 s */
        volatile char *p = malloc((size_t)8 << 20);
        if (p == NULL) return 3;
        for (size_t j = 0; j < ((size_t)8 << 20); j += 4096) p[j] = 1;
        usleep(100000);
    }
    return 0;
}
"""
SMALL = Vector(1000, 128)


def oom_kills(box: Box) -> int:
    said = box.sh("cat /sys/fs/cgroup/memory.events")
    return next(int(value) for key, value in map(str.split, said.text.splitlines()) if key == "oom_kill")


def test_twice_its_memory_raises_oom_kill_and_the_box_goes_on(boxes: Boxes) -> None:
    box = boxes.start(ram_mib=128)
    before = oom_kills(box)
    said = box.run("python3", "-c", "x = b'x' * (256 << 20)")
    assert (said.result.oom_killed, said.result.timed_out) == (True, False)
    assert oom_kills(box) == before + 1
    assert box.sh("echo next").out == b"next\n"


def test_sigkill_by_the_program_itself_is_no_memory_kill(boxes: Boxes) -> None:
    """Catches the memory verdict read from exit 137 (planted bug 2)."""
    said = boxes.start(ram_mib=128).sh("kill -9 $$")
    assert (said.result.exit_code, said.result.oom_killed) == (137, False)


@pytest.mark.parametrize(("source", "program"), [("prog.c", HOG_C), ("prog.py", HOG_PY)])
def test_a_job_using_twice_its_memory_fails_with_memory_limit(docker_rig: Rig, source: str, program: str) -> None:
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=5000, memory_limit_mib=128)
    job = rig.job("code_eval", source, program, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert rig.reasons(job)[-2] == ("failed", "E1", "memory limit exceeded")
    assert rig.attempts(job)[0][3] == "memory_limit"
    assert rig.sandbox.list_sandboxes(job.job_id) == []
    assert_invariants(settled=True)


def test_a_program_that_kills_itself_with_sigkill_gets_re(docker_rig: Rig) -> None:
    """Catches the memory verdict read from exit 137 (planted bug 2), through the judge."""
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=2000, memory_limit_mib=128)
    job = rig.job("code_eval", "prog.c", SELF_KILL_C, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert [(n, verdict) for n, verdict, _ in rig.results(job)] == [(1, "RE")]
    assert rig.attempts(job)[0][3:] == ("completed", "Runtime Error 0/1")
    assert_invariants(settled=True)


def test_a_slow_allocator_reaching_the_limit_near_its_time_limit_is_memory_limit_not_timeout(
        docker_rig: Rig) -> None:
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=2000, memory_limit_mib=128)
    job = rig.job("code_eval", "prog.c", SLOW_C, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert rig.reasons(job)[-2] == ("failed", "E1", "memory limit exceeded")
    assert rig.attempts(job)[0][3] == "memory_limit"
    assert_invariants(settled=True)
