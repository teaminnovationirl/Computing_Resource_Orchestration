"""Slice E1-2: what goes once a job has ended. D-199: a Run's inputs and a python_ml job's prog.py after the COMMIT
that ends the job, never at a requeue (the reviewer's focus 4). The owner's bound on results of 2026-12-01: a Submit
keeps compile.txt, cases.json and its first failing output cut to 4 KiB; a user keeps the results of their 5 latest
jobs of each type of Run, python_ml and benchmark; lost and unstarted attempts keep nothing.

The oracle is D-199, the approved plan's budget lines and E2's _drop_files() (the same rules in two engines).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.types import Vector
from app.config import Config
from app.e1_execution import files as files_module
from app.e1_execution.files import Files
from app.e1_execution.launcher import Launcher, SubprocessLauncher, ThreadLauncher, Worker
from app.e1_execution.supervisor import NEWER_THAT_RAN, OLDER_RESULTS, RUNNING_OF_TYPE
from app.e2_scheduling import E2Service
from app.e4_monitoring.state import transition
from tests.e1.rig import Job, Rig, text
from tests.helpers import TempDb, assert_invariants, link_folder, logged, make_user

ENDED = ("completed", "failed", "cancelled", "released")


def files_of(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))


def removals(monkeypatch: pytest.MonkeyPatch, rig: Rig, method: str) -> list[tuple[Any, ...]]:
    """Each call of Files.<method> with the state its job had committed at that moment and the job_state events
    published for it by then."""
    seen: list[tuple[Any, ...]] = []
    real = getattr(Files, method)

    def call(self: Files, job_id: int, *args: Any) -> None:
        state = rig.one("SELECT state FROM jobs WHERE job_id = %s", (job_id,))[0]
        events = [event["state"] for event in rig.db.stubs.hub.events
                  if event.get("type") == "job_state" and event.get("job_id") == job_id]
        seen.append((job_id, state, events[-1] if events else None))
        real(self, job_id, *args)

    monkeypatch.setattr(Files, method, call)
    return seen


# ---- D-199 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("markers", "start_error", "ended"), [
    (("echo",), None, "completed"),
    (("oom",), None, "failed"),
    (("echo",), OSError("no Docker"), "cancelled"),
])
def test_a_runs_inputs_go_after_the_commit_that_ends_it(rig: Rig, monkeypatch: pytest.MonkeyPatch,
                                                         markers: tuple[str, ...], start_error: Exception | None,
                                                         ended: str):
    """Catches inputs removed before the job's end commits (a rollback would leave a job that cannot run again), and
    a source removed with them (D-199 keeps code sources)."""
    rig.runner.start_error = start_error
    seen = removals(monkeypatch, rig, "drop_ended_job_files")
    job = rig.job("code_run", "prog.c", text("prog.c", *markers), inputs=(b"1\n", b"2\n"))
    rig.run(job)
    (job_id, state, last_event), = seen
    assert job_id == job.job_id and state in ENDED and last_event in ENDED
    assert rig.reasons(job)[-2][0] == ended
    assert files_of(rig.payload(job)) == ["prog.c"]
    assert_invariants(settled=True)


def test_a_python_ml_jobs_prog_py_goes_after_the_commit_that_ends_it(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    seen = removals(monkeypatch, rig, "drop_ended_job_files")
    job = rig.job("python_ml", "prog.py", text("prog.py", "print 1"), vector=Vector(2000, 4096))
    rig.run(job)
    assert [(job_id, state in ENDED) for job_id, state, _ in seen] == [(job.job_id, True)]
    assert files_of(rig.payload(job)) == []


@pytest.mark.parametrize("type_code", ["code_eval", "cpu_bound"])
def test_a_code_source_stays(rig: Rig, type_code: str):
    """D-199: a Submit's source stays for E2-8's rejudge; a benchmark job's source is no archive either."""
    problem = rig.problem([b"1\n"]) if type_code == "code_eval" else None
    job = rig.job(type_code, "prog.c", text("prog.c", "print-expected" if problem else "print 1"), problem_id=problem)
    rig.run(job)
    assert files_of(rig.payload(job)) == ["prog.c"]


