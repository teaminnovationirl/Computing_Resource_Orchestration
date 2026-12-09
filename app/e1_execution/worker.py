"""The worker (plan 9.4, D-07, D-142): one per attempt, a child process in production (`python -m
app.e1_execution.worker <a<n>/spec.json>`), and a thread beside FakeRunner, whose sandboxes live in the server's own
process (the thread launcher, D-152). It runs one attempt's commands in its started sandbox through judge.Program
and prints one JSON line per fact, each flushed, none longer than LINE_MAX_BYTES with its newline:

    {"t": "beat"}                          every heartbeat_s, from a thread of its own, until it ends
    {"t": "compiled", "ok": true}          after the compile step (for Python the syntax check)
    {"t": "case", "case_no": 3, ...}       a Submit, after each case: every case runs (FR-09)
    {"t": "input", "k": 2, ...}            a Run, after each input: every input runs (PRODUCT_SPEC section 7)
    {"t": "ran", ...}                      a python_ml or benchmark job, after its one run
    {"t": "oom", "stage": "case 3"}        the memory limit was hit; nothing follows
    {"t": "error", "detail": "..."}        the sandbox or a file failed; exit code 1
    {"t": "done"}                          the last line; exit code 0

where ... is every field of the ExecResult: exit, ms, timed_out, oom, truncated, stderr_truncated and peak. The
worker reports facts only: it never sees an expected output, never judges and never touches the database; the
supervisor does all of that once the stop is confirmed (D-07, D-142). It imports nothing that opens a connection,
so a child process stays small (tests/e1/test_worker.py checks that psycopg is never loaded).
"""
from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, Literal, TypeGuard, cast, get_args

from app.common.clock import Clock, RealClock
from app.common.logging import to_stderr
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner
from app.e1_execution.files import RunFolder
from app.e1_execution.judge import OutOfMemory, Program
from app.e1_execution.sandbox import ExecResult, SandboxError, SandboxRunner

LINE_MAX_BYTES: Final = 4096  # a line with its newline; a longer one is no line (the supervisor's 4 KiB cap)
# Of an error's text in its line: JSON escapes a character to at most 12 bytes (a surrogate pair), so 300 stay
# under LINE_MAX_BYTES with the line's other fields.
DETAIL_MAX_CHARS: Final = 300
Kind = Literal["beat", "compiled", "case", "input", "ran", "oom", "error", "done"]
Plan = Literal["cases", "inputs", "once"]
_RESULTS: Final = ("case", "input", "ran")
_NUMBER: Final[Mapping[str, str]] = {"case": "case_no", "input": "k"}
_TEXT: Final[Mapping[str, str]] = {"oom": "stage", "error": "detail"}
# A result's fields in a line, and the ExecResult field each one carries.
_FIELDS: Final[Mapping[str, str]] = {"exit": "exit_code", "ms": "wall_ms", "timed_out": "timed_out", "oom": "oom_killed",
                                     "truncated": "output_truncated", "stderr_truncated": "stderr_truncated",
                                     "peak": "peak_ram_mib"}
_FLAGS: Final = ("timed_out", "oom", "truncated", "stderr_truncated")  # in ExecResult's order


class BadLine(ValueError):
    """A line that is no line of this protocol: the worker's own error, never the program's."""


@dataclass(frozen=True)
class Line:
    t: Kind
    ok: bool = False                   # compiled
    number: int = 0                    # case_no of a case, k of an input
    result: ExecResult | None = None   # case, input and ran
    text: str = ""                     # oom's stage, error's detail

    def encode(self) -> bytes:
        body: dict[str, object] = {"t": self.t}
        if self.t == "compiled":
            body["ok"] = self.ok
        if self.t in _NUMBER:
            body[_NUMBER[self.t]] = self.number
        if self.t in _TEXT:
            body[_TEXT[self.t]] = self.text[:DETAIL_MAX_CHARS]
        if self.t in _RESULTS:
            if self.result is None:
                raise ValueError(f"a {self.t} line needs its result")
            body.update({name: getattr(self.result, field) for name, field in _FIELDS.items()})
        return json.dumps(body).encode() + b"\n"


