"""DockerRunner (plan 9.3; E1-3a, D-263 to D-270): the SandboxRunner of production. Each attempt runs in one container
of the judge image, reached through the docker CLI (an argument list, never a shell, every call bounded), so the same
code serves Windows with Docker Desktop, WSL2 and Linux: the cgroup files are read inside the box, never on the host.

A box is `docker run -d` of `sleep infinity` under the job's limits (design 3), its idle processes as IDLE_USER. Every
command is `docker exec -i` as JOB_USER through PROLOGUE, which kills what the command before left, raises the
command's own oom_score_adj to 1000 (the kernel's OOM killer then takes a job process before an idle one), prints the
start marker with memory.events' oom_kill count on stderr, and runs the command under GNU time. The runner's own timer
counts from the marker, so the start of a command inside Docker is not charged to the program. One control read as
IDLE_USER after the command gives oom_kill after it (the memory verdict, never exit 137), the command's peak and whether
a job process outlived it. When an exec cannot start while its box runs (every pid taken), and when a job process
outlived its command, a helper container in the box's PID namespace kills every job process with the box paused, and
the exec is tried once more (E1-3's spike, rulings in docs/SUMMARY.md; E13-SR-1). What a program leaves in its box
(files, SysV IPC) stays well under the smallest box's memory; a box it still fills after the helper is memory_limit
(E13-SR-3). Every docker call is bounded in time and in what it prints (E13-SR-2).

Its methods may be called from any thread. A worker child process builds its own (worker.make_runner()), which never
saw start(): nothing about a box is kept between calls but the names this runner is stopping.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from app.common.clock import Clock, RealClock
from app.common.logging import log
from app.config import Config
from app.e1_execution.sandbox import CappedFile, ExecResult, SandboxError, SandboxSpec, captured

IDLE_USER: Final = "65533:65533"  # the box's own processes (docker-init, sleep) and the control reads (D-264)
JOB_USER: Final = "65534:65534"   # every job command and every kill (plan 9.3)
OUT_MIB: Final = 32  # /out and /tmp: tmpfs charged to the box's memory, nothing on the host disk (D-264, proposals)
TMP_MIB: Final = 32
# What outlives a program in its box stays well under the smallest box, 128 MiB (E13-SR-3, D-287, proposals): /out,
# /tmp and /dev/shm, at most MSG_QUEUES SysV message queues (about 1 MiB of kernel memory each at most) and SEMAPHORES
# (SEMMSL SEMMNS SEMOPM SEMMNI: 1,000 in 16 sets, under 100 KiB), 72 MiB in all; a SysV shared memory segment goes with
# its last process.
SHM_MIB: Final = 4
MSG_QUEUES: Final = 4
SEMAPHORES: Final = "250 1000 32 16"
FLOOD_BYTES: Final = 16 << 20  # read past a file's cap before a command is ended as a flood (D-149, D-265)
CHUNK_BYTES: Final = 65536
LINE_BYTES: Final = 4096       # a line the CLI prints before the start marker
NOISE_BYTES: Final = 2048      # of what the CLI says outside a command, kept for the log
CALL_BYTES: Final = 1 << 20    # of each stream of a docker call; one that prints more is ended (E13-SR-2, D-156)
# Bounds on the docker CLI, in real seconds like the launcher's joins, not timers of an attempt (D-269, proposals).
DOCKER_CALL_S: Final = 10.0  # each control call
DOCKER_RUN_S: Final = 60.0   # a box's start, and the helper's
EXEC_START_S: Final = 10.0   # from a command's exec to its start marker
EXEC_END_S: Final = 5.0      # from a kill, or from the end of the output, to the end of the command's CLI
STOP_POLL_S: Final = 0.25    # on the clock: how often a stop looks whether a job process is left (D-266)
HELPER_PIDS: Final = 8
HELPER_MEMORY_MIB: Final = 32
START: Final = "@@orch-start-5f3c@@"  # printed by PROLOGUE on stderr, with the oom_kill count
END: Final = "@@orch-end-5f3c@@"      # printed by every control script once it has run
PEAK_FILE: Final = "/tmp/.orch-peak"  # noqa: S108 (inside the box, written by GNU time as JOB_USER)
INSTANCE_LABEL: Final = "orch.instance"
LABELS: Final = frozenset({"orch.job_id", "orch.attempt_id"})  # what a SandboxSpec carries (supervisor._start)
PROLOGUE: Final = (
    "kill -9 -1 2>/dev/null; "
    f"rm -f {PEAK_FILE}; "
    "echo 1000 >/proc/self/oom_score_adj 2>/dev/null; "
    'n=-; while read -r k v; do [ "$k" = oom_kill ] && n=$v; done </sys/fs/cgroup/memory.events; '
    f"printf '%s %s\\n' {START} \"$n\" >&2; "
    f'exec /usr/bin/time -q -f %M -o {PEAK_FILE} "$@"')
_ANY_JOB: Final = "pgrep -u 65534 >/dev/null; echo $?"  # 0 while a job process runs in the box, 1 when none does
# The peak comes last: its file is the job user's, so what it holds cannot be read as the events or the status.
CONTROL: Final = (f"cat /sys/fs/cgroup/memory.events; echo --; {_ANY_JOB}; echo --; "
                  f"dd if={PEAK_FILE} iflag=nonblock,nofollow bs=64 count=1 status=none; echo; echo {END}")
JOBS_LEFT: Final = f"{_ANY_JOB}; echo {END}"
_NAME: Final = re.compile(r"job-[0-9]{1,18}-a[0-9]{1,3}")  # supervisor.Supervisor.name
_IMAGE: Final = re.compile(r"[a-z0-9][a-z0-9._/:@-]{0,254}")
_DIGITS: Final = re.compile(r"[0-9]{1,18}")
_MARKER: Final = re.compile(re.escape(START.encode()) + rb" ([0-9]{1,12}|-)")
_KIB: Final = re.compile(r"[0-9]{1,12}")
_REAL: Final = RealClock()  # the docker CLI's bounds are real seconds, whatever clock the runner's timers use (D-269)


def find_docker() -> str:
    """The docker CLI's absolute path, found once. SandboxError when it is not on PATH."""
    found = shutil.which("docker")
    if found is None:
        raise SandboxError("the docker command is not on PATH: install Docker (Docker Desktop on Windows), "
                           "then start the server from a new terminal")
    return found


