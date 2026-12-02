"""Slice E1-2: a Run's inputs and its result file (PRODUCT_SPEC section 7, D-194), on the real database and E3,
FakeRunner, the thread launcher and a FakeClock.

The oracle is section 7: one compile, then each input under its own limit (the problem's time_limit_ms, or the
playground's 5 s, times the language's factor); per input its output, stderr, time, memory, whether it timed out and
its exit code, and AC or WA only for an input equal byte for byte to the sample it claims; result.json written after
the confirmed stop and before the transition, with D-150's rules per item; attempts.verdict "Ran <n>". The reviewer's
focus 3: on every ending, a timed-out input included.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.common.clock import FakeClock
from app.common.types import Vector
from app.e1_execution import files as files_module
from app.e1_execution import supervisor
from app.e1_execution.files import RunFolder
from app.e1_execution.judge import Shown
from tests.e1.rig import Rig, text
from tests.helpers import assert_invariants

ITEM = ["k", "sample", "verdict", "exit_code", "time_ms", "peak_ram_mib", "timed_out", "stdout", "stdout_truncated",
        "stderr", "stderr_truncated"]


def item(k: int, *, sample: int | None = None, verdict: str | None = None, exit_code: int | None = 0,
         time_ms: int | None = 0, timed_out: bool = False, stdout: str = "", stderr: str = "") -> dict[str, Any]:
    return {"k": k, "sample": sample, "verdict": verdict, "exit_code": exit_code, "time_ms": time_ms,
            "peak_ram_mib": None, "timed_out": timed_out, "stdout": stdout, "stdout_truncated": False,
            "stderr": stderr, "stderr_truncated": False}


def test_every_input_of_a_run_is_in_its_result_in_k_order(rig: Rig):
    job = rig.job("code_run", "prog.c", text("prog.c", "echo", "stderr err"), inputs=(b"a\n", b"", b"c\n"))
    rig.run(job)
    result = rig.result(job)
    assert list(result) == ["compiled", "compile_output", "memory_limit_mib", "runs"]
    assert (result["compiled"], result["compile_output"], result["memory_limit_mib"]) == (True, "", 256)
    assert result["runs"] == [item(1, stdout="a\n", stderr="err\n"), item(2, stderr="err\n"),
                              item(3, stdout="c\n", stderr="err\n")]
    assert all(list(each) == ITEM for each in result["runs"])
    assert rig.attempts(job)[0][3:] == ("completed", "Ran 3")
    assert rig.reasons(job)[-2][2] == "Ran 3"


# ---- focus 3: on every ending, after the confirmed stop and before the transition --------------------------

ENDINGS: dict[str, tuple[tuple[str, ...], int, float, str, str | None]] = {
    # name: markers, time_limit_s, how far the clock goes, end_reason, verdict
    "every input ends": (("echo",), 28, 0.0, "completed", "Ran 3"),
    "an input times out": (("print before", "case 2 sleep 100"), 28, 5.0, "completed", "Ran 3"),
    "the deadline": (("print before", "sleep 100"), 2, 2.0, "timeout", None),
    "the memory limit": (("print before", "case 2 oom"), 28, 0.0, "memory_limit", None),
    "a compile error": (("compile-error line 1: no",), 28, 0.0, "completed", "Compilation Error"),
    "a sandbox error": (("no-such-marker",), 28, 0.0, "crash", None),
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_the_result_is_written_after_the_confirmed_stop_and_before_the_transition(
        rig: Rig, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, ending: str):
    """Catches a result written while the sandbox runs (what it shows could still change) or after the job reads as
    ended (E4-3 would serve a finished job without its result), and an input left out of runs[]."""
    markers, time_limit_s, advance, end_reason, verdict = ENDINGS[ending]
    job = rig.job("code_run", "prog.c", text("prog.c", *markers), inputs=(b"1\n", b"2\n", b"3\n"),
                  time_limit_s=time_limit_s)
    seen: list[tuple[list[str], str]] = []
    real = supervisor.write_result

    def write_result(run: RunFolder, compiled: bool | None, shown: list[Shown], cap: int, ram: int) -> None:
        seen.append((rig.runner.list_sandboxes(job.job_id), rig.state(job)))
        real(run, compiled, shown, cap, ram)

    monkeypatch.setattr(supervisor, "write_result", write_result)
    ended: list[bool] = []
    real_publish = rig.db.stubs.e4.publish

    def publish(event: dict[str, Any]) -> None:
        if event.get("job_id") == job.job_id and event.get("state") in ("completed", "failed"):
            ended.append((rig.folder(job) / "result.json").exists())
        real_publish(event)

    monkeypatch.setattr(rig.db.stubs.e4, "publish", publish)
    rig.start(job)
    if advance:
        clock.wait_for_waiters(3)  # the supervisor, the beat thread and a sleeping command
        clock.advance(advance)
    rig.settle(job)
    assert seen == [([], "running")] and ended == [True]
    assert rig.attempts(job)[0][3:] == (end_reason, verdict)
    runs = rig.result(job)["runs"]
    assert [each["k"] for each in runs] == [1, 2, 3]
    assert_invariants(settled=True)


def test_an_input_that_timed_out_shows_what_it_printed_and_the_next_one_runs(rig: Rig, clock: FakeClock):
    """D-150's rules per item: an input that timed out has no exit code or time; its output is kept; the next input
    runs, and the Run completes (a per-input limit is no failure of the job)."""
    job = rig.job("code_run", "prog.c", text("prog.c", "print before", "case 2 print before", "case 2 sleep 100"),
                  inputs=(b"1\n", b"2\n", b"3\n"))
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(5.0)  # the playground's 5 s for C (section 7)
    rig.settle(job)
    assert rig.result(job)["runs"] == [item(1, stdout="before\n"),
                                       item(2, exit_code=None, time_ms=None, timed_out=True, stdout="before\n"),
                                       item(3, stdout="before\n", time_ms=0)]


def test_a_run_stopped_by_the_deadline_shows_each_input_as_far_as_it_got(rig: Rig, clock: FakeClock):
    """The input in progress shows what it printed; inputs never reached show nothing, never an invented output."""
    job = rig.job("code_run", "prog.c", text("prog.c", "print before", "case 2 print before", "case 2 sleep 100"),
                  inputs=(b"1\n", b"2\n", b"3\n"), time_limit_s=3)
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(3.0)
    rig.settle(job)
    assert rig.result(job)["runs"] == [item(1, stdout="before\n"),
                                       item(2, exit_code=None, time_ms=None, stdout="before\n"),
                                       item(3, exit_code=None, time_ms=None)]
    assert rig.attempts(job)[0][3] == "timeout"


# ---- samples ----------------------------------------------------------------------------------------------

def test_a_sample_input_gets_ac_or_wa_only_when_it_equals_the_sample(rig: Rig, clock: FakeClock):
    """Section 7: AC or WA only for an input byte for byte equal to samples/<n>.in, compared with samples/<n>.out as
    a case is; an edited sample, a sample the problem does not have, a custom input and a sample that timed out get
    none."""
    problem = rig.problem([], samples=[(b"1 2\n", b"3\n"), (b"5\n", b"5\n")])
    markers = ("case 1 print 3", "case 2 print 4", "case 3 print 3", "case 4 print 3", "case 5 sleep 100")
    job = rig.job("code_run", "prog.c", text("prog.c", *markers), problem_id=problem,
                  inputs=(b"1 2\n", b"5\n", b"1 2 \n", b"x\n", b"1 2\n"), samples=(1, 2, 1, None, 1))
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(1.0)  # the problem's 1,000 ms for C
    rig.settle(job)
    runs = rig.result(job)["runs"]
    assert [(each["sample"], each["verdict"]) for each in runs] == [(1, "AC"), (2, "WA"), (1, None), (None, None),
                                                                    (1, None)]
    assert runs[4]["timed_out"] is True


def test_a_sample_that_the_problem_does_not_have_is_a_custom_input(rig: Rig):
    problem = rig.problem([], samples=[(b"1\n", b"1\n")])
    job = rig.job("code_run", "prog.c", text("prog.c", "echo"), problem_id=problem, inputs=(b"1\n", b"1\n"),
                  samples=(1, 5))
    rig.run(job)
    assert [each["verdict"] for each in rig.result(job)["runs"]] == ["AC", None]


@pytest.mark.parametrize(("source", "problem_ms", "timeout_s"), [
    ("prog.c", 1500, 1.5), ("Main.java", 1500, 3.0), ("prog.py", 1500, 4.5),
    ("prog.c", None, 5.0), ("Main.java", None, 10.0), ("prog.py", None, 15.0),
])
def test_each_input_gets_the_problems_limit_or_the_playgrounds_times_the_factor(
        rig: Rig, source: str, problem_ms: int | None, timeout_s: float):
    """Section 7: inside a problem its time_limit_ms, in the playground 5 s, each times the language's factor."""
    problem = None if problem_ms is None else rig.problem([], time_limit_ms=problem_ms)
    job = rig.job("code_run", source, text(source, "echo"), problem_id=problem, inputs=(b"1\n", b"2\n"))
    rig.run(job)
    runs = [call.timeout_s for call in rig.runner.calls if call.stdin is not None]
    assert runs == [timeout_s, timeout_s]


