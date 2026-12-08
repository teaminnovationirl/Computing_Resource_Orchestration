"""Slice E1-2: the launchers (plan 9.4, 9.5, 15.5): the bounded Channel, the child process launcher with its 4 KiB
line cap, and the thread launcher of FakeRunner. No database.

The oracle is the approved plan's hostile input budget for the worker's lines (4 KiB a line, read with the cap; any
other line is the worker's error; 256 lines held, then back-pressure) and plan 9.4 (one JSON line per fact).
"""
from __future__ import annotations

import io
import sys
import threading
from pathlib import Path

import pytest

from app.common.clock import FakeClock
from app.common.types import Limits
from app.e1_execution import launcher as launcher_module
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.files import Files
from app.e1_execution.launcher import QUEUE_MAX, Bad, Channel, Eof, SubprocessLauncher, ThreadLauncher
from app.e1_execution.sandbox import SandboxSpec
from app.e1_execution.worker import LINE_MAX_BYTES, Line, Spec
from tests.e1.rig import text
from tests.helpers import logged

# A stand-in worker: prints each argument as a line, or sleeps for "sleep <s>"; the launcher adds the spec's path last.
CHILD = """\
import sys, time
for arg in sys.argv[1:-1]:
    if arg.startswith("sleep "):
        time.sleep(float(arg[6:]))
    else:
        sys.stdout.write(arg + "\\n")
        sys.stdout.flush()
"""


def drain(channel: Channel, timeout_s: float = 10.0) -> list[object]:
    """Every item until Eof; real seconds bound only a failing test."""
    items: list[object] = []
    while True:
        assert channel.arrived.wait(timeout_s), f"no Eof after {items}"
        channel.arrived.clear()
        while (item := channel.take()) is not None:
            items.append(item)
            if isinstance(item, Eof):
                return items


def test_the_channel_holds_256_lines_then_makes_the_worker_wait():
    """Back-pressure: a put past QUEUE_MAX waits for the supervisor; close() lets it go, with the line dropped."""
    channel = Channel()
    for _ in range(QUEUE_MAX):
        assert channel.put(Line("beat"))
    outcome: list[bool] = []
    blocked = threading.Thread(target=lambda: outcome.append(channel.put(Line("done"))))
    blocked.start()
    blocked.join(0.2)
    assert blocked.is_alive() and outcome == []
    assert channel.take() == Line("beat")
    blocked.join(10)
    assert outcome == [True]
    assert channel.take() == Line("beat") and channel.put(Line("beat"))  # full again
    late = threading.Thread(target=lambda: outcome.append(channel.put(Line("done"))))
    late.start()
    channel.close()
    late.join(10)
    assert outcome == [True, False]


def stand_in(tmp_path: Path, *args: str) -> SubprocessLauncher:
    return SubprocessLauncher([sys.executable, "-c", CHILD, *args])


# A stand-in worker that says, in one line of the protocol, what three variables of its environment hold.
ENV_CHILD = """\
import json, os, sys
seen = "|".join(os.environ.get(name, "-") for name in ("DATA_DIR", "SANDBOX_IMAGE", "ORCH_PROBE"))
sys.stdout.write(json.dumps({"t": "error", "detail": seen}) + "\\n")
"""


def test_a_child_gets_the_given_variables_over_the_servers_environment(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch):
    """Design 7: the server hands its workers the DATA_DIR and SANDBOX_IMAGE it runs with (worker_env()), even when it
    was built from a Config in code; everything else of its environment (PATH, for docker) stays."""
    monkeypatch.setenv("ORCH_PROBE", "kept")
    monkeypatch.setenv("SANDBOX_IMAGE", "from-the-shell")
    spec = tmp_path / "a1" / "spec.json"
    spec.parent.mkdir()
    launcher = SubprocessLauncher([sys.executable, "-c", ENV_CHILD], env={"DATA_DIR": "x", "SANDBOX_IMAGE": "y"})
    worker = launcher.launch(spec)
    assert drain(worker.channel) == [Line("error", text="x|y|kept"), Eof()]
    assert worker.join(10)


