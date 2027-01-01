"""The lifespan on the real server (plan 12.1, slice C-1b): each refusal, the startup's order with the port closed until
it ends, a failed step undone in reverse, and the stop's order. A refused start ends uvicorn without binding (exit code 3
when run as main()); every refusal leaves no pool, no lock and no thread behind. Then the instance lock, which survives
its connection, and the watchdog on the real server (C-1c)."""
from __future__ import annotations

import dataclasses
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

import app.main as main_module
import app.watchdog as watchdog_module
from app.common import db as db_module
from app.common.clock import Clock
from app.config import Config
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.service import E1Service
from app.e2_scheduling.loop import AdmissionLoop
from app.e2_scheduling.sweep import SittingSweep
from app.e2_scheduling.service import E2Service
from app.e4_monitoring import recovery as recovery_module
from app.e4_monitoring.hub import Hub
from app.e4_monitoring.liveness import LivenessSweep
from app.main import INSTANCE_LOCK_KEY, InstanceLock
from app.watchdog import Watchdog
from tests.helpers import logged, reset_logging
from tests.system.support import (ADMIN, ADMIN_PASSWORD, SLEEP_C, STUDENT, STUDENT_PASSWORD, Relay, Served, StartFailed,
                                  SysDb, bearer, finished, login, pool_on, settled_invariants, state_of, submit,
                                  submitted, wait_for)

pytestmark = pytest.mark.system
SECRET = "s3cretPw"  # noqa: S105 (the password of a URL that must never be printed)
STARTED = ["data_dir", "data_dir_lock", "logging", "python", "open_files", "pool", "schema", "instance_lock", "setup", "runner",
           "liveness", "engines", "hub", "reconcile", "sandboxes", "rebuild", "loops", "watchdog"]
# On docker the capacity is set from docker info after the sandboxes step (E1-3's design 13).
STARTED_DOCKER = [*STARTED[:STARTED.index("rebuild")], "capacity", *STARTED[STARTED.index("rebuild"):]]
STOPPED = ["watchdog", "admission", "sittings", "sweep", "recovery", "e1", "hub", "liveness_pool", "instance_lock", "pool",
           "data_dir_lock"]

Serve = Callable[..., Served]


def server_log(data_dir: Path) -> Path:
    return data_dir / "logs" / "server.log"


def lock_free(url: str, within_s: int = 5) -> bool:
    """The instance lock can be taken (and is let go again at once). PostgreSQL lets a closed connection's lock go a few
    ms after the close, so the wait is for the lock itself, in the database; a lock that is still held fails it."""
    with psycopg.connect(url, autocommit=True, options=f"-c lock_timeout={within_s}s") as conn:
        try:
            conn.execute("SELECT pg_advisory_lock(%s)", (INSTANCE_LOCK_KEY,))
        except psycopg.errors.LockNotAvailable:
            return False
        conn.execute("SELECT pg_advisory_unlock(%s)", (INSTANCE_LOCK_KEY,))
    return True


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def undone(data_dir: Path) -> list[str]:
    [line] = logged(server_log(data_dir), "start_undone")
    return list(line["steps"])


def test_a_missing_folder_is_refused_on_stderr(serve: Serve, sysdb: SysDb, data_dir: Path,
                                               capsys: pytest.CaptureFixture[str]):
    """Catches a start on a DATA_DIR without one of its folders, and a refusal made after configure() created logs/."""
    (data_dir / "spool").rmdir()
    with pytest.raises(StartFailed):
        serve()
    assert f"start refused: {data_dir / 'spool'} does not exist" in capsys.readouterr().err
    assert not server_log(data_dir).exists()
    assert db_module._pool is None
    settled_invariants(sysdb.app_url)


@pytest.mark.skipif(sys.platform == "win32", reason="on Windows NTFS decides who may write DATA_DIR")
def test_a_folder_others_can_write_is_refused(serve: Serve, sysdb: SysDb, data_dir: Path,
                                              capsys: pytest.CaptureFixture[str]):
    (data_dir / "payloads").chmod(0o777)
    with pytest.raises(StartFailed):
        serve()
    assert f"start refused: {data_dir / 'payloads'} can be written by other users" in capsys.readouterr().err
    settled_invariants(sysdb.app_url)


