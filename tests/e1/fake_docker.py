"""A stand-in for the docker CLI, for tests/e1/test_docker_runner.py: run as [sys.executable, <this file>, <state>,
*arguments]. It answers each subcommand DockerRunner uses with the texts and exit codes Docker Desktop 29 gave in
E1-3's spike (docs/SUMMARY.md), keeps each box as a folder under <state>/boxes and logs every call, one JSON list a
line, in <state>/calls.jsonl. It imports nothing from app: it finds the runner's markers in the scripts it is given.

A command run through the prologue is a script of words, each alone or with one argument:

    print TEXT, stderr TEXT, bytes N, errbytes N, slow SECONDS, sleep SECONDS, exit CODE, peak KIB, cat, oom, trap,
    ignore-term, hold, orphan (a job process left running in the box after the command, as a fork's child), marker,
    fill (the box's memory held full by what the program leaves behind: files, IPC, E13-SR-3)

Docker ends a box's commands one after another, and a command whose CLI leaves its output unread never ends there,
so a kill run in the box waits behind it until that CLI goes (E1-3a step 4, D-277). The fake keeps that: while bytes,
errbytes or slow runs, its CLI holds the box's lock "attached", which the OS lets go of when the process ends however
it ends, and a kill exec waits until no CLI holds it (read or not; the helper never waits).

Files a test may write: <state>/hang (every call hangs), <state>/info.json and <state>/info_fail (docker info),
<state>/images/<name, : as _> (an image that exists); in a box's folder: hold (no exec can start, as at pids.max, until
a helper kills), hang_exec (a command never reaches its marker), slow_kill (seconds: a kill exec signals at once and
answers that much later, as Docker does while a killed command's orphans hold its output), killer (a job process that
loops kill(-1): every exec and helper of the job's user dies before it acts, unless the box is paused, E13-CR-1),
starve (seconds: while a job process is left in the box, a kill or a control read waits that long before it acts and
answers, as the box's own job processes starve every exec into it of the box's CPU, D-285; a CLI killed meanwhile never
acts), helper_fails (the helper cannot start), full (every exec fails before its marker or its end, as when what a
program left holds the box's memory; a helper does not change that) and loud ("out N" or "err N": a kill exec prints N
bytes there before it acts, as a shell a job process attached to with ptrace could, writing loud_written after each
chunk, E13-SR-2). A control read that asks (pgrep) is told whether a job process is left. A box's folder also holds
paused (docker pause until docker unpause), status (running or exited),
labels.json, kills (one signal a line: every kill -1 and each prologue's), oom (the oom_kill count), peak (the peak
file, which each prologue removes), written (the bytes the last flood wrote, after each chunk), attached (the lock)
and jobs/ (a file per command running; a kill -9 empties it).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

CHUNK = 65536
STEP_S = 0.01
HOLD_S = 60.0  # how long a kill waits behind an attached CLI: longer than any of the runner's timeouts
OCI = ("OCI runtime exec failed: exec failed: unable to start container process: error executing setns process: "
       "exit status 1; runc init error(s): nsexec-0[13010]: unable to spawn stage-1: Resource temporarily "
       "unavailable\n")
FULL = ("OCI runtime exec failed: exec failed: unable to start container process: procReady not received (possibly "
        "OOM-killed)\n")
VALUED = frozenset({"--name", "--label", "--cpus", "--memory", "--memory-swap", "--pids-limit", "--network",
                    "--cap-drop", "--security-opt", "--ulimit", "--log-driver", "-w", "--user", "--mount", "--tmpfs",
                    "--pid", "--cgroupns", "--pull", "--filter", "--format", "--shm-size", "--sysctl"})


def say(text: str, code: int, stream: BinaryIO | None = None) -> int:
    out = stream if stream is not None else sys.stdout.buffer
    out.write(text.encode())
    out.flush()
    return code


def fail(text: str, code: int) -> int:
    return say(text, code, sys.stderr.buffer)


def parse(args: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """Each leading option with its values in order (a flag alone gets ""), and the arguments after them."""
    options: dict[str, list[str]] = {}
    at = 0
    while at < len(args) and args[at].startswith("-"):
        flag = args[at]
        if flag in VALUED:
            options.setdefault(flag, []).append(args[at + 1])
            at += 2
        else:
            options.setdefault(flag, []).append("")
            at += 1
    return options, args[at:]


def box(state: Path, name: str) -> Path:
    return state / "boxes" / name


def running(folder: Path) -> bool:
    try:
        return (folder / "status").read_text() == "running"
    except OSError:
        return False


def count(path: Path) -> int:
    try:
        return int(path.read_text() or "0")
    except OSError:
        return 0


def kills(folder: Path) -> list[str]:
    try:
        return (folder / "kills").read_text().split()
    except OSError:
        return []


def signal(folder: Path, number: str) -> None:
    with open(folder / "kills", "a") as file:
        file.write(number + "\n")


def killed(folder: Path, number: str) -> None:
    """kill -<number> -1 in the box: every command sees it; after a 9 none is left, its CLI there or gone."""
    signal(folder, number)
    if number == "9":
        shutil.rmtree(folder / "jobs", ignore_errors=True)


if sys.platform == "win32":
    import msvcrt

    def _lock(file: BinaryIO) -> bool:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(file: BinaryIO) -> None:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(file: BinaryIO) -> bool:
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(file: BinaryIO) -> None:
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)


@contextmanager
def attached(folder: Path) -> Iterator[None]:
    """This CLI holds the box's lock while its command floods or is slow; a kill in the box waits for it."""
    with open(folder / "attached", "ab") as file:
        while not _lock(file):
            time.sleep(STEP_S)
        try:
            yield
        finally:
            _unlock(file)


