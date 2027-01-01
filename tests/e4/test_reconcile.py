"""E4-7's reconciliation at startup (plan 10.7 and 10.9, FR-14, decisions 3, 6 and 8 of the E4-5+6+7 plan): every
alive or closed worker is lost, each job left in each state of plan 10.7's table ends as the table says, payload
folders that no job names are removed, both invariant queries run, reconcile_done is logged, and a restart while a
lab session is open is alerted.

Each test builds the state an old process left, with the stubs behind the ports, then restarts: a fresh E1Service on
FakeRunner (holding the old process's leftover sandbox), the real E2 and E3, a fresh Recovery. Each docstring names
the bug the test catches.
"""
from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

import app.e3_allocation as e3
import app.e4_monitoring.recovery as recovery_module
from app.common.clock import FakeClock
from app.common.db import Engine, tx
from app.common.errors import StopNotConfirmed
from app.common.ports import E1Port, Engines, engines, install
from app.common.types import Limits, SubmitRequest
from app.config import Config
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.launcher import ThreadLauncher
from app.e1_execution.sandbox import SandboxSpec
from app.e1_execution.service import E1Service
from app.e2_scheduling import E2Service
from app.e2_scheduling.service import insert_job
from app.e4_monitoring.recovery import Recovery, reconcile
from app.e4_monitoring.state import JobState, transition
from scripts.capacity import apply, s0_rows
from tests.e4.workers import alerts, open_attempt, row_of, running_attempt
from tests.helpers import (TempDb, advance, assert_invariants, job_history, job_state, link_folder, logged, make_evaluation, make_job,
                           make_user)

FOLDERS = ("spool", "payloads", "runs", "problems", "logs")


@dataclass
class Restarted:
    config: Config
    runner: FakeRunner
    recovery: Recovery


@pytest.fixture
def data(tmp_path: Path) -> Path:
    for name in FOLDERS:
        (tmp_path / "data" / name).mkdir(parents=True)
    return tmp_path / "data"


@pytest.fixture
def runner() -> FakeRunner:
    """The sandboxes as the restart finds them: the old process's leftovers outlive it."""
    return FakeRunner(FakeClock())


@pytest.fixture
def restart(db: TempDb, data: Path, runner: FakeRunner) -> Iterator[Callable[[], Restarted]]:
    """Restart the server: a fresh E1Service on runner, the real E2 and E3, the stub E4 and a fresh Recovery."""
    made: list[Recovery] = []

    def start() -> Restarted:
        clock = FakeClock()
        config = Config(data_dir=data)
        e1 = E1Service(config, runner, ThreadLauncher(runner, clock), clock)
        install(Engines(e1=e1, e2=E2Service(config, clock), e3=e3, e4=db.stubs.e4))
        made.append(Recovery())
        return Restarted(config, runner, made[-1])

    yield start
    for recovery in made:
        assert recovery.shutdown(10)


def worker_row(attempt_id: int, status: str) -> None:
    with tx("E4") as t:
        t.execute("INSERT INTO worker_liveness (attempt_id, last_beat_at, status) VALUES (%s, clock_timestamp(), %s)",
                  (attempt_id, status))


def leftover_sandbox(runner: FakeRunner, data: Path, job_id: int, attempt_id: int) -> str:
    """The old process's sandbox of the attempt, still there after the restart (E1-3's containers, labelled)."""
    folder = data / "runs" / str(job_id) / "a1"
    (folder / "out").mkdir(parents=True)
    name = f"job-{job_id}-a1"
    runner.start(SandboxSpec(name, Limits(1000, 512, None, 5), folder, folder / "out",
                             {"orch.job_id": str(job_id), "orch.attempt_id": str(attempt_id)}))
    return name


def ended_by(actor: Engine, to_state: JobState) -> int:
    """A running job that actor moved to to_state; it still holds its allocation (its release never ran)."""
    job_id = make_job("running")
    with tx(actor) as t:
        transition(t, job_id, to_state, actor, f"test: {to_state}", expected="running")
    return job_id


def released_after_e4(retries: int = 0) -> int:
    """A job E4 failed as a lost worker and E3 released, whose requeue never ran: the crash came between them."""
    job_id = ended_by("E4", "failed")
    e3.release(job_id)
    if retries:
        with tx("E2") as t:
            t.execute("UPDATE jobs SET retry_count = %s WHERE job_id = %s", (retries, job_id))
    return job_id


