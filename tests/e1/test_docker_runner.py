"""DockerRunner on the fake CLI (tests/e1/fake_docker.py), no Docker (E1-3a step 3, design 2 to 10). Real containers:
the docker-marked files of tests/e1."""
from __future__ import annotations

import errno
import hashlib
import itertools
import json
import shutil
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.common.clock import FakeClock, RealClock
from app.common.types import Limits
from app.config import Config
from app.e1_execution import docker_runner
from app.e1_execution.docker_runner import FLOOD_BYTES, PROLOGUE, START, DockerRunner, instance_of, worker_env
from app.e1_execution.sandbox import CappedFile, ExecResult, SandboxError, SandboxSpec
from app.e1_execution.supervisor import SAVE_RETRY_S
from app.e4_monitoring.recovery import GRACE_S

FAKE = Path(__file__).with_name("fake_docker.py")
NAME = "job-1042-a1"
INFO = {"NCPU": 8, "MemTotal": 8329531392, "CgroupVersion": "2", "OSType": "linux", "ServerVersion": "29.9.3"}
_numbers = itertools.count()


@pytest.fixture
def state(tmp_path: Path) -> Path:
    folder = tmp_path / "fake"
    (folder / "images").mkdir(parents=True)
    (folder / "images" / "judge-c_1").write_text("")
    (folder / "info.json").write_text(json.dumps(INFO))
    return folder


def runner_for(tmp_path: Path, state: Path, clock: Any = None, data: str = "data", **settings: Any) -> DockerRunner:
    data_dir = tmp_path / data
    data_dir.mkdir(exist_ok=True)
    return DockerRunner(Config(data_dir=data_dir, **settings), clock if clock is not None else RealClock(),
                        docker=[sys.executable, str(FAKE), str(state)])


@pytest.fixture
def docker(tmp_path: Path, state: Path) -> DockerRunner:
    return runner_for(tmp_path, state)


def calls(state: Path) -> list[list[str]]:
    path = state / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def spec(tmp_path: Path, name: str = NAME, job_id: int = 1042, ram_mib: int = 512, millicores: int = 1000,
         data: str = "data") -> SandboxSpec:
    job, out = tmp_path / data / "payloads" / name, tmp_path / data / "runs" / name
    job.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    return SandboxSpec(name, Limits(millicores, ram_mib, None, 5), job, out,
                       {"orch.job_id": str(job_id), "orch.attempt_id": "77"})


def container(runner: DockerRunner, name: str = NAME) -> str:
    return f"orch-{runner.instance}-{name}"


def box(state: Path, runner: DockerRunner, name: str = NAME) -> Path:
    return state / "boxes" / container(runner, name)


def run(runner: DockerRunner, tmp_path: Path, *words: str, stdin: Path | None = None, timeout_s: float = 10.0,
        cap: int = 65536, merge: bool = False, err: bool = False) -> tuple[ExecResult, Path, Path | None]:
    n = next(_numbers)
    out, errors = tmp_path / f"out{n}.txt", (tmp_path / f"err{n}.txt" if err else None)
    return runner.exec(NAME, list(words), stdin, out, timeout_s, cap, merge, errors), out, errors


def wait_until(condition: Callable[[], bool], timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.01)


def started(state: Path, runner: DockerRunner) -> Callable[[], bool]:
    jobs = box(state, runner) / "jobs"
    return lambda: jobs.exists() and any(jobs.iterdir())


# ---- naming, the instance, the box's flags -----------------------------------------------------------------------