def detached(folder: Path) -> bool:
    """No CLI of the box holds its lock: none is still there with its command flooding or slow."""
    with open(folder / "attached", "ab") as file:
        if not _lock(file):
            return False
        _unlock(file)
        return True


def end_of(script: str) -> str:
    found = re.search(r"(@@orch-end[^\s'\"]*)", script)
    return found.group(1) if found else "@@no-end@@"


def kill_signal(script: str) -> str:
    found = re.search(r"kill -(\d+) -1", script)
    return found.group(1) if found else "?"


def jobs_left(folder: Path) -> bool:
    jobs = folder / "jobs"
    return jobs.exists() and any(jobs.iterdir())


def starved(folder: Path) -> None:
    """While a job process is left in the box, the box's CPU is theirs: an exec into it waits before it acts."""
    if (folder / "starve").exists() and jobs_left(folder):
        time.sleep(float((folder / "starve").read_text()))


def loud(folder: Path) -> None:
    """A kill exec's shell made to print first, without end for the runner: in chunks, loud_written after each."""
    if not (folder / "loud").exists():
        return
    where, size = (folder / "loud").read_text().split()
    stream, left, written = (sys.stdout.buffer if where == "out" else sys.stderr.buffer), int(size), 0
    while left > 0:
        chunk = min(CHUNK, left)
        stream.write(b"y" * chunk)
        stream.flush()
        left, written = left - chunk, written + chunk
        (folder / "loud_written").write_text(str(written))


def killed_at_once(folder: Path, user: str) -> bool:
    """A process of the job's user that starts while a killer runs unfrozen in the box dies before it acts."""
    return user == "65534:65534" and (folder / "killer").exists() and not (folder / "paused").exists()


def run(state: Path, args: list[str]) -> int:
    options, rest = parse(args)
    if "--pid" in options:  # the helper: kill -1 in the box's PID namespace, every pid there free again
        target = box(state, options["--pid"][0].removeprefix("container:"))
        if not running(target):
            return fail("docker: Error response from daemon: cannot join PID of a non running container\n", 125)
        if (target / "helper_fails").exists() or killed_at_once(target, options["--user"][0]):
            return fail("docker: Error response from daemon: bind-mount /proc/64971/ns/net -> "
                        "/var/run/docker/netns/22836b2cd2b6: no such file or directory\n", 125)
        (target / "hold").unlink(missing_ok=True)
        (target / "killer").unlink(missing_ok=True)
        killed(target, kill_signal(rest[-1]))
        return say(end_of(rest[-1]) + "\n", 0)
    name, image = options["--name"][0], rest[0]
    folder = box(state, name)
    if folder.exists():
        return fail(f'docker: Error response from daemon: Conflict. The container name "/{name}" is already in use by '
                    'container "0123abcd". You have to remove (or rename) that container to be able to reuse that '
                    "name.\n", 125)
    if not (state / "images" / image.replace(":", "_")).exists():
        return fail(f"docker: Error response from daemon: No such image: {image}\n", 125)
    folder.mkdir(parents=True)
    labels = dict(label.split("=", 1) for label in options.get("--label", []))
    (folder / "labels.json").write_text(json.dumps(labels))
    (folder / "status").write_text("running")
    return say("0123abcd" * 8 + "\n", 0)