def test_a_database_url_that_does_not_parse_is_never_printed(serve: Serve, sysdb: SysDb, config: Config,
                                                             data_dir: Path, capsys: pytest.CaptureFixture[str],
                                                             caplog: pytest.LogCaptureFixture):
    """Catches psycopg's message, which quotes the URL with its password, reaching the log, the console or the
    traceback uvicorn logs (D-137)."""
    bad = dataclasses.replace(config, database_url=f"postgresql://orch_app:{SECRET}%zz@localhost:5432/orch")
    with pytest.raises(StartFailed):
        serve(bad)
    [refused] = logged(server_log(data_dir), "database_url_invalid")
    assert (refused["step"], refused["reason"]) == ("pool", "DATABASE_URL does not parse")
    reset_logging()  # the window has a writer of its own (C-1c): closing it waits for the lines
    printed = capsys.readouterr()
    assert SECRET not in server_log(data_dir).read_text(encoding="utf-8") + printed.out + printed.err + caplog.text
    assert undone(data_dir) == ["data_dir_lock"]
    settled_invariants(sysdb.app_url)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows needs one version of Python")
def test_another_python_on_windows_is_refused(serve: Serve, sysdb: SysDb, data_dir: Path,
                                              monkeypatch: pytest.MonkeyPatch):
    """D-347: refused before the port is bound (StartFailed's check), with one line that names the version it needs."""
    monkeypatch.setattr(main_module, "PYTHON_ON_WINDOWS", (3, 99))
    with pytest.raises(StartFailed):
        serve()
    [refused] = logged(server_log(data_dir), "python_refused")
    assert (refused["level"], refused["step"]) == ("ERROR", "python")
    assert "3.99" in refused["reason"]
    assert undone(data_dir) == ["data_dir_lock"]


def test_a_missing_table_is_refused(serve: Serve, sysdb: SysDb, data_dir: Path):
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        conn.execute("DROP TABLE problem_tags")
    with pytest.raises(StartFailed):
        serve()
    [refused] = logged(server_log(data_dir), "schema_mismatch")
    assert refused["reason"].endswith("missing problem_tags; extra none")
    assert undone(data_dir) == ["pool", "data_dir_lock"]
    assert db_module._pool is None
    settled_invariants(sysdb.app_url)  # db/invariants.sql does not read problem_tags


@pytest.mark.parametrize(("table", "column"), [("jobs", "language"), ("attempts", "peak_ram_mib"),
                                               ("users", "name"), ("users", "status"), ("jobs", "sitting_id")])
def test_a_database_made_before_a_column_is_refused_and_told_the_fix(serve: Serve, sysdb: SysDb, data_dir: Path, table: str,
                                                               column: str):
    """D-321: catches a server that starts on an older database and then fails every submit, or every ending."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {} CASCADE").format(sql.Identifier(table), sql.Identifier(column)))
    with pytest.raises(StartFailed):
        serve()
    [refused] = logged(server_log(data_dir), "schema_mismatch")
    assert refused["reason"] == (f"the database is older than this server: missing column {table}.{column}; "
                                 "rebuild it with scripts/reset_db")
    assert undone(data_dir) == ["pool", "data_dir_lock"]


def test_a_database_made_before_the_accounts_slice_is_told_the_fix(serve: Serve, sysdb: SysDb, data_dir: Path):
    """E4-10: catches the owner's own database answered with a list of missing tables and no word on what to do."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        conn.execute("DROP TABLE account_events, personal_codes, class_members, classes CASCADE")
        conn.execute("ALTER TABLE users DROP COLUMN name, DROP COLUMN status CASCADE")
    with pytest.raises(StartFailed):
        serve()
    [refused] = logged(server_log(data_dir), "schema_mismatch")
    assert refused["reason"] == ("the database is older than this server: missing column users.name, users.status; "
                                 "rebuild it with scripts/reset_db")


