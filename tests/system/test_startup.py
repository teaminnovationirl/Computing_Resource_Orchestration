"""The lifespan on the real server (plan 12.1, slice C-1b): each refusal, the startup's order with the port closed until
it ends, a failed step undone in reverse, and the stop's order. A refused start ends uvicorn without binding (exit code 3
when run as main()); every refusal leaves no pool, no lock and no thread behind."""
from __future__ import annotations

import dataclasses
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

import app.main as main_module
from app.common import db as db_module
from app.common.clock import Clock
from app.config import Config
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.service import E1Service
from app.e2_scheduling.loop import AdmissionLoop
from app.e2_scheduling.service import E2Service
from app.e4_monitoring import recovery as recovery_module
from app.e4_monitoring.hub import Hub
from app.e4_monitoring.liveness import LivenessSweep
from app.main import INSTANCE_LOCK_KEY
from tests.helpers import logged, reset_logging
from tests.system.support import (SLEEP_C, STUDENT, STUDENT_PASSWORD, Served, StartFailed, SysDb, finished, login,
                                  pool_on, settled_invariants, state_of, submit, submitted, wait_for)

pytestmark = pytest.mark.system
SECRET = "s3cretPw"  # noqa: S105 (the password of a URL that must never be printed)
STARTED = ["data_dir", "data_dir_lock", "logging", "python", "open_files", "pool", "schema", "instance_lock", "runner", "liveness",
           "engines", "hub", "reconcile", "sandboxes", "rebuild", "loops"]
# On docker the capacity is set from docker info after the sandboxes step (E1-3's design 13).
STARTED_DOCKER = [*STARTED[:STARTED.index("rebuild")], "capacity", *STARTED[STARTED.index("rebuild"):]]
STOPPED = ["admission", "sweep", "recovery", "e1", "hub", "liveness_pool", "instance_lock", "pool", "data_dir_lock"]

Serve = Callable[..., Served]


def server_log(data_dir: Path) -> Path:
    return data_dir / "logs" / "server.log"


def lock_free(url: str) -> bool:
    """The instance lock can be taken (and is let go again at once)."""
    with psycopg.connect(url, autocommit=True) as conn:
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (INSTANCE_LOCK_KEY,)).fetchone()
        taken = row is not None and bool(row[0])
        if taken:
            conn.execute("SELECT pg_advisory_unlock(%s)", (INSTANCE_LOCK_KEY,))
    return taken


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


@pytest.mark.parametrize(("table", "column"), [("jobs", "language"), ("attempts", "peak_ram_mib")])
def test_a_database_made_before_c3_is_refused_and_told_the_fix(serve: Serve, sysdb: SysDb, data_dir: Path, table: str,
                                                               column: str):
    """D-321: catches a server that starts on an older database and then fails every submit, or every ending."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(column)))
    with pytest.raises(StartFailed):
        serve()
    [refused] = logged(server_log(data_dir), "schema_mismatch")
    assert refused["reason"] == (f"the database is older than this server: missing column {table}.{column}; "
                                 "rebuild it with scripts/reset_db")
    assert undone(data_dir) == ["pool", "data_dir_lock"]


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
    served = serve()  # the other server gone, this one starts
    assert not lock_free(sysdb.app_url)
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
                                   ("sweep", LivenessSweep, "start")):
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
                     "rebuild", "admission", "sweep"]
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
    assert undone(data_dir) == ["admission", "recovery", "e1", "hub", "liveness_pool", "instance_lock", "pool",
                                "data_dir_lock"]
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