def test_the_inputs_stay_on_a_requeue_and_go_once_the_job_ends(db: TempDb, tmp_path: Path, clock: FakeClock):
    """Focus 4: a lost worker's job is failed by E4, released and requeued, and runs again with the same inputs; they
    go only after the COMMIT that ends it for good."""
    data = tmp_path / "data"
    rig = Rig(db, data, clock, e2=E2Service(Config(data_dir=data), clock))
    job = rig.job("code_run", "prog.c", text("prog.c", "sleep 3", "echo"), inputs=(b"7\n",))
    rig.db.stubs.e4.alive = False  # E4 has declared the worker lost: the next beat says so
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(2.0)  # the first beat, while the input still sleeps
    rig.settle(job)
    assert rig.recover(job)
    assert rig.state(job) == "queued" and files_of(rig.payload(job)) == ["inputs", "inputs.json", "inputs/1.in",
                                                                           "prog.c"]
    assert not rig.folder(job, 1).exists()  # a lost attempt keeps nothing
    rig.db.stubs.e4.alive = True
    rig.start(job)
    clock.wait_for_waiters(3)
    clock.advance(3.0)
    rig.settle(job)
    assert rig.attempts(job)[-1][3:] == ("completed", "Ran 1") and files_of(rig.payload(job)) == ["prog.c"]
    assert rig.result(job, 2)["runs"][0]["stdout"] == "7\n"
    assert_invariants(settled=True)


# ---- the two engines' rules ------------------------------------------------------------------------------

PARITY = {
    "a Run": ("code_run", {"prog.c": b"s", "inputs.json": b"[]", "inputs/1.in": b"1"}),
    "a python_ml source": ("python_ml", {"prog.py": b"s"}),
    "a python_ml archive": ("python_ml", {"payload.zip": b"z"}),
    "a Submit": ("code_eval", {"prog.c": b"s"}),
    "a benchmark": ("cpu_bound", {"prog.c": b"s"}),
    "nothing there": ("code_run", None),
}


@pytest.mark.parametrize("case", PARITY)
def test_e1_removes_what_e2_removes(tmp_path: Path, json_log: Path, case: str):
    """No engine imports another, so D-199's rules are written twice: E1's must remove exactly what E2's does, from
    the same folders, and leave alone the same things."""
    type_code, contents = PARITY[case]
    left: list[list[str]] = []
    for engine in ("E1", "E2"):
        data = tmp_path / engine
        folder = data / "payloads" / ("c" * 32)
        (data / "payloads").mkdir(parents=True)
        if contents is not None:
            for name, content in contents.items():
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(content)
        drop(engine, data, type_code, f"payloads/{'c' * 32}")
        left.append(files_of(folder) if folder.exists() else [])
    assert left[0] == left[1]
    assert logged(json_log, "payload_cleanup_failed") == []


@pytest.mark.parametrize("ref", ["payloads/" + "d" * 32, "payloads/test", "../payloads/" + "d" * 32])
def test_both_engines_refuse_a_linked_folder_or_a_reference_of_another_shape(tmp_path: Path, json_log: Path,
                                                                            ref: str):
    """A payload folder that is a link (to another job's payload) or a reference E2 never writes: nothing removed,
    one payload_cleanup_failed line from each engine."""
    for engine in ("E1", "E2"):
        data = tmp_path / engine
        other = data / "payloads" / ("e" * 32)
        (other / "inputs").mkdir(parents=True)
        (other / "inputs.json").write_bytes(b"[]")
        if ref == "payloads/" + "d" * 32:
            link_folder(data / ref, other)
        drop(engine, data, "code_run", ref)
        assert files_of(other) == ["inputs", "inputs.json"]
    assert [line["engine"] for line in logged(json_log, "payload_cleanup_failed")] == ["E1", "E2"]