def exec_(state: Path, args: list[str]) -> int:
    options, rest = parse(args)
    name, command = rest[0], rest[1:]
    folder = box(state, name)
    if not folder.exists():
        return fail(f"Error response from daemon: No such container: {name}\n", 1)
    if not running(folder):
        return fail("Error response from daemon: container 0123abcd is not running\n", 1)
    if (folder / "paused").exists():
        return fail("Error response from daemon: Container 0123abcd is paused, unpause the container first\n", 1)
    if (folder / "full").exists():
        return say(FULL, 128)
    if (folder / "hold").exists():
        return say(OCI, 128)
    if killed_at_once(folder, options["--user"][0]):
        return 137  # killed before its marker or its end marker: nothing said
    script = command[2]
    if "@@orch-start" in script:
        return prologue(folder, script, command[4:])
    if "memory.events" in script or script.startswith("kill"):
        starved(folder)
    if "memory.events" in script:
        peak = (folder / "peak").read_text() if (folder / "peak").exists() else ""
        oom = count(folder / "oom")
        left = f"{0 if jobs_left(folder) else 1}\n--\n" if "pgrep" in script else ""  # pgrep's exit status
        return say(f"low 0\nhigh 0\nmax 0\noom {oom}\noom_kill {oom}\noom_group_kill 0\n--\n{left}{peak}\n"
                   f"{end_of(script)}\n", 0)
    if script.startswith("kill"):
        until = time.monotonic() + HOLD_S
        while not detached(folder) and time.monotonic() < until:
            time.sleep(STEP_S)
        loud(folder)
        killed(folder, kill_signal(script))
        if (folder / "slow_kill").exists():  # signalled at once, answered late (D-279)
            time.sleep(float((folder / "slow_kill").read_text()))
        return say(end_of(script) + "\n", 0)
    if "pgrep" in script:
        return say(f"{0 if jobs_left(folder) else 1}\n{end_of(script)}\n", 0)
    return fail(f"fake docker: no script {script!r}\n", 2)


def prologue(folder: Path, script: str, argv: list[str]) -> int:
    if (folder / "hang_exec").exists():
        time.sleep(3600)
    found = re.search(r"(@@orch-start[^\s'\"]*)", script)
    marker = found.group(1) if found else "@@no-marker@@"
    signal(folder, "9")  # kill -9 -1: the leftovers of the command before
    (folder / "peak").unlink(missing_ok=True)
    err = sys.stderr.buffer
    err.write(f"{marker} {count(folder / 'oom')}\n".encode())
    err.flush()
    jobs = folder / "jobs"
    jobs.mkdir(exist_ok=True)
    me = jobs / str(os.getpid())
    me.write_text("")
    try:
        return program(folder, argv, marker, len(kills(folder)))
    finally:
        me.unlink(missing_ok=True)


def program(folder: Path, argv: list[str], marker: str, base: int) -> int:
    out, err = sys.stdout.buffer, sys.stderr.buffer
    words = list(argv)
    trap = ignore = False

    def ended() -> int | None:
        """The code of a command something outside ended: a kill of the box, kill -9 -1, or kill -15 -1 unless it is
        ignored (GNU time dies of either, so the CLI says 128 + the signal)."""
        signals = kills(folder)[base:]
        if not running(folder) or "9" in signals:
            return 137
        if "15" in signals and not ignore:
            if trap:
                err.write(b"got-term\n")
                err.flush()
            return 143
        return None

    while words:
        word = words.pop(0)
        if word == "print":
            out.write(words.pop(0).encode() + b"\n")
            out.flush()
        elif word == "stderr":
            err.write(words.pop(0).encode() + b"\n")
            err.flush()
        elif word in ("bytes", "errbytes"):
            stream, left, written = (out if word == "bytes" else err), int(words.pop(0)), 0
            with attached(folder):
                while left > 0:
                    code = ended()
                    if code is not None:
                        return code
                    size = min(CHUNK, left)
                    stream.write(b"x" * size)
                    stream.flush()
                    left, written = left - size, written + size
                    (folder / "written").write_text(str(written))  # after each chunk: a CLI killed runs no finally
        elif word == "slow":
            until = time.monotonic() + float(words.pop(0))
            with attached(folder):
                while time.monotonic() < until:
                    code = ended()
                    if code is not None:
                        return code
                    time.sleep(STEP_S)
        elif word == "sleep":
            until = time.monotonic() + float(words.pop(0))
            while time.monotonic() < until:
                code = ended()
                if code is not None:
                    return code
                time.sleep(STEP_S)
        elif word == "exit":
            return int(words.pop(0))
        elif word == "cat":
            out.write(sys.stdin.buffer.read())
            out.flush()
        elif word == "oom":
            (folder / "oom").write_text(str(count(folder / "oom") + 1))
            return 137
        elif word == "peak":
            (folder / "peak").write_text(words.pop(0))
        elif word == "trap":
            trap = True
        elif word == "ignore-term":
            ignore = True
        elif word == "hold":
            (folder / "hold").write_text("")
        elif word == "orphan":
            (folder / "jobs" / "orphan").write_text("")  # outlives the command, until a kill -9 empties jobs/
        elif word == "fill":
            (folder / "full").write_text("")
        elif word == "marker":
            err.write(f"{marker} 0\n".encode())
            err.flush()
        else:
            return fail(f"fake docker: no word {word!r}\n", 2)
    return 0


