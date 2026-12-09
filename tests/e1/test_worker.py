"""Slice E1-2: the worker (plan 9.4, D-07, D-142): its line protocol, its spec, the lines of an attempt on FakeRunner,
and its child process's entry. No database.

The oracle is plan 9.4's line table (each line now carries every ExecResult field, and Runs add input lines, the
approved plan), FR-09 (every case runs after a failed one) and D-142 (the worker reports facts, never verdicts).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.common.clock import FakeClock
from app.common.types import Limits
from app.config import Config
from app.e1_execution import docker_runner
from app.e1_execution.docker_runner import DockerRunner, instance_of
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.files import Files
from app.e1_execution.sandbox import ExecResult, SandboxSpec
from app.e1_execution.worker import LINE_MAX_BYTES, BadLine, Line, Plan, Spec, Step, make_runner, parse_line, run
from tests.e1.rig import text

ROOT = Path(__file__).resolve().parents[2]
RESULT = ExecResult(3, 41, False, False, True, False, 12)


@pytest.mark.parametrize("line", [
    Line("beat"), Line("done"), Line("compiled", ok=True), Line("compiled", ok=False),
    Line("case", number=3, result=RESULT), Line("input", number=5, result=RESULT), Line("ran", result=RESULT),
    Line("ran", result=ExecResult(0, 0, True, False, False, True, None)), Line("oom", text="case 3"),
    Line("error", text="SandboxError: job-1-a1 is not running"),
])
def test_a_line_reads_back_as_it_was_written(line: Line):
    data = line.encode()
    assert data.endswith(b"\n") and data.count(b"\n") == 1 and len(data) <= LINE_MAX_BYTES
    assert parse_line(data) == line


@pytest.mark.parametrize("data", [
    b"x" * (LINE_MAX_BYTES + 1), b"not json\n", b"[1, 2]\n", b'"beat"\n', b'{"t": "nap"}\n', b'{"t": "beat", "x": 1}\n',
    b'{"t": "compiled"}\n', b'{"t": "compiled", "ok": 1}\n', b'{"t": "oom", "stage": 3}\n',
    b'{"t": "case", "case_no": 0, "exit": 0, "ms": 1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
    b'{"t": "case", "case_no": true, "exit": 0, "ms": 1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
    b'{"t": "ran", "exit": true, "ms": 1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
    b'{"t": "ran", "exit": 0, "ms": -1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
    b'{"t": "ran", "exit": 0, "ms": 1, "timed_out": 0, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
    b'{"t": "ran", "exit": 0, "ms": 1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": -5}\n',
    b'{"t": "ran", "exit": null, "ms": 1, "timed_out": false, "oom": false, "truncated": false, '
    b'"stderr_truncated": false, "peak": null}\n',
])
def test_anything_else_is_no_line(data: bytes):
    """Catches a field left unchecked: a bool taken for a number, a missing or extra field, a kind not in plan 9.4,
    and a line over the cap, which is refused before it is parsed."""
    with pytest.raises(BadLine):
        parse_line(data)


def test_a_long_error_keeps_its_line_under_the_cap():
    """An exception's text can be anything: escaped, the detail still fits one line."""
    data = Line("error", text="é\U0001f600" * 5000).encode()
    assert len(data) <= LINE_MAX_BYTES and parse_line(data).t == "error"


def spec_for(run_folder: Path, *, plan: Plan = "cases", steps: tuple[Step, ...] = (), ml: bool = False,
             source: str = "prog.c", timeout_s: float = 28.0) -> Spec:
    return Spec("job-1042-a1", source, 256, str(run_folder), plan, steps, timeout_s, ml, 10.0, 65536, 2.0)


def test_a_spec_reads_back_and_refuses_anything_else(tmp_path: Path):
    spec = spec_for(tmp_path, steps=(Step(1, "/data/problems/12/01.in", 1000),))
    assert Spec.decode(spec.encode()) == spec
    body = json.loads(spec.encode())
    for broken in ({**body, "extra": 1}, {**body, "plan": "all"}, {**body, "steps": [[1, "x"]]},
                   {**body, "ram_mib": "256"}, {**body, "heartbeat_s": 0}, {**body, "ml": 1}):
        with pytest.raises(ValueError):
            Spec.decode(json.dumps(broken).encode())