def instance_of(data_dir: Path) -> str:
    """8 hex of the sha256 of DATA_DIR's resolved path: every box of a server carries it, so two servers that share
    one Docker never list, stop or remove each other's boxes (D-264)."""
    return hashlib.sha256(str(data_dir.resolve()).encode()).hexdigest()[:8]


def worker_env(config: Config) -> dict[str, str]:
    """What a worker child process is handed on top of the server's environment, so that its runner names the same
    boxes and helper image as the server's, even for a server built from a Config in code (design 7)."""
    return {"DATA_DIR": str(config.data_dir.resolve()), "SANDBOX_IMAGE": config.sandbox_image}


def _mount_source(path: Path) -> str:
    """path resolved, as --mount's source. SandboxError for a comma or a double quote, which its syntax cannot take."""
    source = str(path.resolve())
    if "," in source or '"' in source:
        raise SandboxError(f"{source} has a comma or a double quote, which docker's --mount cannot take: "
                           "move DATA_DIR to a path without them")
    return source


@dataclass(frozen=True)
class _Said:
    """What one docker CLI call ended with."""
    code: int
    out: str
    err: str

    @property
    def ran(self) -> bool:
        """A control script ran in the box: it printed END. Never read from an exit code (the spike's ruling 3)."""
        return END in self.out

    @property
    def no_such(self) -> bool:
        text = self.err.lower()
        return "no such container" in text or "no such object" in text

    def short(self) -> str:
        return " ".join((self.err or self.out).split())[:300]


@dataclass(frozen=True)
class _Ran:
    """A command that started and ended, before its control read."""
    exit_code: int
    wall_ms: int
    timed_out: bool
    flooded: bool
    oom_before: int | None  # memory.events' oom_kill as the prologue read it; None when it could not


@dataclass(frozen=True)
class _Control:
    """What the control read after a command tells."""
    oom_kill: int | None  # memory.events' count; None when no read could run, after the helper too: memory_limit
    peak_kib: int | None  # the command's peak; None when GNU time wrote none, or what is there is no number
    jobs_left: bool       # a job process outlived the command (E13-SR-1)