def test_a_second_instance_is_refused(serve: Serve, sysdb: SysDb, data_dir: Path):
    """Catches a second server on one database: two would admit against one capacity and recover each other's live
    jobs. The lock is let go at the stop."""
    with psycopg.connect(sysdb.app_url, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (INSTANCE_LOCK_KEY,))
        with pytest.raises(StartFailed):
            serve()
    [refused] = logged(server_log(data_dir), "instance_locked")
    assert (refused["level"], refused["step"]) == ("ERROR", "instance_lock")
    assert undone(data_dir) == ["pool", "data_dir_lock"]
    assert lock_free(sysdb.app_url)
    served = serve()  # the other server gone, this one starts
    assert not lock_free(sysdb.app_url, within_s=1)
    served.stop()
    assert lock_free(sysdb.app_url)
    settled_invariants(sysdb.app_url)


def test_a_second_server_on_one_data_dir_is_refused(serve: Serve, sysdb: SysDb, data_dir: Path,
                                                    capsys: pytest.CaptureFixture[str]):
    """Catches two servers on one DATA_DIR, which the database's lock misses when they use two databases: the
    second's reconciliation would remove the first's queued payloads (C-1b's security review, finding 6; the owner's
    answer of 2026-12-06). The second is refused before its pool, the first goes on, and the lock goes at the stop."""
    first = serve()
    with pytest.raises(StartFailed):
        serve()
    assert f"start refused: another server uses {data_dir}" in capsys.readouterr().err
    with first.client() as client:
        assert login(client, STUDENT, STUDENT_PASSWORD)  # the first still answers
    first.stop()
    serve().stop()  # the lock let go at the stop
    settled_invariants(sysdb.app_url)


def test_a_docker_that_cannot_run_the_sandboxes_is_refused(serve: Serve, config: Config, sysdb: SysDb, data_dir: Path):
    """E1-3's design 7: the runner step refuses the start, naming the fix, before anything of E1 runs."""
    with pytest.raises(StartFailed):
        serve(dataclasses.replace(config, sandbox_backend="docker", sandbox_image="Not An Image"))
    [refused] = logged(server_log(data_dir), "sandbox_unavailable")
    assert refused["step"] == "runner" and "'Not An Image' is no image name" in refused["reason"]
    assert undone(data_dir) == ["instance_lock", "pool", "data_dir_lock"]
    assert lock_free(sysdb.app_url) and db_module._pool is None
    settled_invariants(sysdb.app_url)


class Docked(FakeRunner):
    """DockerRunner as main builds it, on FakeRunner: Docker answers, and docker info describes 8 CPUs and 16 GiB."""
    info: dict[str, Any] = {"NCPU": 8, "MemTotal": 16 << 30, "CgroupVersion": "2"}

    def __init__(self, config: Config, clock: Clock) -> None:
        super().__init__(clock)

    def check(self) -> dict[str, Any]:
        return dict(self.info)


