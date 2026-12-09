"""Time limits on real containers (E1-3a, plan "Tests"; FR-08, NFR-10): the runner's own timer decides timed_out,
never an exit code; a job past its time limit is stopped and failed with timeout, its container gone."""
from __future__ import annotations

import time
from datetime import timedelta

import pytest

from tests.e1.boxes import Boxes
from tests.e1.rig import Rig
from tests.helpers import assert_invariants

pytestmark = pytest.mark.docker

SLEEPER = "#include <unistd.h>\nint main(void) { sleep(30); return 0; }\n"


def test_a_1_s_timeout_of_a_30_s_sleep_is_timed_out_and_the_box_goes_on(boxes: Boxes) -> None:
    box = boxes.start()
    began = time.monotonic()
    said = box.run("sleep", "30", timeout_s=1.0)
    assert time.monotonic() - began < 10
    assert said.result.timed_out
    assert 1000 <= said.result.wall_ms < 2000
    assert box.sh("echo next").out == b"next\n"
    assert box.sh("pgrep -u 65534 -x sleep >/dev/null; echo $?").text == "1"  # the 30 s sleep is gone


def test_exit_124_by_itself_is_no_timeout(boxes: Boxes) -> None:
    """Catches timed_out read from exit code 124 (planted bug 4), which a program can give."""
    said = boxes.start().sh("exit 124", timeout_s=10)
    assert (said.result.exit_code, said.result.timed_out) == (124, False)


def test_a_command_that_ends_inside_its_timeout_is_not_timed_out(boxes: Boxes) -> None:
    said = boxes.start().run("sleep", "0.5", timeout_s=3.0)
    assert (said.result.exit_code, said.result.timed_out) == (0, False)
    assert 500 <= said.result.wall_ms < 3000


def test_a_30_s_job_with_a_5_s_limit_fails_with_timeout_within_5_plus_2_s_and_its_container_is_gone(
        docker_rig: Rig) -> None:
    """FR-08 and NFR-10 on Docker: the supervisor's deadline, then the stop with STOP_GRACE_S 2, a 1 s margin."""
    rig = docker_rig
    job = rig.job("cpu_bound", "prog.c", SLEEPER, time_limit_s=5)
    rig.run(job)
    assert rig.reasons(job)[-2:] == [("failed", "E1", "time limit exceeded"), ("released", "E3", "release committed")]
    ((_, name, started, end_reason, _),) = rig.attempts(job)
    assert (started, end_reason) == (True, "timeout")
    at = dict(rig.all("SELECT to_state::text, at FROM job_state_history WHERE job_id = %s", (job.job_id,)))
    assert timedelta(seconds=5) <= at["failed"] - at["running"] <= timedelta(seconds=5 + 2 + 1)
    assert rig.sandbox.list_sandboxes(job.job_id) == []
    assert not rig.sandbox.exists(name)
    assert not rig.holds(job)
    assert_invariants(settled=True)
