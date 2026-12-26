"""The startup's checks as units (slice C-1b): the 16 tables, DATA_DIR's rule on any OS, the open-files step on a fake
resource module, the DATABASE_URL refusal, main()'s exit code for a bad setting and create_app()'s seams. The checks
inside a real startup are tests/system/test_startup.py's."""
from __future__ import annotations

import os
import re
import stat
import threading
import traceback
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount

import app.main as main_module
from app.config import Config
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.launcher import SubprocessLauncher, ThreadLauncher
from app.e1_execution.sandbox import SandboxError
from app.common.clock import Clock, RealClock
from app.edge import LIMITS
from app.main import (FOLDERS, NOFILE_NEEDED, STATIC_PATH_MAX, TABLES, DataDirLock, StartRefused, _sandbox, _Seams,
                      _Steps, _stop, check_data_dir, check_dsn, check_python, create_app, folder_refusal, main,
                      raise_open_files)
from tests.helpers import ROOT, logged

SECRET = "s3cretPw"  # noqa: S105 (the password of a URL that must never be printed)
UID = 1000


def _stat(mode: int, uid: int = UID) -> os.stat_result:
    return os.stat_result((mode, 0, 0, 1, uid, uid, 0, 0, 0, 0))


def test_the_tables_are_schema_sqls():
    """Catches a table added to db/schema.sql (or dropped) without the startup's check knowing it."""
    names = set(re.findall(r"^CREATE TABLE (\w+) \(", (ROOT / "db" / "schema.sql").read_text(encoding="utf-8"),
                           re.MULTILINE))
    assert names == TABLES and len(TABLES) == 16


@pytest.mark.parametrize(("st", "owner", "refused"), [
    (None, UID, "does not exist"),
    (_stat(stat.S_IFLNK | 0o777), UID, "is a link"),
    (_stat(stat.S_IFREG | 0o600), UID, "is not a folder"),
    (_stat(stat.S_IFDIR | 0o700, uid=0), UID, "is not owned by the server's user"),
    (_stat(stat.S_IFDIR | 0o770), UID, "can be written by other users (chmod go-w"),  # the refusal names the fix
    (_stat(stat.S_IFDIR | 0o707), UID, "can be written by other users (chmod go-w"),
    (_stat(stat.S_IFDIR | 0o755), UID, None),
    (_stat(stat.S_IFDIR | 0o700), UID, None),
    (_stat(stat.S_IFDIR | 0o777, uid=0), None, None),  # Windows: the owner and the bits are NTFS's
    (_stat(stat.S_IFLNK | 0o777), None, "is a link"),
])
def test_the_folder_rule(st: os.stat_result | None, owner: int | None, refused: str | None):
    """Catches a DATA_DIR folder that others can write to, or that is not the server's, passing on POSIX."""
    reason = folder_refusal(Path("data"), st, owner)
    assert (reason is None) if refused is None else (reason is not None and refused in reason)


def test_each_refused_folder_is_named(tmp_path: Path):
    """Catches a check that stops at DATA_DIR itself, or names the wrong folder."""
    for name in FOLDERS[1:]:
        (tmp_path / name).mkdir()
    (tmp_path / FOLDERS[0]).write_bytes(b"")  # a file where a folder belongs
    assert check_data_dir(tmp_path, None) == [f"{tmp_path / FOLDERS[0]} is not a folder"]
    missing = tmp_path / "nowhere"
    assert check_data_dir(missing, None) == [f"{path} does not exist"
                                             for path in (missing, *(missing / name for name in FOLDERS))]


class FakeLimits:
    """The resource module's open-files calls, scripted."""
    RLIMIT_NOFILE: int = 7  # declared int, as the Rlimits protocol's mutable attributes are
    RLIM_INFINITY: int = -1

    def __init__(self, soft: int, hard: int, refuse: bool = False) -> None:
        self.limits = (soft, hard)
        self.refuse = refuse
        self.set: list[tuple[int, int]] = []

    def getrlimit(self, resource: int, /) -> tuple[int, int]:
        assert resource == self.RLIMIT_NOFILE
        return self.limits

    def setrlimit(self, resource: int, limits: tuple[int, int], /) -> None:
        assert resource == self.RLIMIT_NOFILE
        if self.refuse:
            raise ValueError("not allowed")
        self.set.append(limits)
        self.limits = limits