class Attempt:
    """One attempt's sandbox started on FakeRunner, with its run folder, for run()."""

    def __init__(self, tmp_path: Path, clock: FakeClock, source: str, program: str, inputs: int = 0) -> None:
        self.files = Files(tmp_path / "data")
        folder = tmp_path / "data" / "payloads" / ("a" * 32)
        folder.mkdir(parents=True)
        (folder / source).write_bytes(program.encode())
        self.inputs = []
        for k in range(1, inputs + 1):
            path = tmp_path / "data" / f"{k}.in"
            path.write_bytes(b"%d\n" % k)
            self.inputs.append(path)
        self.run = self.files.new_run(1042, 1)
        self.runner = FakeRunner(clock)
        self.runner.start(SandboxSpec("job-1042-a1", Limits(1000, 256, None, 28), folder, self.run.out,
                                      {"orch.job_id": "1042"}))
        self.lines: list[Line] = []
        self._lock = threading.Lock()

    def emit(self, line: Line) -> None:
        with self._lock:
            self.lines.append(line)

    def kinds(self) -> list[str]:
        return [line.t if line.t not in ("case", "input") else f"{line.t} {line.number}" for line in self.lines
                if line.t != "beat"]


def test_a_submit_reports_every_case_also_after_a_failed_one(tmp_path: Path, clock: FakeClock):
    """FR-09: case 2 fails and case 3 still runs; the worker reports exit codes, never verdicts (D-142)."""
    attempt = Attempt(tmp_path, clock, "prog.c", text("prog.c", "print 1", "case 2 exit 4"), inputs=3)
    steps = tuple(Step(k, str(path), 1000) for k, path in enumerate(attempt.inputs, 1))
    code = run(spec_for(attempt.run.folder, steps=steps), attempt.emit, attempt.runner, clock)
    assert code == 0 and attempt.kinds() == ["compiled", "case 1", "case 2", "case 3", "done"]
    assert [line.result.exit_code for line in attempt.lines if line.result] == [0, 4, 0]


def test_a_run_reports_every_input(tmp_path: Path, clock: FakeClock):
    attempt = Attempt(tmp_path, clock, "prog.c", text("prog.c", "echo"), inputs=2)
    steps = tuple(Step(k, str(path), 1000) for k, path in enumerate(attempt.inputs, 1))
    assert run(spec_for(attempt.run.folder, plan="inputs", steps=steps), attempt.emit, attempt.runner, clock) == 0
    assert attempt.kinds() == ["compiled", "input 1", "input 2", "done"]
    assert attempt.run.input_stdout(2).read_bytes() == b"2\n"


@pytest.mark.parametrize(("markers", "kinds", "code"), [
    (("print 1",), ["compiled", "ran", "done"], 0),
    (("compile-error bad",), ["compiled", "done"], 0),
    (("oom",), ["compiled", "oom"], 0),
    (("compile-oom",), ["oom"], 0),
    (("no-such-marker",), ["error"], 1),
])
def test_one_run_and_the_early_endings(tmp_path: Path, clock: FakeClock, markers: tuple[str, ...], kinds: list[str],
                                       code: int):
    """Plan 9.4: oom ends the worker at once, error with exit code 1, done is the last line."""
    attempt = Attempt(tmp_path, clock, "prog.c", text("prog.c", *markers))
    assert run(spec_for(attempt.run.folder, plan="once"), attempt.emit, attempt.runner, clock) == code
    assert attempt.kinds() == kinds


def test_a_beat_every_heartbeat_s_from_its_own_thread(tmp_path: Path, clock: FakeClock):
    """Beats come while a command runs, every 2 s on the clock, and stop when the worker ends."""
    attempt = Attempt(tmp_path, clock, "prog.c", text("prog.c", "sleep 5"))
    done = threading.Thread(target=run, args=(spec_for(attempt.run.folder, plan="once"), attempt.emit,
                                              attempt.runner, clock))
    done.start()
    for step in (2.0, 2.0, 1.0):
        clock.wait_for_waiters(2)  # the beat thread and the command's sleep
        clock.advance(step)
    done.join(10)
    assert not done.is_alive()
    assert [line.t for line in attempt.lines] == ["compiled", "beat", "beat", "ran", "done"]