def named_job(ref: str) -> int:
    """A queued job whose payload folder is ref, as submit() writes one."""
    make_job("queued")  # the workload type
    student = make_user("student")
    with tx("E2") as t:
        job_id, _ = insert_job(t, student, SubmitRequest("cpu_bound", 1000, 512, 0, 5), 3, ref, "c")
    return job_id


def retries_of(job_id: int) -> int:
    with tx("E2") as cur:
        row = cur.execute("SELECT retry_count FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None
    return row[0]


def history_size(db: TempDb) -> int:
    with psycopg.connect(db.owner_url) as conn:
        row = conn.execute("SELECT count(*) FROM job_state_history").fetchone()
    assert row is not None
    return row[0]


def attempt_end(attempt_id: int) -> str | None:
    with tx("E1") as cur:
        row = cur.execute("SELECT end_reason FROM attempts WHERE attempt_id = %s", (attempt_id,)).fetchone()
    assert row is not None
    return row[0]


def test_each_job_ends_as_plan_10_7_says_and_a_second_run_changes_nothing(
        db: TempDb, data: Path, runner: FakeRunner, restart: Callable[[], Restarted], json_log: Path):
    """Catches a row of plan 10.7's table not applied: an admitted job left admitted, a worker row left alive (the
    sweep would mark it again), an allocated or running job left holding, an ended job left holding, a lost worker's
    job not requeued (FR-14), a job whose end E1 saved requeued (decision 3), a requeue past FR-14's 2 retries, a
    leftover sandbox not stopped before the release (invariant 4: one of a running job, one of an ended job), a
    cancelled job left holding, a second run that moves anything, or the closed row of an attempt that ended normally
    relabelled lost and counted (E47-CR-1, E47-CR-2)."""
    queued = make_job("queued")
    admitted = make_job("admitted")
    allocated = make_job("allocated")
    unstarted = open_attempt(allocated)
    with tx("E1") as t:
        t.execute("UPDATE attempts SET started_at = NULL WHERE attempt_id = %s", (unstarted,))
    running, running_attempt_id = running_attempt()
    worker_row(running_attempt_id, "alive")
    sandbox = leftover_sandbox(runner, data, running, running_attempt_id)
    claimed, claimed_attempt = running_attempt()
    worker_row(claimed_attempt, "closed")
    finished, finished_attempt = running_attempt()
    worker_row(finished_attempt, "closed")  # E1 claimed its end (D-08), saved it, and E3 released it
    with tx("E1") as t:
        t.execute("UPDATE attempts SET ended_at = clock_timestamp(), end_reason = 'completed' WHERE attempt_id = %s",
                  (finished_attempt,))
        transition(t, finished, "completed", "E1", "test: completed", expected="running")
    e3.release(finished)
    completed = ended_by("E1", "completed")
    ended_sandbox = leftover_sandbox(runner, data, completed, 0)
    failed_by_e4 = ended_by("E4", "failed")
    cancelled_holding = make_job("allocated")
    with tx("E4") as t:
        transition(t, cancelled_holding, "cancelled", "E4", "not started: test", expected="allocated")
    released_lost = released_after_e4()
    released_used_up = released_after_e4(retries=2)
    released_done = make_job("released")
    cancelled_queued = make_job("cancelled")

    restarted = restart()
    counts = reconcile(restarted.recovery, restarted.config)

    assert {job: job_state(job) for job in (queued, admitted, allocated, running, claimed, completed, failed_by_e4,
                                             cancelled_holding, released_lost, released_used_up, released_done,
                                             cancelled_queued)} == {
        queued: "queued", admitted: "queued", allocated: "queued", running: "queued", claimed: "queued",
        completed: "released", failed_by_e4: "queued", cancelled_holding: "queued", released_lost: "queued",
        released_used_up: "released", released_done: "released", cancelled_queued: "cancelled"}
    assert {job: retries_of(job) for job in (allocated, running, claimed, completed, failed_by_e4, cancelled_holding,
                                              released_lost, released_used_up)} == {
        allocated: 1, running: 1, claimed: 1, completed: 0, failed_by_e4: 1, cancelled_holding: 1, released_lost: 1,
        released_used_up: 2}
    assert job_history(admitted)[-1] == ("admitted", "queued", "E4", "reconcile: restart")
    assert ("allocated", "cancelled", "E4", "not started: restart before start") in job_history(allocated)
    assert ("running", "failed", "E4", "worker lost at restart") in job_history(running)
    assert (attempt_end(unstarted), attempt_end(running_attempt_id), attempt_end(claimed_attempt)) == (
        "not_started", "worker_lost", "worker_lost")
    assert [(row_of(db, a) or ("none",))[0] for a in (running_attempt_id, claimed_attempt, finished_attempt)] == [
        "lost", "lost", "closed"]
    assert (job_state(finished), retries_of(finished)) == ("released", 0)
    assert sandbox not in runner.list_sandboxes() and ended_sandbox not in runner.list_sandboxes()
    assert counts == {"workers_lost": 2, "admitted": 1, "allocated": 1, "running": 2, "ended": 3, "released": 1,
                      "unfinished": 0, "kept": 0, "payloads_removed": 0, "payloads_left": 0, "violations": 0}
    [done] = logged(json_log, "reconcile_done")
    assert {k: done[k] for k in counts} == counts and done["ms"] >= 0
    assert_invariants(settled=True)

    size = history_size(db)
    again = reconcile(restart().recovery, restarted.config)
    assert history_size(db) == size
    assert again == dict.fromkeys(counts, 0)
    assert_invariants()


def test_payload_folders_no_job_names_are_removed_and_nothing_else(
        db: TempDb, data: Path, restart: Callable[[], Restarted], monkeypatch: pytest.MonkeyPatch, json_log: Path,
        tmp_path: Path):
    """Catches a folder a job names removed (its job could not run again), an orphan left (a crash between the
    payload write and COMMIT fills the disk), or a name outside payloads/<32 hex> touched: a link followed, a file,
    a folder of another name. Counts the removals: one per orphan, none for the rest."""
    payloads = data / "payloads"
    named, orphan, linked, loose = (uuid.uuid4().hex for _ in range(4))
    upper = uuid.uuid4().hex.upper()  # 32 hex digits, but not as E2 names a folder
    named_job(f"payloads/{named}")
    for name in (named, orphan, "notes", upper):
        (payloads / name).mkdir()
        (payloads / name / "prog.c").write_bytes(b"int main(void) { return 0; }\n")
    (payloads / loose).write_bytes(b"a file, not a folder\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"not the server's\n")
    link_folder(payloads / linked, outside)
    removed: list[Path] = []
    real = recovery_module._remove_tree  # pyright: ignore[reportPrivateUsage]

    def counted(path: Path) -> None:
        removed.append(path)
        real(path)

    monkeypatch.setattr(recovery_module, "_remove_tree", counted)
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert [path.name for path in removed] == [orphan]
    assert sorted(path.name for path in payloads.iterdir()) == sorted([named, "notes", upper, linked, loose])
    assert (payloads / named / "prog.c").is_file() and (outside / "keep.txt").read_bytes() == b"not the server's\n"
    assert (counts["payloads_removed"], counts["payloads_left"]) == (1, 4)
    assert sorted(r["name"] for r in logged(json_log, "payload_left")) == sorted(["notes", upper, linked,
                                                                                  loose])
    assert_invariants()


def _sit(lab_session_id: int, kind: str) -> int:
    user_id = make_user()
    with tx("E2") as t:
        row = t.execute("INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (%s, %s, %s) RETURNING sitting_id",
                        (lab_session_id, kind, user_id)).fetchone()
    assert row is not None
    return row[0]


def test_a_restart_while_a_lab_session_is_open_is_an_error_line_and_an_alert(
        db: TempDb, restart: Callable[[], Restarted], json_log: Path):
    """Catches restart_during_evaluation missing (decision 8: staff must learn that running work was lost during an
    evaluation), raised for a session that is closed or not yet open, or raised for one open session of two
    (E47-CR-2). Nor (E2-8) for one that nobody can sit, a draft or a cancelled one, nor for a practice evaluation, open for
    years, that nobody sits: that alert would come at every start."""
    for opens, closes in ((-7200, -3600), (3600, 7200)):
        make_evaluation("exam", opens, closes)
    left, cancelled = make_evaluation("practice"), make_evaluation("exam")
    sitting = _sit(left, "practice")
    with tx("E2") as t:
        t.execute("UPDATE sittings SET ended_at = clock_timestamp(), end_reason = 'student' WHERE sitting_id = %s", (sitting,))
        t.execute("UPDATE lab_sessions SET status = 'cancelled' WHERE lab_session_id = %s", (cancelled,))
        t.execute("INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) SELECT faculty_id, 'exam', 'A draft', "
                  "opens_at, closes_at FROM lab_sessions WHERE lab_session_id = %s", (cancelled,))
    first = restart()
    reconcile(first.recovery, first.config)
    assert alerts(db, "restart_during_evaluation") == [] and logged(json_log, "restart_during_evaluation") == []
    opened = [(make_evaluation(kind), kind) for kind in ("exam", "practice")]
    _sit(*opened[1])
    second = restart()
    reconcile(second.recovery, second.config)
    assert alerts(db, "restart_during_evaluation") == [
        {"type": "alert", "kind": "restart_during_evaluation", "job_id": None,
         "detail": f"the server restarted while lab session {session} ({kind}) was open"} for session, kind in opened]
    assert [r["lab_session_id"] for r in logged(json_log, "restart_during_evaluation")] == [s for s, _ in opened]
    assert_invariants()


# ---- review pass 3: reconcile's reporting and failure paths (E47-CR-2) ---------------------------------------------

class Refusing:
    """E1 behind the port, whose stop is not confirmed for one job and waits at a gate for another; the rest is E1's."""

    def __init__(self, e1: E1Port, refused: int, held: int) -> None:
        self.e1 = e1
        self.refused = refused
        self.held = held
        self.gate = threading.Event()
        self.entered = threading.Event()

    def stop(self, job_id: int) -> None:
        if job_id == self.refused:
            raise StopNotConfirmed(f"test: job {job_id}: a sandbox is left")
        if job_id == self.held:
            self.entered.set()
            assert self.gate.wait(10), "Refusing: never let through"
        self.e1.stop(job_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.e1, name)


def test_violations_kept_and_unfinished_recovers_are_counted_and_recovery_still_takes_work(
        db: TempDb, restart: Callable[[], Restarted], json_log: Path):
    """Catches reconcile's reports unchecked: a violation the restart cannot mend (a queued job with an open attempt)
    is an ERROR line and a count; a recover whose stop is not confirmed is counted kept; one still running after
    wait_s is counted unfinished (reconcile_wait_timeout) and goes on; and Recovery still takes work afterwards, so a
    reconcile that shut it down in place of waiting would refuse every later recover."""
    stray = make_job("queued")
    open_attempt(stray)
    refused, _ = running_attempt()
    held, _ = running_attempt()
    restarted = restart()
    current = engines()
    e1 = Refusing(current.e1, refused, held)
    install(Engines(e1=cast(Any, e1), e2=current.e2, e3=current.e3, e4=current.e4))
    try:
        counts = reconcile(restarted.recovery, restarted.config, wait_s=0.5)
        assert e1.entered.is_set()
        assert (counts["running"], counts["kept"], counts["unfinished"], counts["violations"]) == (2, 1, 1, 1)
        assert [r["in_flight"] for r in logged(json_log, "reconcile_wait_timeout")] == [[held]]
        assert [(r["query"], r["level"]) for r in logged(json_log, "reconcile_violation")] == [("leaks", "ERROR")]
    finally:
        e1.gate.set()
    assert restarted.recovery.wait_idle(10)
    e1.refused = 0
    assert restarted.recovery.retry_kept() == 1
    assert restarted.recovery.wait_idle(10)
    assert {job: (job_state(job), retries_of(job)) for job in (refused, held)} == {refused: ("queued", 1),
                                                                                    held: ("queued", 1)}
    assert restarted.recovery.kept() == {}
    assert_invariants()


def test_a_payload_folder_that_cannot_be_removed_is_counted_as_left(
        db: TempDb, data: Path, restart: Callable[[], Restarted], monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """Catches a removal that fails taken for done, or one that stops the startup: the orphan stays on disk, counted
    as left and logged."""
    orphan = uuid.uuid4().hex
    (data / "payloads" / orphan).mkdir()

    def refuse(path: Path) -> None:
        raise PermissionError(f"test: {path.name} is in use")

    monkeypatch.setattr(recovery_module, "_remove_tree", refuse)
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert (counts["payloads_removed"], counts["payloads_left"]) == (0, 1)
    assert [r["name"] for r in logged(json_log, "payload_orphan_not_removed")] == [orphan]
    assert (data / "payloads" / orphan).is_dir()
    assert_invariants()


def test_an_invariants_file_that_cannot_be_read_stops_the_startup(
        db: TempDb, data: Path, restart: Callable[[], Restarted], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        json_log: Path):
    """Catches a db/invariants.sql that cannot be read reported as no violations (the Step 4 ruling): C-1 must not
    start on a check that did not run. The failure is logged first, with the counts so far (E47-SF-1): uvicorn logs a
    failed startup only to its own stderr, which server.log does not hold."""
    monkeypatch.setattr(recovery_module, "_INVARIANTS_SQL", tmp_path / "missing.sql")
    with pytest.raises(OSError):
        reconcile(restart().recovery, Config(data_dir=data))
    failed = logged(json_log, "reconcile_failed")
    assert [(r["level"], r["error"].split(":")[0], r["payloads_left"], "violations" in r) for r in failed] == [
        ("ERROR", "FileNotFoundError", 0, False)]
    assert logged(json_log, "reconcile_done") == []
    assert_invariants()


def test_a_payloads_folder_that_is_a_link_is_not_listed_through(
        db: TempDb, data: Path, restart: Callable[[], Restarted], monkeypatch: pytest.MonkeyPatch, json_log: Path,
        tmp_path: Path):
    """Catches payloads/ itself not checked: a junction there would be listed through, and the folders named like
    payloads in its target removed. Nothing is removed, the startup goes on, and the error is logged."""
    outside = tmp_path / "outside"
    target = outside / uuid.uuid4().hex
    target.mkdir(parents=True)
    (data / "payloads").rmdir()
    link_folder(data / "payloads", outside)
    removed: list[Path] = []
    monkeypatch.setattr(recovery_module, "_remove_tree", removed.append)
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert removed == [] and target.is_dir()
    assert (counts["payloads_removed"], counts["payloads_left"]) == (0, 0)
    assert [r["kind"] for r in logged(json_log, "payloads_not_a_folder")] == ["link"]
    assert_invariants()


# ---- review pass 6: reconcile's own failure, the invariants query's rows, a missing payloads/, the last end ---------

def test_a_row_of_the_invariants_query_is_logged_and_counted(
        db: TempDb, data: Path, restart: Callable[[], Restarted], json_log: Path):
    """Catches the invariants query skipped (E47-SF-2): a capacity drift, a history tail, holds while idle or a missing
    allocation at a restart would read as violations 0 with no line. One resource's allocated is raised by 1 with no
    allocation holding it, then put back (S0's capacity loaded first, as make_job() loads it)."""
    with tx("E3") as t:
        apply(t, s0_rows())
        row = t.execute("UPDATE resources SET allocated = allocated + 1 WHERE resource_id = "
                        "(SELECT min(resource_id) FROM resources) RETURNING resource_id").fetchone()
    assert row is not None
    try:
        counts = reconcile(restart().recovery, Config(data_dir=data))
        assert counts["violations"] == 1
        violations = [(r["level"], r["query"], r["check"], r["subject"])
                      for r in logged(json_log, "reconcile_violation")]
        assert violations == [("ERROR", "invariants", "capacity", str(row[0]))]
    finally:
        with tx("E3") as t:
            t.execute("UPDATE resources SET allocated = allocated - 1 WHERE resource_id = %s", (row[0],))
    assert_invariants()


def test_a_missing_payloads_folder_is_an_error_line_and_the_startup_goes_on(
        db: TempDb, data: Path, restart: Callable[[], Restarted], json_log: Path):
    """Catches a missing payloads/ unlogged, or one that stops the startup (E47-SF-2): a fresh DATA_DIR, or a data disk
    not mounted, must be named, and the rest of the reconciliation still runs."""
    (data / "payloads").rmdir()
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert (counts["payloads_removed"], counts["payloads_left"]) == (0, 0)
    assert [(r["level"], r["path"]) for r in logged(json_log, "payloads_missing")] == [
        ("ERROR", str(data / "payloads"))]
    assert len(logged(json_log, "reconcile_done")) == 1
    assert_invariants()


def test_a_released_job_whose_last_end_is_e1s_is_left_alone_and_not_counted(
        db: TempDb, data: Path, restart: Callable[[], Restarted]):
    """Catches the released row reading a job's first end, not its last (E47-SF-2): a job E4 failed and requeued, then
    E1 completed and E3 released, would be counted and stopped again at every restart (recover() reads the last end
    itself, so it would not be requeued)."""
    job = released_after_e4()
    with tx("E2") as t:
        t.execute("UPDATE jobs SET retry_count = retry_count + 1 WHERE job_id = %s", (job,))
        transition(t, job, "queued", "E2", "test: requeue 1 of 2", expected="released")
    advance(job, "running")
    with tx("E1") as t:
        transition(t, job, "completed", "E1", "test: completed", expected="running")
    e3.release(job)
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert counts["released"] == 0
    assert (job_state(job), retries_of(job)) == ("released", 1)
    assert_invariants()


# ---- what staff learn of a restart (slice C-1c) ---------------------------------------------------------------------

def test_a_start_that_finds_cut_off_jobs_says_so_and_one_that_finds_none_says_nothing(
        db: TempDb, data: Path, restart: Callable[[], Restarted], json_log: Path):
    """Catches a crash that nobody learns of (a colleague starts the server again, and the running programs were lost),
    and an alert after every planned restart with nothing running: the second start finds only queued jobs."""
    make_job("queued")
    running_attempt()
    make_job("running")
    make_job("allocated")
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert (counts["running"], counts["allocated"], counts["violations"]) == (2, 1, 0)
    assert alerts(db, "server_restarted") == [
        {"type": "alert", "kind": "server_restarted", "job_id": None, "detail": "jobs cut off: 1 allocated, 2 running"}]
    [line] = logged(json_log, "server_restarted")  # PRODUCT_SPEC section 20: every alert is a line in server.log too
    assert (line["level"], line["detail"]) == ("WARNING", "jobs cut off: 1 allocated, 2 running")
    db.stubs.hub.events.clear()
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert counts == dict.fromkeys(counts, 0) and alerts(db, "server_restarted") == []
    assert_invariants(settled=True)


def test_a_start_that_cannot_settle_every_job_says_how_many(db: TempDb, data: Path, restart: Callable[[], Restarted],
                                                             monkeypatch: pytest.MonkeyPatch):
    """The silent failure review, pass 2, finding 11. Catches "they start again by themselves" said alone while jobs are
    left over, which get an alert of their own only minutes later."""
    stuck, _ = make_job("running"), make_job("running")
    stop = E1Service.stop

    def stop_all_but_one(self: E1Service, job_id: int) -> None:
        if job_id == stuck:
            raise StopNotConfirmed("test: a sandbox is left")
        stop(self, job_id)

    monkeypatch.setattr(E1Service, "stop", stop_all_but_one)
    counts = reconcile(restart().recovery, Config(data_dir=data))
    assert (counts["running"], counts["kept"], counts["unfinished"]) == (2, 1, 0)
    assert [alert["detail"] for alert in alerts(db, "server_restarted")] == [
        "jobs cut off: 2 running, of which 1 is not settled yet"]
    assert_invariants()


def test_a_start_that_finds_a_broken_rule_names_it(db: TempDb, data: Path, restart: Callable[[], Restarted]):
    """Catches a broken invariant found at a start that only server.log knows."""
    with tx("E3") as t:
        apply(t, s0_rows())
        row = t.execute("UPDATE resources SET allocated = allocated + 1 WHERE resource_id = "
                        "(SELECT min(resource_id) FROM resources) RETURNING resource_id").fetchone()
    assert row is not None
    try:
        reconcile(restart().recovery, Config(data_dir=data))
    finally:
        with tx("E3") as t:
            t.execute("UPDATE resources SET allocated = allocated - 1 WHERE resource_id = %s", (row[0],))
    assert [alert["detail"] for alert in alerts(db, "server_restarted")] == ["broken rules: capacity"]
    assert_invariants()