def test_the_open_files_limit_is_raised_to_the_hard_one(json_log: Path):
    """Catches a soft limit left at Linux's usual 1,024, which would cap a full lab long before the edge's cap."""
    limits = FakeLimits(1024, 1048576)
    assert raise_open_files(limits) == 1048576
    assert limits.set == [(1048576, 1048576)]
    assert [(line["soft"], line["hard"]) for line in logged(json_log, "open_files")] == [(1048576, 1048576)]
    assert logged(json_log, "open_files_low") == []


def test_a_low_hard_limit_and_a_refused_raise_are_warned(json_log: Path):
    """Catches a start that says nothing when the limit stays under NOFILE_NEEDED, or stops when setrlimit fails."""
    assert raise_open_files(FakeLimits(1024, 2048)) == 2048
    assert raise_open_files(FakeLimits(1024, 1048576, refuse=True)) == 1024
    assert [line["soft"] for line in logged(json_log, "open_files_low")] == [2048, 1024]
    assert [line["level"] for line in logged(json_log, "open_files_not_raised")] == ["WARNING"]
    assert {line["needed"] for line in logged(json_log, "open_files_low")} == {NOFILE_NEEDED}


def test_the_open_files_the_server_needs_follow_the_edges_caps():
    """Catches a cap on connections raised without the limit that carries it: past it, accepts fail."""
    assert NOFILE_NEEDED == LIMITS.connections_max + LIMITS.refusals_max + 1056 == 5120


def test_an_infinite_hard_limit_raises_the_soft_one_to_what_is_needed(json_log: Path):
    limits = FakeLimits(256, -1)
    assert raise_open_files(limits) == NOFILE_NEEDED
    assert limits.set == [(NOFILE_NEEDED, -1)]
    assert raise_open_files(FakeLimits(-1, -1)) == -1  # infinite already: nothing to raise, nothing to warn
    assert len(logged(json_log, "open_files_low")) == 0


@pytest.mark.parametrize("url", [f"postgresql://orch_app:{SECRET}%zz@localhost:5432/orch",
                                 f"postgresql://orch_app:{SECRET}@[::1:5432/orch"])
def test_a_database_url_that_does_not_parse_is_refused_by_name(url: str):
    """Catches psycopg's message, which quotes the URL with its password, reaching the refusal or its traceback."""
    with pytest.raises(StartRefused) as refused:
        check_dsn(url)
    assert refused.value.reason == "DATABASE_URL does not parse"
    assert SECRET not in "".join(traceback.format_exception(refused.value))


@pytest.mark.parametrize(("platform", "version", "refused"), [
    ("win32", (3, 12), True), ("win32", (3, 14), True), ("win32", (3, 13), False),
    ("linux", (3, 11), False), ("linux", (3, 14), False)])
def test_windows_takes_only_the_python_the_edge_was_checked_with(platform: str, version: tuple[int, int], refused: bool):
    """Catches a server that starts on Windows with a Python whose asyncio the edge's accept loop was never tried on (D-347):
    what fails then is every connection, or the stop. Linux keeps asyncio's own loop."""
    if not refused:
        check_python(platform, version)
        return
    with pytest.raises(StartRefused) as raised:
        check_python(platform, version)
    assert raised.value.event == "python_refused"
    assert "3.13" in raised.value.reason and "%d.%d" % version in raised.value.reason
    assert "\n" not in raised.value.reason


def test_a_bad_setting_exits_2_naming_it(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setenv("ADMISSION_CYCLE_S", "soon")
    with pytest.raises(SystemExit) as exited:
        main(["--port", "8011"])
    assert exited.value.code == 2
    assert "ADMISSION_CYCLE_S" in capsys.readouterr().err


def test_a_ctrl_c_stop_ends_quietly(monkeypatch: pytest.MonkeyPatch):
    """Catches main() letting out the KeyboardInterrupt that uvicorn raises again after its graceful stop on Ctrl+C:
    every stop would end with a traceback after server_stopped. uvicorn.run() swallows it; main() runs Server.run()."""
    ran: list[bool] = []
    before = threading.excepthook

    def interrupted(self: uvicorn.Server, sockets: object = None) -> None:
        ran.append(threading.excepthook is not before)  # a thread that dies is in server.log while the server runs (C-1c)
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn.Server, "run", interrupted)
    try:
        main(["--port", "8011"])  # returns, so the interpreter exits 0
    except KeyboardInterrupt:  # caught here, or pytest would take it for the user's and stop the run
        pytest.fail("main() let the KeyboardInterrupt out: a traceback at every Ctrl+C stop")
    assert ran == [True]