def test_make_runner_builds_the_docker_runner_of_the_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Design 8 (D-213 ends): the worker child runs its commands through DockerRunner, on the DATA_DIR and image the
    server hands it (SubprocessLauncher's env, worker_env())."""
    monkeypatch.setattr(docker_runner, "find_docker", lambda: "docker")
    runner = make_runner(Config(data_dir=tmp_path))
    assert isinstance(runner, DockerRunner)
    assert runner.instance == instance_of(tmp_path) and not runner.runs_ml


FAKE_DOCKER = Path(__file__).with_name("fake_docker.py")
# The worker child as the launcher starts it, its runner on the fake CLI (argv: fake_docker.py, its state, the spec).
ON_FAKE = ("import sys\n"
           "from app.e1_execution import docker_runner, worker\n"
           "fake, state = sys.argv[1:3]\n"
           "worker.make_runner = lambda config: docker_runner.DockerRunner(config, docker=[sys.executable, fake, state])\n"
           "sys.exit(worker.main(sys.argv[3:]))\n")


def test_the_childs_warnings_reach_its_stderr_as_json_lines_with_their_fields(tmp_path: Path):
    """E13-SR-4 (D-288): the child never configured its log, so DockerRunner's warnings reached its stderr, worker.txt,
    through logging's lastResort as bare event names, their fields lost. They are JSON lines with every field, on
    stderr only: stdout is the protocol. The first exec here cannot start (the fake box holds every pid), so it is
    rescued."""
    data, state = tmp_path / "data", tmp_path / "fake"
    (state / "images").mkdir(parents=True)
    (state / "images" / "judge-c_1").write_text("")
    payload = data / "payloads" / ("a" * 32)
    payload.mkdir(parents=True)
    (payload / "prog.c").write_text("int main(void) { return 0; }\n")
    folder = Files(data).new_run(1042, 1)
    runner = DockerRunner(Config(data_dir=data), docker=[sys.executable, str(FAKE_DOCKER), str(state)])
    runner.start(SandboxSpec("job-1042-a1", Limits(1000, 256, None, 28), payload, folder.out,
                             {"orch.job_id": "1042", "orch.attempt_id": "1"}))
    (state / "boxes" / f"orch-{runner.instance}-job-1042-a1" / "hold").write_text("")
    spec = folder.folder / "spec.json"
    spec.write_bytes(spec_for(folder.folder, plan="once").encode())
    done = subprocess.run([sys.executable, "-c", ON_FAKE, str(FAKE_DOCKER), str(state), str(spec)], capture_output=True,
                          cwd=ROOT, env={**os.environ, "DATA_DIR": str(data)}, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert [parse_line(line).t for line in done.stdout.splitlines(keepends=True)][-2:] == ["compiled", "done"]
    logged = [json.loads(line) for line in done.stderr.splitlines()]
    assert [line["event"] for line in logged] == ["exec_not_started", "sandbox_rescued"]
    for line in logged:
        assert (line["level"], line["engine"]) == ("WARNING", "E1") and "job-1042-a1" in line["sandbox"], line
        assert "ts" in line
    assert "OCI runtime exec failed" in logged[0]["said"]


def test_the_child_process_reports_a_refused_setting_and_never_loads_the_database(tmp_path: Path):
    """`python -m app.e1_execution.worker <spec>` as the subprocess launcher starts it: a runner its settings cannot
    build prints one error line and exits 1; importing the worker loads no psycopg, so a child stays small."""
    spec = tmp_path / "spec.json"
    spec.write_bytes(spec_for(tmp_path, plan="once").encode())
    env = {**os.environ, "DATA_DIR": str(tmp_path), "SANDBOX_IMAGE": "Not An Image"}
    done = subprocess.run([sys.executable, "-m", "app.e1_execution.worker", str(spec)], capture_output=True,
                          cwd=ROOT, env=env, check=False, timeout=60)
    assert done.returncode == 1
    line = parse_line(done.stdout)
    assert line.t == "error" and "Not An Image" in line.text
    probe = subprocess.run([sys.executable, "-c", "import sys, app.e1_execution.worker; print('psycopg' in sys.modules)"],
                           capture_output=True, cwd=ROOT, check=False, timeout=60)
    assert probe.stdout.strip() == b"False"