def parse_line(data: bytes) -> Line:
    """One line as the worker prints it, checked field by field: BadLine for anything else, a line longer than
    LINE_MAX_BYTES first, before it is parsed."""
    if len(data) > LINE_MAX_BYTES:
        raise BadLine(f"a line of more than {LINE_MAX_BYTES} bytes")
    try:
        body: object = json.loads(data)
    except (ValueError, RecursionError):
        raise BadLine("a line that is not JSON") from None
    if not isinstance(body, dict):
        raise BadLine("a line that is not an object")
    fields = cast(dict[str, object], body)
    kind = fields.get("t")
    if kind not in get_args(Kind):
        raise BadLine(f"a line of an unknown kind {str(kind)[:40]!r}")
    t = cast(Kind, kind)
    expected = {"t"} | ({"ok"} if t == "compiled" else set()) | ({_NUMBER[t]} if t in _NUMBER else set()) | (
        {_TEXT[t]} if t in _TEXT else set()) | (set(_FIELDS) if t in _RESULTS else set())
    if set(fields) != expected:
        raise BadLine(f"a {t} line with the fields {sorted(fields)}")
    ok = fields.get("ok", False)
    number = fields.get(_NUMBER.get(t, ""), 0)
    text = fields.get(_TEXT.get(t, ""), "")
    if type(ok) is not bool or type(number) is not int or not isinstance(text, str):
        raise BadLine(f"a {t} line with a field of the wrong type")
    if t in _NUMBER and number < 1:
        raise BadLine(f"a {t} line numbered {number}")
    return Line(t, ok, number, _result(fields) if t in _RESULTS else None, text)


def _result(fields: Mapping[str, object]) -> ExecResult:
    """The ExecResult a case, input or ran line carries; BadLine unless each field has its type (a bool is no
    number here)."""
    exit_code, ms, peak = fields["exit"], fields["ms"], fields["peak"]
    flags = [fields[name] for name in _FLAGS]
    if not _whole(exit_code) or not _whole(ms) or ms < 0:
        raise BadLine("exit and ms must be whole numbers, ms from 0")
    if peak is not None and not (_whole(peak) and peak >= 0):
        raise BadLine("peak must be null or a whole number from 0")
    if not all(isinstance(flag, bool) for flag in flags):
        raise BadLine(f"{', '.join(_FLAGS)} must be true or false")
    timed_out, oom, truncated, stderr_truncated = (flag is True for flag in flags)
    return ExecResult(exit_code, ms, timed_out, oom, truncated, stderr_truncated, peak)


