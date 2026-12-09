"""Launchers of the worker (plan 9.4, 9.5 and 15.5): a child process, the production way, or a thread beside
FakeRunner, whose sandboxes live in the server's own process (D-152). Either way the supervisor reads what the worker
prints from one bounded Channel, each line checked by worker.parse_line(): a line of the protocol, Bad for anything
else (the worker's own error), then Eof once its output has ended.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final, Protocol

from app.common.clock import Clock
from app.common.logging import log
from app.e1_execution.sandbox import SandboxRunner
from app.e1_execution.worker import LINE_MAX_BYTES, BadLine, Line, Spec, parse_line, run

QUEUE_MAX: Final = 256  # lines held for the supervisor; past that the worker waits (back-pressure on its pipe)
# A producer that waits on a full channel looks this often, in real seconds, whether the supervisor has closed it: a
# bound on a wait for a thread, like E2's lock wait (D-195), not a timer of the attempt.
PUT_WAIT_S: Final = 0.05
_ROOT: Final = Path(__file__).resolve().parents[2]  # the repository: python -m app.e1_execution.worker runs from it


@dataclass(frozen=True)
class Bad:
    """What the worker printed that is no line of the protocol: too long, cut short, not JSON, an unknown kind."""
    reason: str


@dataclass(frozen=True)
class Eof:
    """The worker's output has ended: it is done, it was killed, or it crashed."""


Received = Line | Bad | Eof


class Channel:
    """The worker's lines on their way to the supervisor: at most QUEUE_MAX at once. arrived is set at each put (and
    by whoever needs the supervisor to look again); close() lets a producer that waits on a full channel go."""

    def __init__(self) -> None:
        self._queue: queue.Queue[Received] = queue.Queue(maxsize=QUEUE_MAX)
        self._closed = threading.Event()
        self.arrived = threading.Event()

    def put(self, item: Received) -> bool:
        """Hand item to the supervisor, waiting while the channel is full; False, item dropped, once it is closed."""
        while not self._closed.is_set():
            try:
                self._queue.put(item, timeout=PUT_WAIT_S)
            except queue.Full:
                continue
            self.arrived.set()
            return True
        return False

    def take(self) -> Received | None:
        """The oldest item, or None when there is none yet; never waits."""
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def close(self) -> None:
        """The supervisor takes nothing more."""
        self._closed.set()


class Worker(Protocol):
    channel: Channel

    def kill(self) -> None:
        """The worker prints nothing more of its own; idempotent. A child process is killed (SIGKILL)."""
        ...

    def join(self, timeout_s: float) -> bool:
        """True once the worker has ended, waiting at most timeout_s real seconds (a bound on a thread or a process,
        not a timer of the attempt)."""
        ...

    @property
    def exit_code(self) -> int | None:
        """Once it has ended, the worker's exit code: a child's, or what a thread's worker.run() returned; None while it
        runs, and for a thread that crashed."""
        ...


class Launcher(Protocol):
    def launch(self, spec: Path) -> Worker:
        """Start the worker of the attempt whose spec.json is at spec."""
        ...