class _Kept:
    """What one docker call prints: stdout and stderr, each read on a thread of its own and kept up to CALL_BYTES.
    done is set once both have ended, or once either has gone past CALL_BYTES (over), which ends the call (E13-SR-2)."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("the CLI's output is not piped")
        self.out, self.err = bytearray(), bytearray()
        self.over = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._open = 2
        pipes = cast(io.BufferedReader, process.stdout), cast(io.BufferedReader, process.stderr)  # Popen's default
        self._threads = [threading.Thread(target=self._read, args=(pipe, kept), daemon=True, name="e1-docker-call")
                         for pipe, kept in ((pipes[0], self.out), (pipes[1], self.err))]
        for thread in self._threads:
            thread.start()

    def join(self, timeout_s: float) -> None:
        for thread in self._threads:
            thread.join(timeout_s)

    def _read(self, pipe: io.BufferedReader, kept: bytearray) -> None:
        try:
            while chunk := pipe.read1(CHUNK_BYTES):
                if len(kept) + len(chunk) > CALL_BYTES:
                    self.over.set()
                    self.done.set()
                    return
                kept += chunk
        except (OSError, ValueError):  # the pipe broke or was closed under the reader: as an end
            pass
        finally:
            with self._lock:
                self._open -= 1
                if self._open == 0:
                    self.done.set()


class _Sink:
    """One file a command's output goes to, or none (dropped), and the bytes offered to it; a merged stderr shares
    stdout's."""

    def __init__(self, file: CappedFile | None, cap_bytes: int) -> None:
        self._file = file
        self._most = (cap_bytes if file is not None else 0) + FLOOD_BYTES
        self._lock = threading.Lock()
        self.read = 0

    def take(self, chunk: bytes) -> bool:
        """Keep what fits; True once more than FLOOD_BYTES past the cap has come."""
        with self._lock:
            self.read += len(chunk)
            if self._file is not None and not self._file.truncated:
                self._file.write(chunk)
            return self.read > self._most


class _Streams:
    """The two readers of one command's CLI. Until the start marker, stderr is read line by line and is the CLI's own;
    stdout written before it is the CLI's too (an exec that did not start says so on stdout), so the stdout reader
    waits for the marker before it keeps anything: the marker is in stderr's pipe before the program can print. After
    a flood the reader stops until the kill, then reads on and keeps nothing (drain)."""

    def __init__(self, clock: Clock, out: _Sink, err: _Sink, process: subprocess.Popen[bytes]) -> None:
        self._clock = clock
        self._out, self._err = out, err
        self._lock = threading.Lock()
        self._open = 2
        self._noise = bytearray()
        self.marker_at: float | None = None
        self.oom_before: int | None = None
        self.started = threading.Event()  # the marker came, or stderr ended without it
        self.ended = threading.Event()    # both streams at their end
        self.flooded = threading.Event()
        self.drain = threading.Event()
        self.wake = threading.Event()     # for the watcher: an end of the output, a flood, or a failed write
        self.failed: OSError | None = None  # the first write to a file that failed: the command has no result
        if process.stderr is None or process.stdout is None:
            raise RuntimeError("the CLI's output is not piped")
        pipes = cast(io.BufferedReader, process.stderr), cast(io.BufferedReader, process.stdout)  # Popen's default
        self._threads = [threading.Thread(target=self._read_err, args=(pipes[0],), daemon=True, name="e1-exec-err"),
                         threading.Thread(target=self._read_out, args=(pipes[1],), daemon=True, name="e1-exec-out")]
        for thread in self._threads:
            thread.start()

    def said(self) -> str:
        return self._noise.decode(errors="replace")

    def join(self, timeout_s: float) -> None:
        for thread in self._threads:
            thread.join(timeout_s)

    def _read_err(self, pipe: io.BufferedReader) -> None:
        try:
            while self.marker_at is None:
                line = pipe.readline(LINE_BYTES)
                if not line:
                    return
                found = _MARKER.fullmatch(line.rstrip(b"\r\n"))
                if found is None:
                    self._note(line)
                    continue
                self.oom_before = None if found.group(1) == b"-" else int(found.group(1))
                self.marker_at = self._clock.monotonic()
                self.started.set()
            self._pump(pipe, self._err)
        except (OSError, ValueError):  # the pipe broke or was closed under the reader: as an end of the output
            pass
        finally:
            self.started.set()
            self._closed()

    def _read_out(self, pipe: io.BufferedReader) -> None:
        try:
            while chunk := pipe.read1(CHUNK_BYTES):
                if self.marker_at is None:
                    self.started.wait()
                    if self.marker_at is None:
                        self._note(chunk)  # the CLI's own words: no command ran
                        continue
                self._take(self._out, chunk)
        except (OSError, ValueError):
            pass
        finally:
            self._closed()

    def _pump(self, pipe: io.BufferedReader, sink: _Sink) -> None:
        while chunk := pipe.read1(CHUNK_BYTES):
            self._take(sink, chunk)

    def _take(self, sink: _Sink, chunk: bytes) -> None:
        if self.drain.is_set():
            return
        try:
            flood = sink.take(chunk)
        except OSError as exc:  # the server's file (a full disk), never the pipe: not an end of the output (E13-CR-2)
            with self._lock:
                self.failed = self.failed or exc
            self.wake.set()
            self.drain.wait()
            return
        if flood:
            self.flooded.set()
            self.wake.set()
            self.drain.wait()  # no more is read until the kill: the program cannot write on meanwhile

    def _note(self, data: bytes) -> None:
        with self._lock:
            self._noise += data[:NOISE_BYTES - len(self._noise)]

    def _closed(self) -> None:
        with self._lock:
            self._open -= 1
            if self._open == 0:
                self.ended.set()
        self.wake.set()