def drop(engine: str, data: Path, type_code: str, ref: str) -> None:
    if engine == "E1":
        Files(data).drop_ended_job_files(1, type_code, ref)
    else:
        E2Service(Config(data_dir=data))._drop_files(1, type_code, ref)  # pyright: ignore[reportPrivateUsage]


# ---- the owner's bound on results ------------------------------------------------------------------------

def test_a_user_keeps_the_results_of_their_5_latest_runs_of_each_type(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    """Seven Runs and three python_ml jobs of one student, one after another (D-186): after each ending only the 5
    latest Runs keep their results, each older one removed after the COMMIT that ended the newer one; the python_ml
    jobs, another type, keep theirs."""
    runs: list[Job] = []
    removed: list[tuple[int, str]] = []  # the job removed, and the state the newest Run had committed then
    real = Files.remove_run

    def remove_run(self: Files, job_id: int, attempt_no: int, attempt_id: int) -> None:
        removed.append((job_id, rig.state(runs[-1])))
        real(self, job_id, attempt_no, attempt_id)

    monkeypatch.setattr(Files, "remove_run", remove_run)
    student = rig.job("cpu_bound", "prog.c").user_id  # a user, and a job that never runs
    ml = [rig.job("python_ml", "prog.py", text("prog.py", "print 1"), user_id=student, vector=Vector(2000, 4096))
          for _ in range(3)]
    for job in ml:
        runs.append(job)
        rig.run(job)
    del runs[:]
    for n in range(7):
        job = rig.job("code_run", "prog.c", text("prog.c", "echo"), user_id=student, inputs=(b"%d\n" % n,))
        runs.append(job)
        rig.run(job)
        assert [each for each in runs if rig.folder(each).exists()] == runs[-5:]
    # Ranks 6 to 10 are looked at after every ending, so a folder already gone is looked at again (one lstat): after
    # the sixth Run the first, after the seventh the first and second.
    assert removed == [(runs[0].job_id, "released"), (runs[0].job_id, "released"), (runs[1].job_id, "released")]
    assert all(rig.folder(job).exists() for job in ml)
    assert files_of(rig.folder(runs[-1])) == ["result.json"]


def test_a_submit_keeps_about_16_kib(rig: Rig):
    """The hostile input budget's results line: 100 cases that each flood the output cap (6.4 MB on disk while the
    job runs) leave compile.txt, cases.json and the first failing output cut to 4 KiB."""
    problem = rig.problem([b"%d\n" % n for n in range(1, 101)])
    job = rig.job("code_eval", "prog.c", text("prog.c", "flood 65536"), problem_id=problem)
    rig.run(job)
    folder = rig.folder(job)
    assert files_of(folder) == ["01.txt", "cases.json", "compile.txt"]
    assert (folder / "01.txt").read_bytes() == b"x" * 4096
    cases = json.loads((folder / "cases.json").read_bytes())
    assert cases["first_failing"] == {"case_no": 1, "output_cut": True} and len(cases["cases"]) == 100
    assert sum(path.stat().st_size for path in folder.iterdir()) <= 16 * 1024
    assert rig.attempts(job)[0][3:] == ("completed", "Wrong Answer 0/100")


def kept_results(rig: Rig, jobs: list[Job]) -> list[int]:
    return [job.job_id for job in jobs if rig.folder(job).exists()]


def test_runs_that_a_submit_replaced_while_queued_hold_no_rank(rig: Rig):
    """Code review of E1-2: a Run that never ran has no result, so it takes no rank among the 5 latest; else six of
    them would make a student lose the results of Runs among their 5 latest and keep older ones for ever."""
    student = rig.job("cpu_bound", "prog.c").user_id
    ran: list[Job] = []
    for n in range(5):
        job = rig.job("code_run", "prog.c", text("prog.c", "echo"), user_id=student, inputs=(b"%d\n" % n,))
        rig.run(job)
        ran.append(job)
    for _ in range(6):  # each replaced by a Submit while queued (D-186): cancelled by E2, no attempt
        replaced = rig.job("code_run", "prog.c", text("prog.c", "echo"), user_id=student)
        with tx("E2") as t:
            transition(t, replaced.job_id, "cancelled", "E2", "replaced by a Submit", expected="queued")
    newest = rig.job("code_run", "prog.c", text("prog.c", "echo"), user_id=student)
    rig.run(newest)
    ran.append(newest)
    assert kept_results(rig, ran) == [job.job_id for job in ran[1:]]


def burst(rig: Rig, clock: FakeClock, user: str, count: int) -> list[Job]:
    """count jobs of one staff user, all allocated and running before any of them ends (staff have no active-job
    limit, D-208), then ended together."""
    jobs = [rig.job("cpu_bound", "prog.c", text("prog.c", "sleep 1"), user_id=user) for _ in range(count)]
    for job in jobs:
        rig.start(job)
    clock.wait_for_waiters(3 * count)  # each supervisor, beat thread and sleeping command
    clock.advance(1.0)
    for job in jobs:
        rig.settle(job)
    return jobs


def test_a_burst_keeps_the_results_of_its_5_latest(rig: Rig, clock: FakeClock):
    """Code review of E1-2: twelve jobs ranked at once, whatever order they end in: each one that ends past the 5
    latest removes its own result."""
    jobs = burst(rig, clock, make_user("faculty"), 12)
    assert kept_results(rig, jobs) == [job.job_id for job in jobs[-5:]]
    assert_invariants(settled=True)


def test_kept_results_pushed_down_by_a_burst_go(rig: Rig, clock: FakeClock):
    """Five kept results, then seven newer jobs that all run before any ends: the window grows by the jobs running,
    so the five kept ones are reached and go."""
    staff = make_user("faculty")
    first = burst(rig, clock, staff, 5)
    assert kept_results(rig, first) == [job.job_id for job in first]
    second = burst(rig, clock, staff, 7)
    assert kept_results(rig, first + second) == [job.job_id for job in second[-5:]]


@pytest.mark.parametrize(("markers", "kept"), [
    (("print-expected",), ["cases.json", "compile.txt"]),
    (("print-expected", "case 2 peak 9", "case 2 exit 1"), ["02.txt", "cases.json", "compile.txt"]),
    (("oom",), ["compile.txt"]),
])
def test_what_a_submit_keeps(rig: Rig, markers: tuple[str, ...], kept: list[str]):
    """Accepted: no output kept; a failing case: its output; a failed job: its compile log only. Memory per case is
    in cases.json (section 12)."""
    problem = rig.problem([b"1\n", b"2\n"])
    job = rig.job("code_eval", "prog.c", text("prog.c", "peak 9", *markers), problem_id=problem)
    rig.run(job)
    assert files_of(rig.folder(job)) == kept
    if "cases.json" in kept:
        cases = json.loads((rig.folder(job) / "cases.json").read_bytes())
        assert cases["cases"] == [{"case_no": 1, "peak_ram_mib": 9}, {"case_no": 2, "peak_ram_mib": 9}]


HOSTILE = b"x" * 5000 + b'\n{"ts": "x", "level": "INFO", "event": "forged"}\n\xff\xfe the end\n'
# A stand-in worker child: its stderr carries the student's text, then it beats once and hangs. The launcher adds the
# spec's path as its last argument.
STDERR_CHILD = ("import sys, time\n"
                f"sys.stderr.buffer.write({HOSTILE!r})\n"
                "sys.stderr.flush()\n"
                "print('{\"t\": \"beat\"}', flush=True)\n"
                "time.sleep(60)\n")


def test_a_lost_workers_stderr_reaches_the_log_before_its_folder_goes(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                                     json_log: Path):
    """The owner's decision of 2026-12-01, with a lost worker: before stop() removes the lost attempt's folder, its
    non-empty worker.txt goes into the server log as one line with the job and attempt ids and its last 4 KiB, escaped:
    the student's text in it forges no line of the log. A WARNING, as it holds no traceback (D-288)."""
    rig = Rig(db, tmp_path / "data", clock,
              launcher=lambda runner: SubprocessLauncher([sys.executable, "-c", STDERR_CHILD]))
    db.stubs.e4.alive = False  # E4 has declared the worker lost: its beat says so
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    attempt_id = rig.one("SELECT attempt_id FROM attempts WHERE job_id = %s", (job.job_id,))[0]
    assert rig.state(job) == "running" and (rig.folder(job) / "worker.txt").stat().st_size == len(HOSTILE)
    rig.e1.stop(job.job_id)  # E4's recover(): stop and confirm
    assert not rig.folder(job).exists()
    line, = logged(json_log, "worker_stderr")
    assert (line["level"], line["engine"], line["job_id"], line["attempt_id"], line["bytes"]) == (
        "WARNING", "E1", job.job_id, attempt_id, len(HOSTILE))
    assert line["tail"] == HOSTILE[-4096:].decode("utf-8", "backslashreplace") and "\\xff\\xfe" in line["tail"]
    assert logged(json_log, "forged") == []  # every line of the log parsed, and none is the student's


class WithStderr:
    """Wraps a launcher: its worker leaves data in worker.txt, as a child's stderr does."""

    def __init__(self, inner: Launcher, data: bytes) -> None:
        self.inner = inner
        self.data = data

    def launch(self, spec: Path) -> Worker:
        (spec.parent / "worker.txt").write_bytes(self.data)
        return self.inner.launch(spec)


@pytest.mark.parametrize("size", [0, 1 << 20])
def test_an_ended_attempts_stderr_reaches_the_log_reading_only_its_tail(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                                       json_log: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       size: int):
    """The same before an ended job's folder is cut down to its result: an empty worker.txt is no line, and of 1 MiB
    only the last 4 KiB is read (the hostile input budget); worker.txt itself is not kept."""
    data = b"y" * (size - 4) + b"tail" if size else b""
    rig = Rig(db, tmp_path / "data", clock, launcher=lambda runner: WithStderr(ThreadLauncher(runner, clock), data))
    reads: list[int] = []
    real_open = open

    def counting(path: Any, mode: str = "r", *args: Any, **rest: Any) -> Any:
        file = real_open(path, mode, *args, **rest)
        if Path(path).name == "worker.txt":
            real_read = file.read

            def read(count: int = -1) -> bytes:
                chunk = real_read(count)
                reads.append(len(chunk))
                return chunk

            file.read = read
        return file

    monkeypatch.setattr(files_module, "open", counting, raising=False)
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert files_of(rig.folder(job)) == ["result.json"]
    lines = logged(json_log, "worker_stderr")
    if size:
        assert len(lines) == 1 and lines[0]["tail"].endswith("tail") and len(lines[0]["tail"]) == 4096
        assert reads == [4096]
    else:
        assert lines == [] and reads == []


RAISED = (b'Traceback (most recent call last):\n  File "/app/app/e1_execution/worker.py", line 273, in <module>\n'
          b"    raise SystemExit(main())\nValueError: boom\n")
DEEP = (b"Traceback (most recent call last):\n" + b'  File "/app/app/e1_execution/judge.py", line 9, in f\n    f()\n' * 200
        + b"RecursionError: maximum recursion depth exceeded\n")  # its first line falls outside the 4 KiB tail
WARNED = json.dumps({"ts": "2026-12-09T10:00:00.000+00:00", "level": "WARNING", "event": "sandbox_rescued",
                     "engine": "E1", "sandbox": "job-1-a1"}).encode() + b"\n"
LOGGED_ERROR = json.dumps({"ts": "2026-12-09T10:00:00.000+00:00", "level": "ERROR", "event": "result_cleanup_failed",
                           "error": "OSError: busy", "traceback": RAISED.decode()}).encode() + b"\n"
QUOTED = json.dumps({"ts": "2026-12-09T10:00:00.000+00:00", "level": "WARNING", "event": "docker_said",
                     "said": 'x\nTraceback (most recent call last):\n  File "a"'}).encode() + b"\n"


@pytest.mark.parametrize(("data", "level"), [
    (WARNED * 3, "WARNING"), (QUOTED, "WARNING"),
    (RAISED, "ERROR"), (WARNED + RAISED, "ERROR"), (DEEP, "ERROR"), (WARNED + LOGGED_ERROR, "ERROR"),
], ids=["warnings", "a-quoted-traceback", "a-crash", "warnings-then-a-crash", "a-deep-crash", "a-logged-exception"])
def test_worker_stderr_is_an_error_only_when_it_holds_a_traceback(db: TempDb, tmp_path: Path, clock: FakeClock,
                                                                  json_log: Path, data: bytes, level: str):
    """The owner's decision of 2026-12-09 (E13-SR-4, D-288): a student can make the runner warn at will (a flood, a
    rescue), so worker.txt's line is a WARNING, and an ERROR only when its tail holds a Python traceback, which a
    worker child that crashed leaves: raw on stderr, or in a JSON line's traceback field. Text quoted inside a JSON
    value is never one."""
    rig = Rig(db, tmp_path / "data", clock, launcher=lambda runner: WithStderr(ThreadLauncher(runner, clock), data))
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    line, = logged(json_log, "worker_stderr")
    assert line["level"] == level


def test_a_failed_start_keeps_no_folder(rig: Rig):
    rig.runner.start_error = OSError("no Docker")
    job = rig.job("cpu_bound", "prog.c", text("prog.c", "print 1"))
    rig.run(job)
    assert not rig.folder(job).exists() and rig.attempts(job)[0][3] == "crash"


def test_the_older_results_are_one_range_of_jobs_user_type_idx(owner_tx: Any):
    """The owner's approval of the index (2026-12-01), with an EXPLAIN check as D-202's: planned with
    SET LOCAL enable_seqscan = off after ANALYZE jobs, on a student with 100 ended Runs and 100 Submits between, and
    other users' jobs after hers, as on a server with many students."""
    for _ in range(100):
        owner_tx.move(owner_tx.new_job(type_code="code_run"), "cancelled", actor="E2")
        owner_tx.move(owner_tx.new_job(type_code="code_eval", problem_id=12), "cancelled", actor="E2")
    owner_tx.actor("E2", "submitted")
    owner_tx.run("INSERT INTO jobs (user_id, type_code, cpu_millicores, ram_mib, time_limit_s, need_class, "
                 "payload_path, language) SELECT '01FE24BCS902', 'code_run', 1000, 256, 28, 3, 'payloads/test', 'c' "
                 "FROM generate_series(1, 1000)")
    owner_tx.run("ANALYZE jobs")
    owner_tx.run("SET LOCAL enable_seqscan = off")
    (plan,) = owner_tx.one("EXPLAIN (FORMAT JSON) " + OLDER_RESULTS, ("01FE24BCS901", "code_run", 5, 5))
    assert "jobs_user_type_idx" in index_names(plan)
    (plan,) = owner_tx.one("EXPLAIN (FORMAT JSON) " + NEWER_THAT_RAN, ("01FE24BCS901", "code_run", 1))
    assert "jobs_user_type_idx" in index_names(plan)
    # The jobs running now, by the user's active jobs or by every running job (both bounded by capacity), never a
    # walk of the user's history.
    (plan,) = owner_tx.one("EXPLAIN (FORMAT JSON) " + RUNNING_OF_TYPE, ("01FE24BCS901", "code_run"))
    assert index_names(plan) and index_names(plan) <= {"jobs_active_user_idx", "jobs_state_idx"}


def index_names(node: Any) -> set[str]:
    """Every "Index Name" in an EXPLAIN (FORMAT JSON) plan (as tests/schema/test_problems_ddl.py's)."""
    if isinstance(node, dict):
        found = {node["Index Name"]} if "Index Name" in node else set()
        return found.union(*(index_names(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(index_names(value) for value in node))
    return set()