def _whole(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class Step:
    """One case of a Submit or one input of a Run."""
    number: int          # case_no, or k
    stdin: str           # its input, a path on the host
    time_limit_ms: int   # before the language's factor


@dataclass(frozen=True)
class Spec:
    """What the worker is told: runs/<job_id>/a<n>/spec.json, written by the supervisor (D-143). It holds input
    paths only, never an expected output (D-142)."""
    sandbox: str            # SandboxSpec.name
    source: str             # a key of judge.LANGUAGES
    ram_mib: int
    run_folder: str
    plan: Plan              # every case, every input, or one run
    steps: tuple[Step, ...]
    timeout_s: float        # the one run's own timeout: the job's time limit, behind the deadline (D-142)
    ml: bool                # a python_ml job (judge.run_command)
    compile_timeout_s: float
    output_cap_bytes: int
    heartbeat_s: float

    def encode(self) -> bytes:
        body = {name: getattr(self, name) for name in self.__dataclass_fields__}
        body["steps"] = [[step.number, step.stdin, step.time_limit_ms] for step in self.steps]
        return json.dumps(body).encode()

    @classmethod
    def decode(cls, data: bytes) -> Spec:
        """ValueError for anything but what encode() writes."""
        body = json.loads(data)
        if not isinstance(body, dict) or set(body) != set(cls.__dataclass_fields__):
            raise ValueError("a spec must hold exactly the fields of Spec")
        fields = cast(dict[str, object], body)
        steps = fields["steps"]
        if not isinstance(steps, list) or fields["plan"] not in get_args(Plan):
            raise ValueError("a spec's steps must be a list and its plan cases, inputs or once")
        parsed: list[Step] = []
        for step in cast(list[object], steps):
            if not (isinstance(step, list) and len(step) == 3):
                raise ValueError("a step is [number, stdin, time_limit_ms]")
            number, stdin, limit = cast(list[object], step)
            if type(number) is not int or not isinstance(stdin, str) or type(limit) is not int:
                raise ValueError("a step is [number, stdin, time_limit_ms]")
            parsed.append(Step(number, stdin, limit))
        spec = cls(**{**fields, "steps": tuple(parsed)})
        for name, kind in (("sandbox", str), ("source", str), ("run_folder", str), ("ml", bool)):
            if type(getattr(spec, name)) is not kind:
                raise ValueError(f"a spec's {name} must be a {kind.__name__}")
        for name in ("ram_mib", "output_cap_bytes"):
            if type(getattr(spec, name)) is not int:
                raise ValueError(f"a spec's {name} must be a whole number")
        for name in ("timeout_s", "compile_timeout_s", "heartbeat_s"):
            if type(getattr(spec, name)) not in (int, float) or getattr(spec, name) <= 0:
                raise ValueError(f"a spec's {name} must be a number of seconds")
        return spec


Emit = Callable[[Line], None]


def run(spec: Spec, emit: Emit, runner: SandboxRunner, clock: Clock) -> int:
    """Run the attempt that spec describes, every fact through emit, and a beat every heartbeat_s from a thread of
    its own until the attempt's commands are done. Returns the exit code: 0 after done or oom, 1 after error."""
    ended = threading.Event()
    beats = threading.Thread(target=_beat, args=(emit, clock, ended, spec.heartbeat_s), daemon=True,
                             name=f"e1-beat-{spec.sandbox}")
    beats.start()
    try:
        return _attempt(spec, emit, runner)
    finally:
        ended.set()
        beats.join()


def _beat(emit: Emit, clock: Clock, ended: threading.Event, period_s: float) -> None:
    while not clock.wait(ended, period_s):
        emit(Line("beat"))


def _attempt(spec: Spec, emit: Emit, runner: SandboxRunner) -> int:
    program = Program(runner, spec.sandbox, spec.source, spec.ram_mib, RunFolder(Path(spec.run_folder)),
                      spec.compile_timeout_s, spec.output_cap_bytes, ml=spec.ml)
    try:
        compiled = program.compile()
        emit(Line("compiled", ok=compiled))
        if compiled:
            for step in spec.steps:
                if spec.plan == "cases":
                    result = program.run_case(step.number, Path(step.stdin), step.time_limit_ms)
                    emit(Line("case", number=step.number, result=result))
                else:
                    result = program.run_input(step.number, Path(step.stdin), step.time_limit_ms)
                    emit(Line("input", number=step.number, result=result))
            if spec.plan == "once":
                emit(Line("ran", result=program.run_once(None, spec.timeout_s)))
        emit(Line("done"))
        return 0
    except OutOfMemory as exc:
        emit(Line("oom", text=exc.stage))
        return 0
    except (SandboxError, OSError) as exc:
        emit(Line("error", text=f"{type(exc).__name__}: {exc}"))
        return 1


def stream_emit(out: BinaryIO) -> Emit:
    """emit for a child process: each line written whole and flushed, the beat thread's and the main thread's never
    mixed."""
    lock = threading.Lock()

    def emit(line: Line) -> None:
        data = line.encode()
        with lock:
            out.write(data)
            out.flush()

    return emit


def make_runner(config: Config) -> SandboxRunner:
    """The runner of a worker that runs as a child process: DockerRunner, on the DATA_DIR and SANDBOX_IMAGE the server
    handed it (worker_env(), design 7). FakeRunner keeps its sandboxes in the server's process, where
    SANDBOX_BACKEND=fake runs the worker as a thread instead."""
    return DockerRunner(config)


def main(argv: Sequence[str] | None = None) -> int:
    to_stderr()  # the runner's warnings reach worker.txt as JSON lines, every field kept (E13-SR-4)
    args = list(sys.argv[1:] if argv is None else argv)
    emit = stream_emit(sys.stdout.buffer)
    try:
        if len(args) != 1:
            raise ValueError("usage: python -m app.e1_execution.worker <spec.json>")
        spec = Spec.decode(Path(args[0]).read_bytes())
        runner = make_runner(Config.from_env())
    except (OSError, ValueError, SandboxError) as exc:
        emit(Line("error", text=f"{type(exc).__name__}: {exc}"))
        return 1
    return run(spec, emit, runner, RealClock())


if __name__ == "__main__":
    raise SystemExit(main())