def test_on_docker_the_capacity_is_set_after_the_sandboxes_and_before_the_rebuild(serve: Serve, config: Config,
                                                                                   sysdb: SysDb, data_dir: Path,
                                                                                   monkeypatch: pytest.MonkeyPatch):
    """Design 13: the seed's S0 becomes docker info's machine less the headrooms, after the reconciliation and the
    sandboxes step and before E2's rebuild and the loops, in one capacity_applied line; the GPUs go with GPU_MODE none.
    8 CPUs: 8,000 less 2,000. 16 GiB: 16,384 MiB less 1,024, and less 2,048 more if Docker shared this OS."""
    monkeypatch.setattr(main_module, "DockerRunner", Docked)
    served = serve(dataclasses.replace(config, sandbox_backend="docker"))
    log = server_log(data_dir)
    [started] = logged(log, "server_started")
    assert list(started["steps"]) == STARTED_DOCKER
    [applied] = logged(log, "capacity_applied")
    ram = 16384 - 1024 - (2048 if applied["shared"] else 0)
    assert [(row["kind"], row["total"]) for row in applied["rows"]] == [("cpu", 6000), ("ram", ram)]
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_docker_machine_too_small_for_one_judge_job_is_refused(serve: Serve, config: Config, sysdb: SysDb,
                                                                 data_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """Design 13: a total of 0 or less refuses the start at the capacity step, which then undoes every step before it;
    the seed's capacity stays as it was."""
    monkeypatch.setattr(main_module, "DockerRunner", Docked)
    monkeypatch.setattr(Docked, "info", {"NCPU": 2, "MemTotal": 16 << 30, "CgroupVersion": "2"})
    with pytest.raises(StartFailed):
        serve(dataclasses.replace(config, sandbox_backend="docker"))
    [refused] = logged(server_log(data_dir), "capacity_refused")
    assert refused["step"] == "capacity" and refused["reason"].startswith("cpu total 0 millicores")
    assert undone(data_dir) == ["recovery", "e1", "hub", "liveness_pool", "instance_lock", "pool", "data_dir_lock"]
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        assert conn.execute("SELECT kind, total FROM resources ORDER BY resource_id").fetchall() == [
            ("cpu", 32000), ("ram", 131072), ("gpu", 16384), ("gpu", 16384)]
    settled_invariants(sysdb.app_url)


def test_an_unreadable_invariants_file_stops_the_start(serve: Serve, sysdb: SysDb, data_dir: Path, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch):
    """E4-7's ruling: the reconciliation that cannot run both invariant queries does not let the server start."""
    monkeypatch.setattr(recovery_module, "_INVARIANTS_SQL", tmp_path / "missing.sql")
    with pytest.raises(StartFailed):
        serve()
    assert len(logged(server_log(data_dir), "reconcile_failed")) == 1
    [failed] = logged(server_log(data_dir), "start_failed")
    assert failed["step"] == "reconcile"
    assert undone(data_dir) == ["recovery", "e1", "hub", "liveness_pool", "instance_lock", "pool", "data_dir_lock"]
    settled_invariants(sysdb.app_url)  # tests.helpers reads db/invariants.sql itself


def test_the_start_order_with_the_port_closed_until_it_ends(serve: Serve, sysdb: SysDb, data_dir: Path,
                                                            monkeypatch: pytest.MonkeyPatch):
    """Catches E2's rebuild before the reconciliation's requeues, the hub started after the reconciliation (whose
    alerts staff must get), a loop started before either, and a port that takes requests while the reconciliation
    runs (FR-14: nothing is admitted or submitted before every old job is reconciled)."""
    calls: list[str] = []

    def record(name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def recorded(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return call(*args, **kwargs)
        return recorded

    entered, release = threading.Event(), threading.Event()
    real_reconcile = main_module.reconcile

    def held_reconcile(*args: Any, **kwargs: Any) -> Any:
        calls.append("reconcile")
        entered.set()
        assert release.wait(60)
        return real_reconcile(*args, **kwargs)

    for name, attribute in (("pool", "init_pool"), ("schema", "check_schema"), ("instance_lock", "take_instance_lock"),
                            ("liveness_pool", "open_liveness_pool"), ("install", "install")):
        monkeypatch.setattr(main_module, attribute, record(name, getattr(main_module, attribute)))
    monkeypatch.setattr(main_module, "reconcile", held_reconcile)
    for name, owner, attribute in (("hub", Hub, "start"), ("sandboxes", E1Service, "remove_leftovers"),
                                   ("rebuild", E2Service, "rebuild"), ("admission", AdmissionLoop, "start"),
                                   ("sittings", SittingSweep, "start"), ("sweep", LivenessSweep, "start"),
                                   ("watchdog", Watchdog, "start")):
        monkeypatch.setattr(owner, attribute, record(name, getattr(owner, attribute)))
    port = free_port()
    served = serve(start=False, port=port)
    served.thread.start()
    assert entered.wait(60)
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=10).close()
    release.set()
    wait_for(lambda: served.server.started, 60, "the end of the startup")
    socket.create_connection(("127.0.0.1", port), timeout=10).close()
    assert calls == ["pool", "schema", "instance_lock", "liveness_pool", "install", "hub", "reconcile", "sandboxes",
                     "rebuild", "admission", "sittings", "sweep", "watchdog"]
    [started] = logged(server_log(data_dir), "server_started")
    assert list(started["steps"]) == STARTED
    unchecked = logged(server_log(data_dir), "data_dir_owner_unchecked")
    assert len(unchecked) == (1 if sys.platform == "win32" else 0)
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_failed_step_is_undone_in_reverse(serve: Serve, sysdb: SysDb, data_dir: Path,
                                            monkeypatch: pytest.MonkeyPatch):
    """Catches a start that fails late and leaves the pools open, the lock held or a thread running."""
    def refuse(self: LivenessSweep) -> None:
        raise RuntimeError("the sweep cannot start")

    monkeypatch.setattr(LivenessSweep, "start", refuse)
    served = serve(start=False)
    with pytest.raises(StartFailed):
        served.start()
    [failed] = logged(server_log(data_dir), "start_failed")
    assert failed["step"] == "loops" and "the sweep cannot start" in failed["error"]
    assert undone(data_dir) == ["admission", "sittings", "recovery", "e1", "hub", "liveness_pool", "instance_lock",
                                "pool", "data_dir_lock"]
    running = served.running
    assert running.admission is not None and not running.admission.is_alive()
    assert running.recovery.kept() == {} and not running.recovery.submit_pass(lambda: None)  # closed
    assert lock_free(sysdb.app_url) and db_module._pool is None
    settled_invariants(sysdb.app_url)


def test_the_stop_order(serve: Serve, sysdb: SysDb, data_dir: Path):
    """Catches a stop that closes the liveness pool or the main pool while E1's supervisors may still use them, or
    leaves a supervisor or the lock behind. A running job is left as a crash leaves it, for the next start."""
    served = serve()
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        job_id = submitted(submit(client, token, "code_run", "sleep.c", SLEEP_C))  # 5 s, the Run's cap an input
    wait_for(lambda: state_of(job_id) == "running", 30, "the job's start")
    served.stop()
    log = server_log(data_dir)
    [stopped] = logged(log, "server_stopped")
    assert list(stopped["steps"]) == STOPPED
    assert [line["abandoned"] for line in logged(log, "e1_shutdown")] == [[job_id]]
    assert not [line for event in ("e1_shutdown_timeout", "stop_failed", "stop_late")
                for line in logged(log, event)]
    assert served.running.e1.supervised() == []
    assert lock_free(sysdb.app_url) and db_module._pool is None
    with pool_on(sysdb.app_url):
        assert state_of(job_id) == "running"  # nothing written at the stop: the next start reconciles it
    again = serve()
    wait_for(lambda: finished(job_id), 60, "the job's end after the restart")
    again.stop()
    settled_invariants(sysdb.app_url)


# --- the instance lock and its connection (C-1c, D-363) ------------------------------------------------------------------

HOLDERS = """SELECT l.pid FROM pg_locks l JOIN pg_database d ON d.oid = l.database
             WHERE l.locktype = 'advisory' AND l.granted AND d.datname = current_database()"""


@pytest.fixture
def owner(sysdb: SysDb) -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """A connection of the database's owner, beside the server's."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def relay(sysdb: SysDb) -> Iterator[Relay]:
    made = Relay(sysdb.app_url)
    yield made
    made.close()


def holders(owner: psycopg.Connection[tuple[Any, ...]]) -> list[int]:
    return [pid for (pid,) in owner.execute(HOLDERS).fetchall()]


@pytest.mark.parametrize("how", ["ended", "silent"])
def test_a_lock_whose_connection_is_gone_is_taken_again(relay: Relay, sysdb: SysDb, json_log: Path, how: str,
                                                        owner: psycopg.Connection[tuple[Any, ...]],
                                                        monkeypatch: pytest.MonkeyPatch):
    """Catches the alert 'another server uses the database' for this server's own old connection: the database started
    again, or the network went silent, where the database keeps the old connection and the lock with it."""
    monkeypatch.setattr(main_module, "LOCK_ANSWER_S", 1.0)
    lock = InstanceLock(relay.url)
    try:
        assert abs((lock.check() - datetime.now(UTC)).total_seconds()) < 60
        [before] = holders(owner)
        if how == "ended":
            owner.execute("SELECT pg_terminate_backend(%s, 5000)", (before,))
        else:
            relay.mute()
        assert abs((lock.check() - datetime.now(UTC)).total_seconds()) < 60
        [after] = holders(owner)
        assert after != before and not lock.lost
        [line] = logged(json_log, "instance_lock_retaken")
        assert (line["level"], line["ended_old"]) == ("WARNING", how == "silent")
        lock.check()
        assert holders(owner) == [after]
    finally:
        lock.close()
    assert lock_free(sysdb.app_url)


def test_a_lock_that_another_server_took_is_lost_until_that_one_ends(sysdb: SysDb, json_log: Path,
                                                                     owner: psycopg.Connection[tuple[Any, ...]]):
    """Catches a second server on the database unseen, one that this server throws out, and an alert that never ends."""
    lock = InstanceLock(sysdb.app_url)
    try:
        owner.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (holders(owner),))
        with psycopg.connect(sysdb.app_url, autocommit=True) as other:
            other.execute("SELECT pg_advisory_lock(%s)", (INSTANCE_LOCK_KEY,))
            for _ in range(2):
                lock.check()  # the database answers all the same
                assert lock.lost and holders(owner) == [other.info.backend_pid]
        assert lock_free(sysdb.app_url)
        lock.check()
        assert not lock.lost and len(holders(owner)) == 1
        assert len(logged(json_log, "instance_lock_retaken")) == 1
    finally:
        lock.close()
    assert lock_free(sysdb.app_url)


def test_a_connection_that_only_has_the_old_ones_number_is_left_alone(sysdb: SysDb,
                                                                      owner: psycopg.Connection[tuple[Any, ...]]):
    """Amendment 4: in Docker the database starts again at low process numbers, so the old connection's may be another
    program's by then."""
    lock = InstanceLock(sysdb.app_url)
    try:
        with psycopg.connect(sysdb.app_url, autocommit=True) as other:
            owner.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (holders(owner),))
            assert lock._holder is not None
            lock._holder = (str(other.info.backend_pid).encode(), lock._holder[1])
            lock.check()
            assert not lock.lost and other.execute("SELECT 1").fetchone() == (1,)
    finally:
        lock.close()
    assert lock_free(sysdb.app_url)


def test_a_database_that_is_down_is_an_error_and_the_lock_is_taken_once_it_is_back(
        sysdb: SysDb, owner: psycopg.Connection[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch):
    """Catches a retake tried only once, and one that says all is well while nobody answers."""
    lock = InstanceLock(sysdb.app_url)
    try:
        owner.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (holders(owner),))
        with monkeypatch.context() as patch:
            patch.setattr(main_module.psycopg, "connect", _refused)
            for _ in range(2):
                with pytest.raises(psycopg.OperationalError):
                    lock.check()
            assert not lock.lost
        lock.check()
        assert not lock.lost and len(holders(owner)) == 1
    finally:
        lock.close()


def test_a_retake_that_breaks_halfway_does_not_pass_for_the_lock(sysdb: SysDb,
                                                                 owner: psycopg.Connection[tuple[Any, ...]],
                                                                 monkeypatch: pytest.MonkeyPatch):
    """Catches the new connection kept after an error that is not the database's: it answers, so every later check would
    say that all is well while nobody holds the lock."""
    lock = InstanceLock(sysdb.app_url)
    try:
        owner.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (holders(owner),))
        with monkeypatch.context() as patch:
            patch.setattr(lock, "_take", _broken)
            with pytest.raises(ValueError, match="test: no row"):
                lock.check()
        lock.check()
        assert not lock.lost and len(holders(owner)) == 1
    finally:
        lock.close()