class DockerRunner:
    """The SandboxRunner on Docker (sandbox.py); one per process."""

    runs_ml = False  # python_ml runs in the ML image, from slice E1-3b on (design 9, D-268)

    def __init__(self, config: Config, clock: Clock | None = None, *, docker: Sequence[str] | None = None) -> None:
        self._clock: Clock = clock if clock is not None else RealClock()
        if not _IMAGE.fullmatch(config.sandbox_image):
            raise SandboxError(f"SANDBOX_IMAGE {config.sandbox_image!r} is no image name")
        _mount_source(config.data_dir)
        self._docker = list(docker) if docker is not None else [find_docker()]
        self._data_dir = config.data_dir.resolve()
        self._image = config.sandbox_image
        self._pids = config.pids_limit
        self._gpu_mode = config.gpu_mode
        self.instance = instance_of(config.data_dir)
        self._lock = threading.Lock()  # guards _stopping only
        self._stopping: set[str] = set()  # names whose stop() came, until their remove()

    # ---- the start ------------------------------------------------------------------------------------------------

    def check(self) -> dict[str, Any]:
        """Before the server starts on Docker (design 7): Docker answers, on cgroup version 2, the image is there and
        GPU_MODE asks for nothing this slice runs. Returns docker info, which the capacity step reads (design 13).
        SandboxError naming the fix otherwise."""
        if self._gpu_mode == "nvidia":
            raise SandboxError("GPU_MODE=nvidia needs GPU pinning, which slice E1-3b or X-7 builds: set GPU_MODE to "
                               "none or simulated")
        said = self._call(["info", "--format", "{{json .}}"], DOCKER_CALL_S)
        info = _json_object(said.out) if said.code == 0 else None
        if info is None or info.get("ServerErrors"):
            raise SandboxError(f"Docker does not answer: start Docker Desktop, or the Docker service on Linux "
                               f"({said.short()})")
        if str(info.get("CgroupVersion")) != "2":
            raise SandboxError(f"Docker runs on cgroup version {info.get('CgroupVersion')}, and the sandbox needs "
                               "cgroup version 2: Docker Desktop's WSL2 engine, or Linux with the unified hierarchy")
        said = self._call(["image", "inspect", "--format", "{{.Id}}", self._image], DOCKER_CALL_S)
        if said.code != 0:
            raise SandboxError(f"the image {self._image} is not there: build it with "
                               f"docker build -t {self._image} sandbox/")
        return info

    def start(self, spec: SandboxSpec) -> None:
        box = self._box(spec.name)
        for folder in (spec.job_dir, spec.out_dir):
            if not folder.is_dir():
                raise SandboxError(f"{spec.name}: {folder} is not a folder")
            if not folder.resolve().is_relative_to(self._data_dir):
                raise SandboxError(f"{spec.name}: {folder} is not inside DATA_DIR")
        source = _mount_source(spec.job_dir)
        millicores, ram_mib = spec.limits.cpu_millicores, spec.limits.ram_mib
        said = self._call([
            "run", "-d", "--pull", "never", "--init", "--cgroupns", "private", "--name", box, *self._labels(spec),
            "--cpus", f"{millicores / 1000:g}", "--memory", f"{ram_mib}m", "--memory-swap", f"{ram_mib}m",
            "--pids-limit", str(self._pids), "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--ulimit", "core=0", "--ulimit", f"stack={ram_mib * 1048576}",
            "--log-driver", "none", "-w", "/out", "--user", IDLE_USER,
            "--mount", f"type=bind,source={source},target=/job,readonly",
            "--tmpfs", f"/out:rw,exec,nosuid,nodev,size={OUT_MIB}m,mode=1777",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={TMP_MIB}m,mode=1777",  # noqa: S108 (the box's /tmp)
            "--shm-size", f"{SHM_MIB}m", "--sysctl", "kernel.shm_rmid_forced=1",
            "--sysctl", f"kernel.msgmni={MSG_QUEUES}", "--sysctl", f"kernel.sem={SEMAPHORES}",
            self._image, "sleep", "infinity"], DOCKER_RUN_S)
        if said.code != 0:
            raise SandboxError(f"{spec.name} did not start: {said.short()}")

    # ---- a command ------------------------------------------------------------------------------------------------

    def exec(self, name: str, argv: list[str], stdin: Path | None, stdout: Path, timeout_s: float, cap_bytes: int,
             merge_stderr: bool = False, stderr: Path | None = None) -> ExecResult:
        box = self._box(name)
        with captured(stdout, stderr, cap_bytes, merge_stderr) as (out, err):
            out_sink = _Sink(out, cap_bytes)
            err_sink = out_sink if err is out else _Sink(err, cap_bytes)
            ran = self._command(box, argv, stdin, out_sink, err_sink, timeout_s)
            if ran is None:
                self._rescue(box, name)
                ran = self._command(box, argv, stdin, out_sink, err_sink, timeout_s)
            if ran is None:
                raise SandboxError(f"{name}: the command did not start within {EXEC_START_S:g} s")
            if ran.flooded:
                log.warning("exec_flood_ended", engine="E1", sandbox=name, stdout_read=out_sink.read,
                            stderr_read=err_sink.read)
            truncated = ran.flooded or out.truncated
            err_truncated = err is not None and err is not out and err.truncated
        with self._lock:
            if name in self._stopping:
                raise SandboxError(f"{name} was stopped before the command ended")
        if ran.oom_before is None:
            raise SandboxError(f"{name}: memory.events cannot be read in the box")
        control = self._control(box, name)
        if control.jobs_left:  # none outlives its command: the next prologue is their user's (E13-SR-1, D-286)
            self._rescue(box, name)
        oom_killed = control.oom_kill is None or control.oom_kill > ran.oom_before
        # The kill of a timeout or a flood ends GNU time too: the peak file then holds the program's own number (D-343).
        peak_kib = None if ran.timed_out or ran.flooded else control.peak_kib
        return ExecResult(0 if ran.flooded else ran.exit_code, ran.wall_ms, ran.timed_out, oom_killed, truncated,
                          err_truncated, None if peak_kib is None else -(-peak_kib // 1024))

    def _command(self, box: str, argv: list[str], stdin: Path | None, out: _Sink, err: _Sink,
                 timeout_s: float) -> _Ran | None:
        """One exec of the command through PROLOGUE; None when it did not start, with nothing captured."""
        source = open(stdin, "rb") if stdin is not None else None  # OSError: the caller's, before anything runs
        try:
            process = subprocess.Popen(
                [*self._docker, "exec", "-i", "--user", JOB_USER, box, "/bin/sh", "-c", PROLOGUE, "orch", *argv],
                stdin=source if source is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
        except OSError as exc:
            raise SandboxError(f"docker cannot be run: {exc}") from exc
        finally:
            if source is not None:
                source.close()  # the CLI holds its own handle
        streams = _Streams(self._clock, out, err, process)
        try:
            ran = self._watch(box, process, streams, timeout_s)
        finally:
            _finish(process, streams)
        if ran is None:  # logged once the readers ended: why it did not start is on stdout, kept only after started
            log.warning("exec_not_started", engine="E1", sandbox=box, said=streams.said())
        return ran

    def _watch(self, box: str, process: subprocess.Popen[bytes], streams: _Streams, timeout_s: float) -> _Ran | None:
        if not streams.started.wait(EXEC_START_S) or streams.marker_at is None:
            return None
        if streams.said():
            log.warning("docker_said", engine="E1", sandbox=box, said=streams.said())
        deadline = streams.marker_at + timeout_s
        timed_out = False
        while True:
            streams.wake.clear()
            if streams.ended.is_set() or streams.flooded.is_set() or streams.failed is not None:
                break
            left = deadline - self._clock.monotonic()
            if left <= 0:
                timed_out = True
                break
            self._clock.wait(streams.wake, left)
        ended_at = self._clock.monotonic()  # the command's time ends here: the kill's time is not its (E13-CR-7)
        flooded = streams.flooded.is_set() and not streams.ended.is_set()
        if timed_out or flooded or streams.failed is not None:
            # The CLI goes first: Docker ends a box's commands one after another, and a command whose output is left
            # unread (as a flood's is, its reader waiting) never ends there, so a kill in the box would wait behind
            # it; and nothing more is read. What it ran goes on in the box until the kill (D-277, ruling 7).
            _end_cli(process)
            self._kill_jobs(box)
        streams.drain.set()
        if not streams.ended.wait(EXEC_END_S):
            raise SandboxError(f"{box}: the command's output did not end within {EXEC_END_S:g} s")
        try:
            code = process.wait(EXEC_END_S)
        except subprocess.TimeoutExpired:
            raise SandboxError(f"{box}: the docker CLI did not end within {EXEC_END_S:g} s") from None
        if streams.failed is not None:
            raise streams.failed
        return _Ran(code, round((ended_at - streams.marker_at) * 1000), timed_out, flooded or streams.flooded.is_set(),
                    streams.oom_before)

    def _control(self, box: str, name: str) -> _Control:
        """What the control read after a command tells: one exec as IDLE_USER, whom no job process can signal, and once
        more after the helper when it could not start or was not answered in time (D-285). When that one fails too,
        every job process gone, only what the program left behind can hold the box's memory: oom_kill None, which is
        memory_limit, never a failure of the server (E13-SR-3, D-287)."""
        said = self._in_box(box, IDLE_USER, CONTROL)
        if not said.ran:
            self._rescue(box, name)
            said = self._in_box(box, IDLE_USER, CONTROL)
            if not said.ran:
                log.warning("control_read_failed", engine="E1", sandbox=name, said=said.short())
                return _Control(None, None, False)
        events, _, rest = said.out.partition("\n--\n")
        status, _, rest = rest.partition("\n--\n")
        oom = next((int(value) for key, _, value in (line.partition(" ") for line in events.splitlines())
                    if key == "oom_kill" and _KIB.fullmatch(value)), None)
        if oom is None:
            raise SandboxError(f"{name}: the box's memory.events has no oom_kill")
        peak = rest.split(END, 1)[0].strip()
        return _Control(oom, int(peak) if _KIB.fullmatch(peak) else None, status.strip() != "1")

    def _kill_jobs(self, box: str) -> None:
        """SIGKILL to every job process of the box, from the helper when no exec can start there or Docker does not
        answer the kill in time (D-285)."""
        if not self._in_box(box, JOB_USER, _kill(9)).ran:
            self._rescue(box, box)

    def _in_box(self, box: str, user: str, script: str) -> _Said:
        """A kill or a control read in the box, which the box's own job processes can starve of the box's CPU (an exec
        under a fork bomb took 8.3 s at 1,000 millicores and 18 to 21 s at 250, D-285). One that Docker does not answer
        within DOCKER_CALL_S printed no END, so it is taken as not run, for the helper, as one that cannot start; a
        docker that cannot be run at all fails the rescue's first call."""
        try:
            return self._call(["exec", "--user", user, box, "/bin/sh", "-c", script], DOCKER_CALL_S)
        except SandboxError as exc:
            log.warning("exec_unanswered", engine="E1", sandbox=box, error=str(exc))
            return _Said(-1, "", str(exc))

    def _rescue(self, box: str, name: str) -> None:
        """An exec that could not start, a kill that did not run, or job processes that outlived their command
        (E13-SR-1): when the box runs, every pid is taken, or a job process kills each process of the job's user that
        starts (a loop of kill(-1), E13-CR-1), or may stop it, being its user. So the box is paused
        (its cgroup frozen: no job process runs, forks or kills) while a helper container in its PID namespace kills
        every job process, which SIGKILL still ends when frozen (cgroup v2), then unpaused, whatever the helper did.
        SandboxError when the box is not running, cannot be paused or unpaused, or the helper fails."""
        if not self._running(box):
            raise SandboxError(f"{name} is not running")
        paused = self._call(["pause", box], DOCKER_CALL_S)
        if paused.code != 0:
            raise SandboxError(f"{name} could not be paused: {paused.short()}")
        try:
            said = self._call([
                "run", "--rm", "--pull", "never", "--pid", f"container:{box}", "--user", JOB_USER, "--network", "none",
                "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit",
                str(HELPER_PIDS), "--memory", f"{HELPER_MEMORY_MIB}m", "--memory-swap", f"{HELPER_MEMORY_MIB}m",
                "--log-driver", "none", "--label", f"orch.helper={self.instance}", self._image, "/bin/sh", "-c",
                _kill(9)], DOCKER_RUN_S)
        finally:
            unpaused = self._call(["unpause", box], DOCKER_CALL_S)
        if not said.ran:
            raise SandboxError(f"{name}: the helper could not kill in the box: {said.short()}")
        if unpaused.code != 0:
            raise SandboxError(f"{name} could not be unpaused: {unpaused.short()}")
        log.warning("sandbox_rescued", engine="E1", sandbox=name)

    def _running(self, box: str) -> bool:
        said = self._call(["container", "inspect", "--format", "{{.State.Running}}", box], DOCKER_CALL_S)
        if said.code == 0:
            return said.out.strip() == "true"
        if said.no_such:
            return False
        raise SandboxError(f"{box}: docker cannot tell whether it runs: {said.short()}")

    # ---- stop and the rest ----------------------------------------------------------------------------------------

    def stop(self, name: str, grace_s: float) -> None:
        """grace_s above 0: SIGTERM to every job process, a look every STOP_POLL_S until none is left or the grace is
        over, then the box is killed; a TERM that cannot be delivered, or a look that cannot be made, goes straight to
        the kill. The grace counts from the TERM's sending: Docker may answer it late, after its 2 s wait for the
        output that a killed command's orphans hold (D-279). grace_s 0: the kill at once (the recovery's stop, D-266).
        A box already stopped or gone is fine."""
        box = self._box(name)
        with self._lock:
            self._stopping.add(name)
        try:
            self._stop(box, name, grace_s)
        except BaseException:
            with self._lock:
                self._stopping.discard(name)  # a stop that failed is not one in progress (E13-CR-8, D-157)
            raise

    def _stop(self, box: str, name: str, grace_s: float) -> None:
        deadline = self._clock.monotonic() + grace_s
        if grace_s > 0:
            try:
                if self._call(["exec", "--user", JOB_USER, box, "/bin/sh", "-c", _kill(15)], DOCKER_CALL_S).ran:
                    while (left := deadline - self._clock.monotonic()) > 0 and self._jobs_left(box):
                        self._clock.wait(threading.Event(), min(STOP_POLL_S, left))
            except SandboxError as exc:  # Docker did not answer the TERM or a look in time: the kill (E13-CR-3)
                log.warning("stop_term_failed", engine="E1", sandbox=name, error=str(exc))
        said = self._call(["kill", box], DOCKER_CALL_S)
        if said.code != 0 and not said.no_such and "is not running" not in said.err:
            raise SandboxError(f"{name} could not be killed: {said.short()}")

    def _jobs_left(self, box: str) -> bool:
        """True while a job process runs in the box; False when none does, or when it cannot be told."""
        said = self._call(["exec", "--user", IDLE_USER, box, "/bin/sh", "-c", JOBS_LEFT], DOCKER_CALL_S)
        return said.ran and said.out.split()[:1] == ["0"]

    def remove(self, name: str) -> None:
        box = self._box(name)
        said = self._call(["rm", "-f", box], DOCKER_CALL_S)
        if said.code != 0 and not said.no_such:
            raise SandboxError(f"{name} could not be removed: {said.short()}")
        with self._lock:
            self._stopping.discard(name)

    def exists(self, name: str) -> bool:
        said = self._call(["container", "inspect", "--format", "{{.State.Status}}", self._box(name)], DOCKER_CALL_S)
        if said.code == 0:
            return True
        if said.no_such:
            return False
        raise SandboxError(f"docker cannot tell whether {name} exists: {said.short()}")

    def list_sandboxes(self, job_id: int | None = None) -> list[str]:
        """This instance's boxes, stopped ones too, by label (D-264): never another server's."""
        args = ["ps", "-a", "--filter", f"label={INSTANCE_LABEL}={self.instance}"]
        if job_id is not None:
            args += ["--filter", f"label=orch.job_id={int(job_id)}"]
        said = self._call([*args, "--format", "{{.Names}}"], DOCKER_CALL_S)
        if said.code != 0:
            raise SandboxError(f"docker cannot list the boxes: {said.short()}")
        prefix = f"orch-{self.instance}-"
        return sorted(line.strip().removeprefix(prefix) for line in said.out.splitlines()
                      if line.strip().startswith(prefix))

    # ---- helpers --------------------------------------------------------------------------------------------------

    def _box(self, name: str) -> str:
        """The container of a sandbox name. ValueError for anything but a name the supervisor makes, before any call:
        no other text ever reaches the CLI as a container."""
        if not _NAME.fullmatch(name):
            raise ValueError(f"{name!r} is no sandbox name (job-<job_id>-a<attempt_no>)")
        return f"orch-{self.instance}-{name}"

    def _labels(self, spec: SandboxSpec) -> list[str]:
        if set(spec.labels) != LABELS or not all(_DIGITS.fullmatch(value) for value in spec.labels.values()):
            raise ValueError(f"{spec.name}: the labels must be {sorted(LABELS)}, each a whole number")
        labels = ["--label", f"{INSTANCE_LABEL}={self.instance}"]
        for key in sorted(spec.labels):
            labels += ["--label", f"{key}={spec.labels[key]}"]
        return labels

    def _call(self, args: list[str], timeout_s: float) -> _Said:
        """One docker call, bounded in real seconds (timeout_s, D-269) and in what it prints: each stream is kept up
        to CALL_BYTES, and a call that prints more is ended there (E13-SR-2, D-156). SandboxError for either, and for a
        docker that cannot be run."""
        try:
            process = subprocess.Popen([*self._docker, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
        except OSError as exc:
            raise SandboxError(f"docker cannot be run: {exc}") from exc
        deadline = _REAL.monotonic() + timeout_s
        kept = _Kept(process)
        try:
            if not _REAL.wait(kept.done, timeout_s):
                raise SandboxError(f"docker {args[0]} did not answer within {timeout_s:g} s")
            if kept.over.is_set():
                raise SandboxError(f"docker {args[0]} printed more than {CALL_BYTES} bytes")
            try:
                code = process.wait(max(0.0, deadline - _REAL.monotonic()))
            except subprocess.TimeoutExpired:
                raise SandboxError(f"docker {args[0]} did not answer within {timeout_s:g} s") from None
        finally:
            _end_cli(process)  # a call that failed leaves no CLI, and its readers end with the pipes
            kept.join(EXEC_END_S)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
        return _Said(code, kept.out.decode(errors="replace"), kept.err.decode(errors="replace"))


def _kill(signal: int) -> str:
    """dash's builtin kill of every job process (kill(-1) spares its caller), then END: procps' kill exits 1 even when
    it signalled (the spike's ruling 4)."""
    return f"kill -{signal} -1 2>/dev/null; echo {END}"


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value: object = json.loads(text)
    except ValueError:
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _end_cli(process: subprocess.Popen[bytes]) -> None:
    """A command's docker CLI killed on the host and waited for, when still there."""
    if process.poll() is None:
        with suppress(OSError):
            process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.wait(EXEC_END_S)


def _finish(process: subprocess.Popen[bytes], streams: _Streams) -> None:
    """Nothing of a command outlives its exec(): a paused reader reads on, a CLI still there is killed, the readers
    end with their pipes."""
    streams.drain.set()
    _end_cli(process)
    streams.join(EXEC_END_S)
    for pipe in (process.stdout, process.stderr):
        if pipe is not None:
            with suppress(OSError):
                pipe.close()