def test_a_port_out_of_range_is_refused(capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as exited:
        main(["--port", "70000"])
    assert exited.value.code == 2
    assert "must be a port number" in capsys.readouterr().err


def test_create_app_mounts_web_only_when_it_exists(tmp_path: Path):
    """Catches a mount of a missing folder, whose every other path would answer 500, and FastAPI's docs routes."""
    config = Config(data_dir=tmp_path, sandbox_backend="fake")
    bare = create_app(config, web=tmp_path / "web")
    assert not [route for route in bare.routes if isinstance(route, Mount)]
    assert {route.path for route in bare.routes if isinstance(route, APIRoute)}.isdisjoint(
        {"/docs", "/redoc", "/openapi.json"})
    (tmp_path / "web").mkdir()
    pages = create_app(config, web=tmp_path / "web")
    mounts = [route for route in pages.routes if isinstance(route, Mount)]
    assert [(mount.path, mount.name) for mount in mounts] == [("", "web")]
    assert pages.routes[-1] is mounts[0]  # after every API route, so the API is matched first


def test_a_launcher_comes_with_its_runner(tmp_path: Path):
    clock = RealClock()
    with pytest.raises(ValueError, match="runner"):
        create_app(Config(data_dir=tmp_path), launcher=ThreadLauncher(FakeRunner(clock), clock))


class Answering:
    """DockerRunner as main builds it, whose check() gives this docker info."""

    def __init__(self, config: Config, clock: Clock) -> None:
        self.config = config

    def check(self) -> dict[str, Any]:
        return {"NCPU": 4, "MemTotal": 8 << 30, "CgroupVersion": "2"}


class Silent(Answering):
    def check(self) -> dict[str, Any]:
        raise SandboxError("Docker does not answer: start Docker Desktop, or the Docker service on Linux")


def test_docker_comes_checked_with_its_info_and_the_subprocess_launcher(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch):
    """E1-3's design 7: on docker the runner is checked, its docker info kept for the capacity step (design 13), and
    every worker child handed the server's own DATA_DIR and SANDBOX_IMAGE (worker_env), even for a Config built in
    code. fake keeps FakeRunner with the thread launcher, and no docker info."""
    monkeypatch.setattr(main_module, "DockerRunner", Answering)
    config = Config(data_dir=tmp_path, sandbox_image="judge-c:2")
    docker = _sandbox(_Seams(config, RealClock(), None, None))
    assert isinstance(docker.runner, Answering) and docker.runner.config is config
    assert docker.info == {"NCPU": 4, "MemTotal": 8 << 30, "CgroupVersion": "2"}
    assert isinstance(docker.launcher, SubprocessLauncher) and docker.launcher._env is not None
    assert {name: docker.launcher._env[name] for name in ("DATA_DIR", "SANDBOX_IMAGE")} == {
        "DATA_DIR": str(tmp_path.resolve()), "SANDBOX_IMAGE": "judge-c:2"}
    fake = _sandbox(_Seams(Config(data_dir=tmp_path, sandbox_backend="fake"), RealClock(), None, None))
    assert isinstance(fake.runner, FakeRunner) and isinstance(fake.launcher, ThreadLauncher) and fake.info is None


def test_a_docker_that_cannot_run_the_sandboxes_refuses_the_start_naming_the_fix(tmp_path: Path,
                                                                                 monkeypatch: pytest.MonkeyPatch):
    """Design 7: a setting DockerRunner refuses, and any refusal of its check() (Docker silent, cgroup version 1, the
    image not built, GPU_MODE=nvidia: test_docker_runner.py covers each), end the start as sandbox_unavailable with
    the runner's own words, which name the fix."""
    with pytest.raises(StartRefused) as refused:
        _sandbox(_Seams(Config(data_dir=tmp_path, sandbox_image="Not An Image"), RealClock(), None, None))
    assert refused.value.event == "sandbox_unavailable" and "'Not An Image' is no image name" in refused.value.reason
    monkeypatch.setattr(main_module, "DockerRunner", Silent)
    with pytest.raises(StartRefused) as refused:
        _sandbox(_Seams(Config(data_dir=tmp_path), RealClock(), None, None))
    assert refused.value.event == "sandbox_unavailable"
    assert refused.value.reason.startswith("Docker does not answer: start Docker Desktop")


def test_a_long_static_path_is_refused_before_its_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches the static lookup run on a path of any length (C-1b's security review, finding 1): Starlette resolves
    each path with os.path.realpath, which lstats every prefix, so a 64 KiB path costs about 32,000 lstats and 1 GiB
    copied in a thread of the API's pool, for anyone without a token. Counted, not timed (D-156): a path over
    STATIC_PATH_MAX never reaches realpath, and one at it still does (its answer may be a 404 or, on Windows past
    MAX_PATH, a 500, which this does not judge)."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_bytes(b"<p>page</p>")
    resolved: list[int] = []
    real = os.path.realpath

    def counting(path: Any, *args: Any, **kwargs: Any) -> Any:
        resolved.append(len(os.fspath(path)))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", counting)
    client = TestClient(create_app(Config(data_dir=tmp_path, sandbox_backend="fake"), web=web),
                        raise_server_exceptions=False)
    page = client.get("/")
    assert (page.status_code, page.text) == (200, "<p>page</p>") and resolved  # the counter sees the lookups
    resolved.clear()
    client.get("/" + "b" * (STATIC_PATH_MAX - 1))  # the route path at the cap: looked up
    assert resolved
    resolved.clear()
    for over in ("/" + "b" * STATIC_PATH_MAX, "/" + "a/" * 2000):  # one past the cap; 4,001 characters
        assert client.get(over).status_code == 404
    assert resolved == []


def test_a_stop_step_does_not_wait_for_the_requests_threads():
    """Catches the stop's steps on anyio's default limiter, shared with the requests' threads (C-1b's security review,
    finding 8): with its tokens all held by requests still running, no step of the stop could begin, and "each step
    bounded" would not hold."""
    async def stopping() -> list[str]:
        ran: list[str] = []
        shared = anyio.to_thread.current_default_thread_limiter()
        shared.total_tokens = 1
        held, done = anyio.Event(), anyio.Event()

        async def request() -> None:  # still running, holding the one token, as 40 requests would hold all 40
            async with shared:
                held.set()
                await done.wait()

        async with anyio.create_task_group() as group:
            group.start_soon(request)
            await held.wait()
            try:
                with anyio.fail_after(5):
                    await _stop(_Steps(), "e1", lambda: ran.append("e1"))
            finally:
                done.set()
        return ran

    assert anyio.run(stopping) == ["e1"]


EVERY_ADDRESS = "0.0.0.0"  # noqa: S104 (only handed to main(), whose Server.run is replaced)


@pytest.mark.parametrize(("backend", "host", "refused"), [
    ("fake", EVERY_ADDRESS, True), ("fake", "192.168.1.10", True), ("fake", "::", True), ("fake", "lab-pc", True),
    ("fake", "127.0.0.1", False), ("fake", "127.0.0.2", False), ("fake", "::1", False), ("fake", "localhost", False),
    ("docker", EVERY_ADDRESS, False),  # main() lets it by; the lifespan checks Docker (E1-3's design 7)
])
def test_fake_serves_loopback_only(backend: str, host: str, refused: bool, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]):
    """Catches a server on FakeRunner reachable from the LAN: its print-expected marker copies each test case's
    expected output, so one comment in a Submit gets Accepted (C-1b's security review, finding 4; the owner's answer
    of 2026-12-06: exit 2 naming SANDBOX_BACKEND)."""
    ran: list[str] = []

    def run(self: uvicorn.Server, sockets: object = None) -> None:
        ran.append(self.config.host)

    monkeypatch.setenv("SANDBOX_BACKEND", backend)
    monkeypatch.setattr(uvicorn.Server, "run", run)
    if refused:
        with pytest.raises(SystemExit) as exited:
            main(["--host", host, "--port", "8011"])
        assert (exited.value.code, ran) == (2, [])
        assert "SANDBOX_BACKEND=fake" in capsys.readouterr().err
    else:
        main(["--host", host, "--port", "8011"])
        assert ran == [host]


def test_one_data_dir_lock_at_a_time(tmp_path: Path):
    """Catches two servers sharing one DATA_DIR, even on two databases: the second's reconciliation would remove the
    first's queued payloads (C-1b's security review, finding 6; the owner's answer of 2026-12-06). The lock is the
    OS's, so a crashed server's goes with its process."""
    first = DataDirLock(tmp_path)
    with pytest.raises(StartRefused) as refused:
        DataDirLock(tmp_path)
    assert refused.value.event == "data_dir_locked" and str(tmp_path) in refused.value.reason
    first.release()
    first.release()  # a second release is harmless
    DataDirLock(tmp_path).release()  # free again
    assert (tmp_path / "server.lock").is_file()