def kill(state: Path, args: list[str]) -> int:
    name = args[-1]
    folder = box(state, name)
    if not folder.exists():
        return fail(f"Error response from daemon: cannot kill container: {name}: No such container: {name}\n", 1)
    if not running(folder):
        return fail(f"Error response from daemon: cannot kill container: {name}: container 0123abcd is not running\n", 1)
    (folder / "status").write_text("exited")  # a paused box too: Docker resumes it for the SIGKILL
    (folder / "paused").unlink(missing_ok=True)
    return say(name + "\n", 0)


def pause(state: Path, args: list[str]) -> int:
    name = args[-1]
    folder = box(state, name)
    if not folder.exists():
        return fail(f"Error response from daemon: No such container: {name}\n", 1)
    if not running(folder):
        return fail(f"Error response from daemon: container {name} is not running\n", 1)
    if (folder / "paused").exists():
        return fail(f"Error response from daemon: container {name} is already paused\n", 1)
    (folder / "paused").write_text("")
    return say(name + "\n", 0)


def unpause(state: Path, args: list[str]) -> int:
    name = args[-1]
    folder = box(state, name)
    if not folder.exists():
        return fail(f"Error response from daemon: No such container: {name}\n", 1)
    if not (folder / "paused").exists():
        return fail(f"Error response from daemon: container {name} is not paused\n", 1)
    (folder / "paused").unlink()
    return say(name + "\n", 0)


def rm(state: Path, args: list[str]) -> int:
    folder = box(state, args[-1])
    for _ in range(100):  # a command's process may hold a file of the box for a moment on Windows
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            break
        time.sleep(STEP_S)
    return say(args[-1] + "\n", 0)


def container(state: Path, args: list[str]) -> int:
    options, rest = parse(args[1:])  # container inspect --format X <name>
    name = rest[0]
    folder = box(state, name)
    if not folder.exists():
        return fail(f"Error response from daemon: No such container: {name}\n", 1)
    if "Running" in options["--format"][0]:
        return say(f"{'true' if running(folder) else 'false'}\n", 0)
    return say(f"{'running' if running(folder) else 'exited'}\n", 0)


def ps(state: Path, args: list[str]) -> int:
    options, _ = parse(args)
    wanted = [tuple(entry.removeprefix("label=").split("=", 1)) for entry in options.get("--filter", [])]
    names = []
    boxes = state / "boxes"
    for folder in sorted(boxes.iterdir()) if boxes.exists() else []:
        try:
            labels = json.loads((folder / "labels.json").read_text())
        except OSError:
            continue  # removed meanwhile
        if all(labels.get(key) == value for key, value in wanted):
            names.append(folder.name)
    return say("".join(f"{name}\n" for name in names), 0)


def info(state: Path, args: list[str]) -> int:
    if (state / "info_fail").exists():
        return fail("Cannot connect to the Docker daemon at npipe:////./pipe/dockerDesktopLinuxEngine. Is the docker "
                    "daemon running?\n", 1)
    return say((state / "info.json").read_text() + "\n", 0)


def image(state: Path, args: list[str]) -> int:
    name = args[-1]
    if (state / "images" / name.replace(":", "_")).exists():
        return say("sha256:" + "ab" * 32 + "\n", 0)
    return fail(f"Error response from daemon: No such image: {name}\n", 1)


def main(argv: list[str]) -> int:
    state, args = Path(argv[0]), argv[1:]
    with open(state / "calls.jsonl", "a", encoding="utf-8") as calls:
        calls.write(json.dumps(args) + "\n")
    if (state / "hang").exists():
        time.sleep(3600)
    commands = {"run": run, "exec": exec_, "kill": kill, "rm": rm, "container": container, "ps": ps, "info": info,
                "image": image, "pause": pause, "unpause": unpause}
    command = commands.get(args[0])
    if command is None:
        return fail(f"fake docker: no command {args[0]!r}\n", 2)
    return command(state, args[1:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