def test_the_instance_is_8_hex_of_the_resolved_data_dir(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert instance_of(data) == hashlib.sha256(str(data.resolve()).encode()).hexdigest()[:8]
    assert instance_of(data) != instance_of(tmp_path / "other")


def test_start_runs_one_box_with_every_flag_of_design_3(docker: DockerRunner, state: Path, tmp_path: Path) -> None:
    given = spec(tmp_path, ram_mib=512, millicores=1500)
    docker.start(given)
    (call,) = calls(state)
    pairs = set(zip(call, call[1:], strict=False))
    for pair in [("--pull", "never"), ("--cgroupns", "private"), ("--name", container(docker)), ("--cpus", "1.5"),
                 ("--memory", "512m"), ("--memory-swap", "512m"), ("--pids-limit", "64"), ("--network", "none"),
                 ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"), ("--ulimit", "core=0"),
                 ("--ulimit", f"stack={512 * 1048576}"), ("--log-driver", "none"), ("-w", "/out"),
                 ("--user", "65533:65533"),
                 ("--mount", f"type=bind,source={given.job_dir.resolve()},target=/job,readonly"),
                 ("--tmpfs", "/out:rw,exec,nosuid,nodev,size=32m,mode=1777"),
                 ("--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777"),  # noqa: S108 (the box's /tmp)
                 ("--shm-size", "4m"), ("--sysctl", "kernel.shm_rmid_forced=1"), ("--sysctl", "kernel.msgmni=4"),
                 ("--sysctl", "kernel.sem=250 1000 32 16"),  # E13-SR-3 (D-287)
                 ("--label", f"orch.instance={docker.instance}"), ("--label", "orch.job_id=1042"),
                 ("--label", "orch.attempt_id=77")]:
        assert pair in pairs, pair
    assert call[:2] == ["run", "-d"] and "--init" in call and "--read-only" in call
    assert call[-3:] == ["judge-c:1", "sleep", "infinity"]


def test_start_refuses_a_name_in_use_and_a_missing_image(docker: DockerRunner, state: Path, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    with pytest.raises(SandboxError, match="already in use"):
        docker.start(spec(tmp_path))
    other = runner_for(tmp_path, state, data="other", sandbox_image="judge-none:9")
    with pytest.raises(SandboxError, match="No such image"):
        other.start(spec(tmp_path, data="other"))


def test_start_refuses_a_missing_folder_before_any_call(docker: DockerRunner, state: Path, tmp_path: Path) -> None:
    given = spec(tmp_path)
    shutil.rmtree(given.out_dir)
    with pytest.raises(SandboxError, match="is not a folder"):
        docker.start(given)
    assert calls(state) == []


def test_start_refuses_a_folder_outside_data_dir_before_any_call(docker: DockerRunner, state: Path,
                                                                 tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="not inside DATA_DIR"):
        docker.start(spec(tmp_path, data="elsewhere"))
    assert calls(state) == []


@pytest.mark.parametrize("bad", ["a,b", 'a"b'])
def test_a_data_dir_with_a_comma_or_a_double_quote_is_refused(tmp_path: Path, state: Path, bad: str) -> None:
    with pytest.raises(SandboxError, match="comma or a double quote"):
        DockerRunner(Config(data_dir=tmp_path / bad), RealClock(), docker=[sys.executable, str(FAKE), str(state)])


@pytest.mark.parametrize("bad", ["--privileged", "job-1", "job-1-a1 x", "../job-1-a1", "job-1-a1\n", ""])
def test_a_name_that_is_no_sandbox_name_is_refused_before_any_call(docker: DockerRunner, state: Path,
                                                                    bad: str) -> None:
    with pytest.raises(ValueError, match="sandbox name"):
        docker.exists(bad)
    assert calls(state) == []


def test_no_docker_on_the_path_is_sandbox_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SandboxError, match="docker"):
        DockerRunner(Config(data_dir=tmp_path))


def test_worker_env_hands_the_child_the_servers_data_dir_and_image(tmp_path: Path) -> None:
    env = worker_env(Config(data_dir=tmp_path / "d", sandbox_image="judge-c:9"))
    assert env == {"DATA_DIR": str((tmp_path / "d").resolve()), "SANDBOX_IMAGE": "judge-c:9"}


# ---- exec ----------------------------------------------------------------------------------------------------------

def test_a_command_runs_through_the_prologue_as_the_job_user(docker: DockerRunner, state: Path,
                                                             tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    result, out, _ = run(docker, tmp_path, "print", 'it "ran" here')
    command = calls(state)[1]
    assert command == ["exec", "-i", "--user", "65534:65534", container(docker), "/bin/sh", "-c", PROLOGUE, "orch",
                       "print", 'it "ran" here']
    assert out.read_bytes() == b'it "ran" here\n'
    assert (result.exit_code, result.timed_out, result.oom_killed, result.output_truncated) == (0, False, False, False)


def test_a_command_costs_two_docker_calls_the_second_as_the_idle_user(docker: DockerRunner, state: Path,
                                                                       tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    before = len(calls(state))
    run(docker, tmp_path, "print", "x")
    made = calls(state)[before:]
    assert [call[0] for call in made] == ["exec", "exec"]
    assert made[1][:4] == ["exec", "--user", "65533:65533", container(docker)]


def test_stdout_and_stderr_are_kept_apart_merged_or_dropped(docker: DockerRunner, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    words = ("print", "to-out", "stderr", "to-err")
    _, out, err = run(docker, tmp_path, *words, err=True)
    assert err is not None and (out.read_bytes(), err.read_bytes()) == (b"to-out\n", b"to-err\n")
    _, out, _ = run(docker, tmp_path, *words, merge=True)
    assert sorted(out.read_bytes().splitlines()) == [b"to-err", b"to-out"]
    _, out, _ = run(docker, tmp_path, *words)
    assert out.read_bytes() == b"to-out\n"


def test_merge_with_a_stderr_file_is_value_error_before_any_call(docker: DockerRunner, state: Path,
                                                                 tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    before = len(calls(state))
    with pytest.raises(ValueError, match="merge_stderr"):
        docker.exec(NAME, ["print", "x"], None, tmp_path / "o.txt", 10.0, 100, True, tmp_path / "e.txt")
    assert len(calls(state)) == before and not (tmp_path / "o.txt").exists()


def test_stdin_comes_from_its_file_none_is_empty_and_a_missing_one_is_oserror(docker: DockerRunner,
                                                                               tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    given = tmp_path / "in.txt"
    given.write_bytes(b"alpha\nbeta\n")
    _, out, _ = run(docker, tmp_path, "cat", stdin=given)
    assert out.read_bytes() == b"alpha\nbeta\n"
    _, out, _ = run(docker, tmp_path, "cat")
    assert out.read_bytes() == b""
    with pytest.raises(FileNotFoundError):
        run(docker, tmp_path, "cat", stdin=tmp_path / "missing.in")


def test_the_marker_is_never_captured_but_a_program_that_prints_it_is_shown(docker: DockerRunner,
                                                                             tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    _, _, err = run(docker, tmp_path, "marker", err=True)
    assert err is not None and err.read_bytes() == f"{START} 0\n".encode()  # the program's own line, once


@pytest.mark.parametrize("code", [1, 124, 125, 126, 127, 137])
def test_an_exit_code_after_the_marker_is_the_programs_and_no_verdict_of_its_own(docker: DockerRunner,
                                                                                 tmp_path: Path, code: int) -> None:
    docker.start(spec(tmp_path))
    result, _, _ = run(docker, tmp_path, "exit", str(code))
    assert (result.exit_code, result.timed_out, result.oom_killed) == (code, False, False)


def test_the_runners_timer_ends_a_command_as_timed_out(tmp_path: Path, state: Path, clock: FakeClock,
                                                      advancing: Callable[..., Any]) -> None:
    docker = runner_for(tmp_path, state, clock)
    docker.start(spec(tmp_path))
    result, out, _ = advancing(lambda: run(docker, tmp_path, "print", "early", "sleep", "30", timeout_s=1.0), 1.0)
    assert result.timed_out and not result.oom_killed and result.wall_ms == 1000
    assert out.read_bytes() == b"early\n"
    kills = [call for call in calls(state) if call[:2] == ["exec", "--user"] and "kill -9 -1" in call[-1]]
    assert len(kills) == 1 and kills[0][2] == "65534:65534"


def test_a_flood_ends_as_exit_0_truncated_after_a_bounded_read(docker: DockerRunner, state: Path,
                                                              tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    result, out, _ = run(docker, tmp_path, "bytes", str(64 << 20), cap=65536)
    assert (result.exit_code, result.output_truncated, result.timed_out) == (0, True, False)
    assert out.stat().st_size == 65536
    assert int((box(state, docker) / "written").read_text()) <= 65536 + FLOOD_BYTES + (1 << 20)


def test_a_flood_on_a_dropped_stderr_ends_the_same_way(docker: DockerRunner, state: Path, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    result, out, _ = run(docker, tmp_path, "print", "fine", "errbytes", str(64 << 20))
    assert (result.exit_code, result.output_truncated) == (0, True)
    assert out.read_bytes() == b"fine\n"
    assert int((box(state, docker) / "written").read_text()) <= FLOOD_BYTES + (1 << 20)


def test_an_output_file_that_cannot_be_written_ends_the_command_and_is_its_error(
        docker: DockerRunner, state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """E13-CR-2: a write the server cannot make (a full disk) is no result. The readers swallowed it, so a short output
    came back as the whole one, and a program still writing waited for its timeout; exec() raises it, as FakeRunner's
    does, once the command is ended."""
    docker.start(spec(tmp_path))

    def full(self: CappedFile, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(CappedFile, "write", full)
    with pytest.raises(OSError, match="No space left"):
        run(docker, tmp_path, "print", "x")
    before, began = len(calls(state)), time.monotonic()
    with pytest.raises(OSError, match="No space left"):
        run(docker, tmp_path, "bytes", str(4 << 20), timeout_s=30.0)
    assert time.monotonic() - began < 10  # ended at the error, not at its timeout
    assert any(call[0] == "exec" and "kill -9 -1" in call[-1] for call in calls(state)[before:])


def test_at_a_timeout_the_commands_cli_ends_before_the_kill_in_its_box(docker: DockerRunner, state: Path,
                                                                       tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker holds a kill in a box behind a command whose output is unread (D-277), so the CLI goes first at a
    timeout as at a flood; the fake holds the kill while the slow command's CLI is still there."""
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 3.0)
    docker.start(spec(tmp_path))
    result, _, _ = run(docker, tmp_path, "slow", "30", timeout_s=0.5)
    assert result.timed_out
    assert not started(state, docker)()  # the kill left no command running


def test_the_memory_verdict_is_oom_kill_rising_never_exit_137(docker: DockerRunner, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    result, _, _ = run(docker, tmp_path, "oom")
    assert (result.exit_code, result.oom_killed) == (137, True)
    result, _, _ = run(docker, tmp_path, "exit", "137")
    assert (result.exit_code, result.oom_killed) == (137, False)


def test_the_peak_is_the_commands_own_in_whole_mib(docker: DockerRunner, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    assert run(docker, tmp_path, "peak", "70416")[0].peak_ram_mib == 69
    assert run(docker, tmp_path, "print", "x")[0].peak_ram_mib is None  # the prologue removed the last one
    assert run(docker, tmp_path, "peak", "junk")[0].peak_ram_mib is None


@pytest.mark.parametrize("ending", [("bytes", str(64 << 20)), ("errbytes", str(64 << 20)), ("sleep", "30")])
def test_a_command_the_runner_killed_has_no_measured_peak(docker: DockerRunner, tmp_path: Path,
                                                          ending: tuple[str, str]) -> None:
    """D-342: the kill of a flood or of a timeout ends GNU time as well, so what the peak file holds then is what the
    program wrote there itself. Catches a flood's forged number stored as measured."""
    docker.start(spec(tmp_path))
    result, _, _ = run(docker, tmp_path, "peak", "70416", *ending, timeout_s=1.0 if ending[0] == "sleep" else 30.0)
    assert (result.output_truncated, result.timed_out) == (ending[0] != "sleep", ending[0] == "sleep")
    assert result.peak_ram_mib is None
    assert run(docker, tmp_path, "peak", "70416")[0].peak_ram_mib == 69  # the next command is measured again


def test_at_pids_max_a_helper_kills_and_the_command_runs_once_more(docker: DockerRunner, state: Path,
                                                                   tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    (box(state, docker) / "hold").write_text("")
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "print", "ran")
    assert out.read_bytes() == b"ran\n"  # the CLI's OCI text on its stdout was never captured
    made = calls(state)[before:]
    assert [call[0] for call in made] == ["exec", "container", "pause", "run", "unpause", "exec", "exec"]
    assert made[2][-1] == made[4][-1] == container(docker)
    helper = made[3]
    pairs = set(zip(helper, helper[1:], strict=False))
    for pair in [("--pid", f"container:{container(docker)}"), ("--user", "65534:65534"), ("--network", "none"),
                 ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"), ("--pids-limit", "8"),
                 ("--memory", "32m"), ("--memory-swap", "32m"), ("--pull", "never")]:
        assert pair in pairs, pair
    assert "--rm" in helper and "--read-only" in helper
    assert helper[-4:-1] == ["judge-c:1", "/bin/sh", "-c"] and "kill -9 -1" in helper[-1]
    assert result.exit_code == 0


def test_a_program_that_takes_every_pid_still_gets_its_control_read(docker: DockerRunner, state: Path,
                                                                    tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "hold", "print", "done")
    assert (result.exit_code, out.read_bytes()) == (0, b"done\n")
    assert [call[0] for call in calls(state)[before:]] == ["exec", "exec", "container", "pause", "run", "unpause",
                                                           "exec"]


def test_a_command_that_never_starts_is_sandbox_error_after_one_rescue(docker: DockerRunner, state: Path,
                                                                      tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_runner, "EXEC_START_S", 0.5)
    docker.start(spec(tmp_path))
    (box(state, docker) / "hang_exec").write_text("")
    before = len(calls(state))
    with pytest.raises(SandboxError, match="did not start"):
        run(docker, tmp_path, "print", "never")
    assert [call[0] for call in calls(state)[before:]] == ["exec", "container", "pause", "run", "unpause", "exec"]


def test_a_killer_in_the_box_is_frozen_while_the_helper_kills_it(docker: DockerRunner, state: Path,
                                                                 tmp_path: Path) -> None:
    """E13-CR-1: a job process that loops kill(-1) kills every exec and helper of the job's user before it acts; the
    rescue pauses the box, so the helper kills it, then unpauses the box, and the command runs."""
    docker.start(spec(tmp_path))
    (box(state, docker) / "killer").write_text("")
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "print", "ran")
    assert (result.exit_code, out.read_bytes()) == (0, b"ran\n")
    assert [call[0] for call in calls(state)[before:]] == ["exec", "container", "pause", "run", "unpause", "exec",
                                                           "exec"]
    assert not (box(state, docker) / "paused").exists()


def test_the_box_is_unpaused_when_the_helper_fails(docker: DockerRunner, state: Path, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    folder = box(state, docker)
    (folder / "hold").write_text("")
    (folder / "helper_fails").write_text("")
    with pytest.raises(SandboxError, match="the helper could not kill"):
        run(docker, tmp_path, "print", "never")
    assert calls(state)[-1][0] == "unpause"
    assert not (folder / "paused").exists()


RESCUED = ["exec", "exec", "container", "pause", "run", "unpause", "exec"]  # the command, the late call, the rescue, the read


def test_a_kill_that_docker_does_not_answer_in_time_goes_to_the_helper(docker: DockerRunner, state: Path,
                                                                       tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """D-285, found by the docker suite at review 1's close: a fork bomb starves every exec into its box of the box's
    CPU (8.3 s at 1,000 millicores, 18 to 21 s at 250, measured), so the kill at its timeout can pass DOCKER_CALL_S; it
    raised SandboxError, and the case was a sandbox error instead of TLE. A kill that Docker does not answer in time
    printed no END: like one that cannot start, it goes to the helper (ruling 3, D-278), which kills every job process."""
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 0.5)
    docker.start(spec(tmp_path))
    (box(state, docker) / "starve").write_text("2")
    before = len(calls(state))
    result, _, _ = run(docker, tmp_path, "sleep", "30", timeout_s=0.5)
    assert result.timed_out
    assert [call[0] for call in calls(state)[before:]] == RESCUED
    assert not list((box(state, docker) / "jobs").glob("*")) and not (box(state, docker) / "paused").exists()


def test_a_control_read_that_docker_does_not_answer_in_time_goes_to_the_helper(docker: DockerRunner, state: Path,
                                                                               tmp_path: Path,
                                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """D-285: job processes a program leaves running after its end (a fork's children) starve the control read the
    same way; it raised SandboxError, and the case was a sandbox error. It goes to the helper, which ends them, and the
    read is made again."""
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 0.5)
    docker.start(spec(tmp_path))
    (box(state, docker) / "starve").write_text("2")
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "orphan", "print", "done")
    assert (result.exit_code, out.read_bytes()) == (0, b"done\n")
    assert [call[0] for call in calls(state)[before:]] == RESCUED
    assert not list((box(state, docker) / "jobs").glob("*")) and not (box(state, docker) / "paused").exists()


def test_a_job_process_left_after_its_command_is_killed_with_the_box_paused(docker: DockerRunner, state: Path,
                                                                           tmp_path: Path) -> None:
    """E13-SR-1 (D-286): a command that ended by itself was followed by no kill, so a job process it left ran on until
    the next prologue, its own user's, which it could stop before the kill. The control read, as the idle user, tells
    that one is left, and the helper kills it with the box paused before exec() returns."""
    docker.start(spec(tmp_path))
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "orphan", "print", "done")
    assert (result.exit_code, out.read_bytes()) == (0, b"done\n")
    assert [call[0] for call in calls(state)[before:]] == ["exec", "exec", "container", "pause", "run", "unpause"]
    assert not list((box(state, docker) / "jobs").glob("*")) and not (box(state, docker) / "paused").exists()


def test_a_control_read_that_fails_again_after_the_helper_is_a_memory_kill(docker: DockerRunner, state: Path,
                                                                           tmp_path: Path) -> None:
    """E13-SR-3's backstop (D-287): when what a program left behind holds its box's memory, no exec can start there,
    the helper (every job process killed) changes nothing, and the read after it failed too: SandboxError, a failure of
    the server. Only the program's leavings can hold the memory then: memory_limit, its peak unknown."""
    docker.start(spec(tmp_path))
    before = len(calls(state))
    result, out, _ = run(docker, tmp_path, "print", "done", "fill")
    assert (result.exit_code, result.oom_killed, result.peak_ram_mib) == (0, True, None)
    assert out.read_bytes() == b"done\n"
    assert [call[0] for call in calls(state)[before:]] == RESCUED


@pytest.mark.parametrize("stream", ["out", "err"])
def test_a_docker_call_that_prints_without_end_is_cut_at_its_cap(docker: DockerRunner, state: Path, tmp_path: Path,
                                                                stream: str) -> None:
    """E13-SR-2 (D-156): every docker call kept all it printed. A job process attached with ptrace to the kill exec's
    shell, its own user, could make it print without end into the worker's memory. Each stream is read up to 1 MiB;
    past it the call's CLI is killed and the call fails, so the kill goes to the helper."""
    docker.start(spec(tmp_path))
    folder = box(state, docker)
    (folder / "loud").write_text(f"{stream} {64 << 20}")
    before = len(calls(state))
    result, _, _ = run(docker, tmp_path, "sleep", "30", timeout_s=0.5)
    assert result.timed_out
    assert int((folder / "loud_written").read_text()) <= (1 << 20) + (1 << 20)  # the cap, then a chunk and the pipe
    assert [call[0] for call in calls(state)[before:]] == RESCUED


def test_a_command_in_a_box_that_is_not_running_is_sandbox_error(docker: DockerRunner, state: Path,
                                                                 tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    (box(state, docker) / "status").write_text("exited")
    with pytest.raises(SandboxError, match="not running"):
        run(docker, tmp_path, "print", "x")
    docker.remove(NAME)
    with pytest.raises(SandboxError, match="not running"):
        run(docker, tmp_path, "print", "x")


# ---- stop, remove, exists, list ---------------------------------------------------------------------------------

def test_stop_sends_term_then_kills_once_no_job_process_is_left(docker: DockerRunner, state: Path,
                                                                tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    outcome: dict[str, Any] = {}

    def command() -> None:
        try:
            outcome["result"] = run(docker, tmp_path, "trap", "sleep", "30", err=True)
        except SandboxError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=command)
    thread.start()
    wait_until(started(state, docker))
    began = time.monotonic()
    docker.stop(NAME, 5.0)
    took = time.monotonic() - began
    thread.join(10)
    assert took < 5.0  # it returned once no job process was left, before the grace
    assert "15" in (box(state, docker) / "kills").read_text().split()
    assert (box(state, docker) / "status").read_text() == "exited"
    assert isinstance(outcome.get("error"), SandboxError)  # what this runner stopped has no result


def test_stop_kills_a_program_that_ignores_term_once_the_grace_is_over(docker: DockerRunner, state: Path,
                                                                       tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    outcome: dict[str, Any] = {}

    def command() -> None:
        try:
            outcome["result"] = run(docker, tmp_path, "ignore-term", "sleep", "30")
        except SandboxError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=command)
    thread.start()
    wait_until(started(state, docker))
    began = time.monotonic()
    docker.stop(NAME, 1.0)
    took = time.monotonic() - began
    thread.join(10)
    assert 1.0 <= took < 4.0
    assert (box(state, docker) / "status").read_text() == "exited"
    assert isinstance(outcome.get("error"), SandboxError)


def test_the_grace_counts_from_the_term_being_sent_not_from_dockers_answer(docker: DockerRunner, state: Path,
                                                                          tmp_path: Path) -> None:
    """Docker answers a TERM late while the command it killed leaves orphans holding its output (its 2 s wait, D-279):
    the kill still comes grace_s after the TERM was sent, as the baseline's SIGTERM, then SIGKILL after 2 s."""
    docker.start(spec(tmp_path))
    (box(state, docker) / "slow_kill").write_text("1.5")
    outcome: dict[str, Any] = {}

    def command() -> None:
        try:
            outcome["result"] = run(docker, tmp_path, "ignore-term", "sleep", "30")
        except SandboxError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=command)
    thread.start()
    wait_until(started(state, docker))
    began = time.monotonic()
    docker.stop(NAME, 1.0)
    took = time.monotonic() - began
    thread.join(10)
    assert 1.0 <= took < 2.2  # the late answer's 1.5 s and the grace's 1.0 s overlap
    assert (box(state, docker) / "status").read_text() == "exited"
    assert isinstance(outcome.get("error"), SandboxError)


def test_a_timed_out_commands_time_ends_at_its_timeout_not_after_the_kill(docker: DockerRunner, state: Path,
                                                                         tmp_path: Path) -> None:
    """E13-CR-7: the time was read after the CLI's end and the kill in the box, so a TLE row showed the limit plus the
    kill's time (0.2 to over 1 s on Docker); here the kill answers 1.5 s late."""
    docker.start(spec(tmp_path))
    (box(state, docker) / "slow_kill").write_text("1.5")
    result, _, _ = run(docker, tmp_path, "sleep", "30", timeout_s=0.5)
    assert result.timed_out
    assert 500 <= result.wall_ms < 900


def test_a_term_that_docker_does_not_answer_in_time_goes_straight_to_the_kill(docker: DockerRunner, state: Path,
                                                                              tmp_path: Path,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """E13-CR-3: a TERM exec past DOCKER_CALL_S raised SandboxError before docker kill, so the box ran on and the stop
    was not confirmed; like a TERM that cannot be delivered, it goes to the kill (design 5, ruling 12)."""
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 0.5)
    docker.start(spec(tmp_path))
    (box(state, docker) / "slow_kill").write_text("2")
    docker.stop(NAME, 1.0)
    assert (box(state, docker) / "status").read_text() == "exited"


def test_a_stop_that_fails_keeps_nothing_of_its_box(docker: DockerRunner, state: Path, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """E13-CR-8 (D-157): a stop() that raised kept its name among the boxes being stopped for the life of the process,
    so a later command there read as stopped."""
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 0.5)
    docker.start(spec(tmp_path))
    (state / "hang").write_text("")
    with pytest.raises(SandboxError, match="did not answer"):
        docker.stop(NAME, 0)
    (state / "hang").unlink()
    result, out, _ = run(docker, tmp_path, "print", "x")
    assert (result.exit_code, out.read_bytes()) == (0, b"x\n")


def test_stop_with_no_grace_kills_at_once_and_sends_no_term(docker: DockerRunner, state: Path,
                                                            tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    before = len(calls(state))
    docker.stop(NAME, 0)
    assert calls(state)[before:] == [["kill", container(docker)]]
    docker.stop(NAME, 0)  # a box already stopped
    docker.remove(NAME)
    docker.stop(NAME, 0)  # and one already gone


def test_remove_is_idempotent_and_exists_is_false_after(docker: DockerRunner, tmp_path: Path) -> None:
    docker.start(spec(tmp_path))
    assert docker.exists(NAME)
    docker.remove(NAME)
    docker.remove(NAME)
    assert not docker.exists(NAME)
    assert docker.list_sandboxes() == []


def test_list_names_only_this_instances_boxes_and_filters_by_job(tmp_path: Path, state: Path) -> None:
    mine, other = runner_for(tmp_path, state), runner_for(tmp_path, state, data="other")
    mine.start(spec(tmp_path, "job-1-a1", job_id=1))
    mine.start(spec(tmp_path, "job-2-a1", job_id=2))
    other.start(spec(tmp_path, "job-1-a1", job_id=1, data="other"))  # the same name in another instance: another box
    assert mine.list_sandboxes() == ["job-1-a1", "job-2-a1"]
    assert mine.list_sandboxes(2) == ["job-2-a1"]
    assert other.list_sandboxes() == ["job-1-a1"]
    mine.remove("job-1-a1")
    assert other.exists("job-1-a1") and not mine.exists("job-1-a1")


def test_a_hung_cli_is_sandbox_error_at_its_timeout(docker: DockerRunner, state: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_runner, "DOCKER_CALL_S", 0.5)
    (state / "hang").write_text("")
    for call in (lambda: docker.exists(NAME), lambda: docker.list_sandboxes(), lambda: docker.remove(NAME)):
        with pytest.raises(SandboxError, match="did not answer"):
            call()


# ---- check() and the budget ---------------------------------------------------------------------------------------

def test_check_gives_docker_info(docker: DockerRunner) -> None:
    assert docker.check() == INFO


@pytest.mark.parametrize(("setup", "said"), [
    ("info_fail", "Docker does not answer"),
    ("cgroup_1", "cgroup version 2"),
    ("no_image", "docker build -t judge-c:1 sandbox/"),
    ("nvidia", "GPU_MODE=nvidia"),
])
def test_check_refuses_what_the_sandbox_cannot_run_on(tmp_path: Path, state: Path, setup: str, said: str) -> None:
    if setup == "info_fail":
        (state / "info_fail").write_text("")
    elif setup == "cgroup_1":
        (state / "info.json").write_text(json.dumps({**INFO, "CgroupVersion": "1"}))
    elif setup == "no_image":
        (state / "images" / "judge-c_1").unlink()
    runner = runner_for(tmp_path, state, gpu_mode="nvidia" if setup == "nvidia" else "none")
    with pytest.raises(SandboxError, match=said):
        runner.check()


def test_the_worst_cases_stay_under_grace_s() -> None:
    """Design 10 against GRACE_S (D-243), one box a job (each attempt's stop is confirmed before the next starts)."""
    config, call = Config(), docker_runner.DOCKER_CALL_S
    to_running = docker_runner.DOCKER_RUN_S + 1.0  # the start, and a second for the database and the files
    longest_hold = (call                                    # the list
                    + call + config.stop_grace_s + call      # the TERM, the grace and its last poll
                    + call + call                            # the kill and the rm
                    + config.stop_confirm_timeout_s + call   # the confirmation and its last list
                    + SAVE_RETRY_S)                          # an end whose save keeps failing (D-222)
    assert to_running < GRACE_S and longest_hold < GRACE_S