def _broken(*_args: Any) -> None:
    raise ValueError("test: no row")


def _refused(*_args: Any, **_kwargs: Any) -> Any:
    raise psycopg.OperationalError("test: connection refused")


@pytest.mark.parametrize("when", ["connecting", "taken", "answered"])
def test_a_stop_while_the_lock_is_taken_again_leaves_nothing_held(sysdb: SysDb, json_log: Path, when: str,
                                                                  owner: psycopg.Connection[tuple[Any, ...]],
                                                                  monkeypatch: pytest.MonkeyPatch):
    """Catches a close() that finds no connection and goes, after which the check under way takes the lock: the next
    start would be refused."""
    lock = InstanceLock(sysdb.app_url)
    owner.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (holders(owner),))
    entered, release = threading.Event(), threading.Event()
    owned, attribute = {"connecting": (main_module.psycopg, "connect"), "taken": (lock, "_take"),
                        "answered": (lock, "_time")}[when]
    real = getattr(owned, attribute)

    def held(*args: Any, **kwargs: Any) -> Any:
        made = real(*args, **kwargs)
        entered.set()
        assert release.wait(30)
        return made

    monkeypatch.setattr(owned, attribute, held)
    monkeypatch.setattr(main_module, "LOCK_CLOSE_S", 0.2)
    with ThreadPoolExecutor(1) as pool:
        checking = pool.submit(lock.check)
        assert entered.wait(30)
        assert lock.close() is False
        assert len(logged(json_log, "instance_lock_stop_late")) == 1
        release.set()
        checking.exception(30)
    monkeypatch.undo()
    assert lock_free(sysdb.app_url) and holders(owner) == []
    with pytest.raises(RuntimeError):
        lock.check()