class SubprocessLauncher:
    """`python -m app.e1_execution.worker <spec>` as a child process, an argument list and never a shell, started in
    the repository; a thread of its own reads its stdout, its stderr goes to worker.txt beside the spec. command
    replaces the interpreter and the module (tests run a stand-in). env, when given, is laid over the server's own
    environment for every child: main.py hands it DockerRunner's worker_env(), the DATA_DIR and SANDBOX_IMAGE the
    server runs with, so a server built from a Config in code still has its workers name its own boxes (design 7)."""

    def __init__(self, command: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> None:
        self._command = list(command) if command is not None else [sys.executable, "-m", "app.e1_execution.worker"]
        self._env = None if env is None else {**os.environ, **env}

    def launch(self, spec: Path) -> Worker:
        return _ChildWorker(self._command, spec, self._env)


class _ChildWorker:
    def __init__(self, command: Sequence[str], spec: Path, env: Mapping[str, str] | None = None) -> None:
        self.channel = Channel()
        self._spec = spec
        with open(spec.parent / "worker.txt", "xb") as errors:  # the child holds its own copy of the handle
            self._process = subprocess.Popen([*command, str(spec)], stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=errors, cwd=_ROOT, close_fds=True,
                                             env=env)
        stdout = self._process.stdout
        if stdout is None:  # stdout=PIPE always makes one
            raise RuntimeError("the worker's stdout is not a pipe")
        self._reader = threading.Thread(target=self._read, args=(stdout,), daemon=True,
                                        name=f"e1-reader-{spec.parent.parent.name}-{spec.parent.name}")
        self._reader.start()

    def _read(self, stdout: IO[bytes]) -> None:
        """Each line read with the cap: a line longer than LINE_MAX_BYTES is never held whole. After a Bad nothing more
        is read; the supervisor kills the worker."""
        try:
            while True:
                data = stdout.readline(LINE_MAX_BYTES + 1)
                if not data:
                    break
                if len(data) > LINE_MAX_BYTES or not data.endswith(b"\n"):
                    self.channel.put(Bad(f"a line of more than {LINE_MAX_BYTES} bytes, or one cut short"))
                    break
                try:
                    item: Line | Bad = parse_line(data)
                except BadLine as exc:
                    item = Bad(str(exc))
                if not self.channel.put(item) or isinstance(item, Bad):
                    break
        except OSError as exc:  # the pipe failed: as an end of the output, which E4 sees as a lost worker
            log.warning("worker_output_failed", engine="E1", spec=str(self._spec), error=str(exc))
        finally:
            self.channel.put(Eof())
            stdout.close()

    def kill(self) -> None:
        with suppress(OSError):  # it ended already
            self._process.kill()

    def join(self, timeout_s: float) -> bool:
        try:
            self._process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            return False
        self._reader.join(timeout_s)
        return not self._reader.is_alive()

    @property
    def exit_code(self) -> int | None:
        return self._process.poll()


class ThreadLauncher:
    """The worker as a thread of the server, on FakeRunner and its clock (D-152): worker.run() with each line passed
    through Line.encode() and parse_line(), as a child's are. kill() cannot stop a thread: it drops what the worker
    prints from then on, as a killed process prints nothing, and the stop of the sandbox makes the command in progress
    raise SandboxError, after which the worker ends."""

    def __init__(self, runner: SandboxRunner, clock: Clock) -> None:
        self._runner = runner
        self._clock = clock

    def launch(self, spec: Path) -> Worker:
        return _ThreadWorker(spec, self._runner, self._clock)


class _ThreadWorker:
    def __init__(self, spec: Path, runner: SandboxRunner, clock: Clock) -> None:
        self.channel = Channel()
        self._killed = threading.Event()
        self._code: int | None = None
        self._thread = threading.Thread(target=self._run, args=(spec, runner, clock), daemon=True,
                                        name=f"e1-worker-{spec.parent.parent.name}-{spec.parent.name}")
        self._thread.start()

    def _emit(self, line: Line) -> None:
        if self._killed.is_set():
            return
        try:
            item: Line | Bad = parse_line(line.encode())
        except BadLine as exc:
            item = Bad(str(exc))
        self.channel.put(item)

    def _run(self, spec: Path, runner: SandboxRunner, clock: Clock) -> None:
        try:
            self._code = run(Spec.decode(spec.read_bytes()), self._emit, runner, clock)
        except Exception:  # noqa: BLE001 (a crash: as a child's, its output ends without done; logged, since no stderr file keeps it)
            log.exception("worker_crashed", engine="E1", spec=str(spec))
        finally:
            self.channel.put(Eof())

    def kill(self) -> None:
        self._killed.set()

    def join(self, timeout_s: float) -> bool:
        self._thread.join(timeout_s)
        return not self._thread.is_alive()

    @property
    def exit_code(self) -> int | None:
        return None if self._thread.is_alive() else self._code