def test_a_runs_memory_is_its_languages_profile_and_the_result_says_so(rig: Rig):
    """Section 7: a Run inside a problem is killed at its language's profile, not the problem's memory."""
    problem = rig.problem([], memory_limit_mib=128)
    job = rig.job("code_run", "Main.java", text("Main.java", "echo"), problem_id=problem, vector=Vector(1000, 384))
    rig.run(job)
    assert rig.runner.specs[0].limits.ram_mib == 384 and rig.result(job)["memory_limit_mib"] == 384


def test_the_sample_check_reads_no_more_than_the_cap(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget: 5 inputs of STDIN_MAX_BYTES, each claiming a sample larger than the cap, cost 5 execs
    and at most cap + 1 bytes read of each side of each check."""
    cap = rig.config.stdin_max_bytes
    problem = rig.problem([], samples=[(b"x" * (2 * cap), b"x\n")] * 5)
    reads: list[tuple[str, int]] = []  # (the file read, the bytes read) by files.py
    real_open: Callable[..., Any] = open

    def counting_open(path: Any, mode: str = "r", *args: Any, **rest: Any) -> Any:
        file = real_open(path, mode, *args, **rest)
        if mode == "rb" and Path(path).suffix == ".in":
            real_read = file.read

            def read(size: int = -1) -> bytes:
                data = real_read(size)
                reads.append((Path(path).parent.name, len(data)))
                return data

            file.read = read
        return file

    monkeypatch.setattr(files_module, "open", counting_open, raising=False)
    inputs = tuple(b"x" * cap for _ in range(5))
    job = rig.job("code_run", "prog.c", text("prog.c", "print x"), problem_id=problem, inputs=inputs,
                  samples=(1, 2, 3, 4, 5))
    rig.run(job)
    assert len([call for call in rig.runner.calls if call.stdin is not None]) == 5
    assert sorted({name for name, _ in reads}) == ["inputs", "samples"] and len(reads) == 10
    assert max(size for _, size in reads) == cap + 1  # the samples, larger than the cap, read only that far
    assert [each["verdict"] for each in rig.result(job)["runs"]] == [None] * 5