# --- the watchdog on the real server (C-1c) --------------------------------------------------------------------------------

def test_a_watchdog_that_cannot_start_undoes_the_start(serve: Serve, sysdb: SysDb, data_dir: Path,
                                                       monkeypatch: pytest.MonkeyPatch):
    """It starts last, so its failure undoes everything, and the hub does not say that it is silent."""
    def refuse(self: Watchdog) -> None:
        raise RuntimeError("the watchdog cannot start")

    monkeypatch.setattr(Watchdog, "start", refuse)
    served = serve(start=False)
    with pytest.raises(StartFailed):
        served.start()
    [failed] = logged(server_log(data_dir), "start_failed")
    assert failed["step"] == "watchdog"
    assert undone(data_dir) == STOPPED
    assert served.running.hub.watchdog_age() is None
    assert lock_free(sysdb.app_url) and db_module._pool is None
    settled_invariants(sysdb.app_url)


def test_the_watchdog_finds_nothing_on_a_server_that_works(serve: Serve, sysdb: SysDb, data_dir: Path):
    """Catches a check that raises on the real parts, or that finds something on a server where all is well."""
    served = serve()
    dog = served.running.watchdog
    assert dog is not None
    started = dog.last_look()
    with served.client() as client:
        token = login(client, STUDENT, STUDENT_PASSWORD)
        job_id = submitted(submit(client, token, "code_run", "sleep.c", SLEEP_C))
        wait_for(lambda: finished(job_id), 60, "the job's end")
        wait_for(lambda: dog.last_look() >= started + 5, 30, "five looks")
        status = client.get("/api/admin/status", headers=bearer(login(client, ADMIN, ADMIN_PASSWORD))).json()
    # nor does the start: of the demo's evaluations exam 7 is a draft and nobody sits practice evaluation 8 (E2-8)
    assert status["alerts"]["alerts"] == []
    assert status["watchdog_s"] < 3
    served.stop()
    log = server_log(data_dir)
    for event in ("watchdog_alert", "watchdog_check_failed", "watchdog_probe_failed", "watchdog_stop_late", "alert_failed",
                  "instance_lock_retaken"):
        assert logged(log, event) == []
    settled_invariants(sysdb.app_url)