def test_a_child_process_hands_its_lines_over_then_eof(tmp_path: Path):
    spec = tmp_path / "a1" / "spec.json"
    spec.parent.mkdir()
    worker = stand_in(tmp_path, Line("compiled", ok=True).encode().decode().strip(), '{"t": "done"}').launch(spec)
    assert drain(worker.channel) == [Line("compiled", ok=True), Line("done"), Eof()]
    assert worker.join(10) and (spec.parent / "worker.txt").exists()


def test_a_child_that_prints_no_line_of_the_protocol_is_bad(tmp_path: Path):
    spec = tmp_path / "a1" / "spec.json"
    spec.parent.mkdir()
    worker = stand_in(tmp_path, '{"t": "beat"}', "hello", '{"t": "done"}').launch(spec)
    items = drain(worker.channel)
    assert items[0] == Line("beat") and isinstance(items[1], Bad) and items[2:] == [Eof()]
    worker.kill()
    assert worker.join(10)


def test_a_line_over_the_cap_is_never_held_whole():
    """The hostile input budget: a worker printing 10 MiB without a newline costs the reader LINE_MAX_BYTES + 1 bytes,
    then it is Bad and nothing more is read."""
    class Counting(io.BytesIO):
        taken = 0

        def readline(self, size: int | None = -1, /) -> bytes:
            data = super().readline(size)
            Counting.taken += len(data)
            return data

    worker = object.__new__(launcher_module._ChildWorker)  # pyright: ignore[reportPrivateUsage]
    worker.channel = Channel()
    worker._read(Counting(b"x" * (10 << 20)))  # pyright: ignore[reportPrivateUsage]
    first, second = worker.channel.take(), worker.channel.take()
    assert isinstance(first, Bad) and second == Eof() and Counting.taken == LINE_MAX_BYTES + 1


def test_kill_ends_a_child_that_would_run_on(tmp_path: Path):
    spec = tmp_path / "a1" / "spec.json"
    spec.parent.mkdir()
    worker = stand_in(tmp_path, '{"t": "beat"}', "sleep 600").launch(spec)
    assert worker.channel.arrived.wait(30) and worker.channel.take() == Line("beat")
    assert not worker.join(0.1)
    worker.kill()
    assert worker.join(10)
    assert drain(worker.channel) == [Eof()]


def test_a_thread_worker_prints_nothing_once_killed(tmp_path: Path, clock: FakeClock):
    """A killed process prints nothing more; a thread cannot be killed, so its lines are dropped instead, and it ends
    once its command raises for the removed sandbox (SUMMARY's E1-2 note on the fake sandbox)."""
    runner = FakeRunner(clock)
    files = Files(tmp_path / "data")
    payload = tmp_path / "data" / "payloads" / ("b" * 32)
    payload.mkdir(parents=True)
    (payload / "prog.c").write_bytes(text("prog.c", "sleep 50").encode())
    run = files.new_run(7, 1)
    runner.start(SandboxSpec("job-7-a1", Limits(1000, 256, None, 60), payload, run.out, {"orch.job_id": "7"}))
    run.spec.write_bytes(Spec("job-7-a1", "prog.c", 256, str(run.folder), "once", (), 60.0, False, 10.0, 65536,
                              2.0).encode())
    worker = ThreadLauncher(runner, clock).launch(run.spec)
    assert worker.channel.arrived.wait(10) and worker.channel.take() == Line("compiled", ok=True)
    worker.kill()
    runner.remove("job-7-a1")  # the stop: the sleeping command raises SandboxError, whose error line is dropped
    assert worker.join(10) and drain(worker.channel) == [Eof()]


def test_a_thread_worker_that_crashes_ends_its_output(tmp_path: Path, clock: FakeClock, json_log: Path):
    """As a child's output ends without done when it crashes, logged since no stderr file keeps it."""
    spec = tmp_path / "a1" / "spec.json"
    spec.parent.mkdir()
    spec.write_bytes(b"{not a spec")
    crashed = ThreadLauncher(FakeRunner(clock), clock).launch(spec)
    assert drain(crashed.channel) == [Eof()] and crashed.join(10)
    assert logged(json_log, "worker_crashed")[0]["level"] == "ERROR"