def test_the_watchdog_goes_on_looking_while_e2s_lock_is_held(serve: Serve, sysdb: SysDb, data_dir: Path,
                                                             monkeypatch: pytest.MonkeyPatch):
    """Catches a watchdog that takes the lock whose holder it should report, and one that counts another limiter than the
    one the requests wait for: 45 requests want the lock, so all 40 request threads are busy."""
    monkeypatch.setattr(watchdog_module, "REQUESTS_WAITING_S", 3.0)
    served = serve()
    dog = served.running.watchdog
    assert dog is not None
    with served.client() as client:
        admin = bearer(login(client, ADMIN, ADMIN_PASSWORD))
        looks: set[float] = set()
        with ThreadPoolExecutor(45) as pool:
            with served.running.e2.lock:
                asked = [pool.submit(client.put, "/api/admin/policy", json={"policy": "fcfs"}, headers=admin)
                         for _ in range(45)]
                until = time.monotonic() + 10
                pause = threading.Event()
                while time.monotonic() < until:
                    looks.add(dog.last_look())
                    pause.wait(0.05)
            assert {one.result(30).status_code for one in asked} == {200}
        assert len(looks) >= 9
        shown = client.get("/api/admin/status", headers=admin).json()["alerts"]["alerts"]
    kinds = {entry["kind"] for entry in shown}
    # what waited is not told yet: a wait counts from 12 s after the start on (_recent_counts())
    assert kinds == {"e2_lock_held", "requests_waiting"}
    served.stop()
    assert logged(server_log(data_dir), "watchdog_check_failed") == []
    settled_invariants(sysdb.app_url)
