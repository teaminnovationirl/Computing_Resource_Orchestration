"""server.log as configure() routes it (slice C-1b; Q1-05, D-184, E47-SF-1): uvicorn's own lines reach it as JSON
lines, as a failed startup's traceback must, and the file rotates."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import app.common.logging as logging_module
from app.common.clock import FakeClock
from app.common.logging import PEER_WARNING_S, WINDOW_LINES, configure, log, unwritten, wait_written
from tests.helpers import logged, reset_logging


def test_uvicorns_lines_reach_server_log(json_log: Path):
    """Catches uvicorn's logger left out: a failed startup's traceback would reach only uvicorn's stderr."""
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.info("Started server process [%d]", 42)
    try:
        raise RuntimeError("the lifespan failed")
    except RuntimeError:
        uvicorn_log.exception("Exception in 'lifespan' protocol")
    assert [line["level"] for line in logged(json_log, "Started server process [42]")] == ["INFO"]
    [failed] = logged(json_log, "Exception in 'lifespan' protocol")
    assert failed["level"] == "ERROR" and "the lifespan failed" in failed["traceback"]


def test_asyncios_errors_reach_server_log(json_log: Path):
    """Catches asyncio's logger left out: an exception in a callback of the edge would reach only the console, where no one
    looks. Its lines below WARNING stay out."""
    asyncio_log = logging.getLogger("asyncio")
    asyncio_log.info("Using proactor: IocpProactor")
    asyncio_log.error("Exception in callback planted()")
    assert logged(json_log, "Using proactor: IocpProactor") == []
    assert [line["level"] for line in logged(json_log, "Exception in callback planted()")] == ["ERROR"]


def test_a_fault_that_a_peer_repeats_cannot_flood_server_log(tmp_path: Path):
    """Catches asyncio's lines without a limit (the security review of C-1a's step 5): a fault that a client can cause
    again and again is a traceback each time, and the login lines leave the log with it. Each fault is written at most once
    in PEER_WARNING_S, with the number held back since; the next fault, and asyncio's lines without one, have their own."""
    clock = FakeClock(1000.0)
    configure(tmp_path, clock=clock)
    asyncio_log = logging.getLogger("asyncio")

    def fault(n: int, error: type[Exception]) -> None:
        try:
            raise error(f"connection {n}")
        except Exception:  # noqa: BLE001 (what asyncio does with a callback's error)
            asyncio_log.exception("Exception in callback planted(<socket %d>)\nhandle: <Handle %d>" % (n, n))

    try:
        for n in range(500):
            fault(n, RuntimeError)
        fault(500, OSError)
        for _ in range(3):
            asyncio_log.warning("socket.send() raised exception.")
        clock.advance(PEER_WARNING_S)
        fault(501, RuntimeError)
    finally:
        reset_logging()
    lines = [json.loads(line) for line in (tmp_path / "logs" / "server.log").read_text(encoding="utf-8").splitlines()]
    assert [(line.get("error"), line.get("held_back")) for line in lines] == [
        ("RuntimeError: connection 0", None), ("OSError: connection 500", None), (None, None),
        ("RuntimeError: connection 501", 499)]


def test_psycopgs_quiet_level_is_set_and_restored(tmp_path: Path):
    """Catches configure() relying on psycopg's own WARNING, which psycopg sets only at import and only while the level
    is NOTSET: once a reset left it NOTSET (as reset_logging() did), the pool's INFO line for every connection it
    hands out followed the root logger into server.log."""
    library = logging.getLogger("psycopg")
    library.setLevel(logging.NOTSET)  # as a reset leaves it
    try:
        configure(tmp_path)
        configured = library.level
    finally:
        reset_logging()
    restored = library.level
    library.setLevel(logging.WARNING)  # psycopg's own, whatever the reset left
    assert (configured, restored) == (logging.WARNING, logging.WARNING)


def test_server_log_rotates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches a log that grows without bound on the lab PC's disk: past LOG_MAX_BYTES it rolls over, and only
    LOG_BACKUPS old files are kept."""
    monkeypatch.setattr(logging_module, "LOG_MAX_BYTES", 2000)
    monkeypatch.setattr(logging_module, "LOG_BACKUPS", 2)
    configure(tmp_path)
    try:
        for n in range(100):
            log.info("filler", n=n, pad="x" * 50)
    finally:
        reset_logging()
    files = {path.name: path for path in (tmp_path / "logs").iterdir()}
    assert sorted(files) == ["server.log", "server.log.1", "server.log.2"]
    assert all(path.stat().st_size <= 2000 for path in files.values())
    newest = [json.loads(line)["n"] for line in files["server.log"].read_text(encoding="utf-8").splitlines()]
    assert newest[-1] == 99


def test_server_log_is_created_for_the_servers_user_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches server.log, and the file each rollover starts, created with the umask's mode (0644 or 0664): its lines
    hold user_ids, addresses and tracebacks, which another account on the lab PC could read (C-1b's security review,
    finding 5). Checked on the mode os.open() is asked for, so it fails on Windows too; on POSIX also on the files."""
    asked: list[tuple[str, int]] = []
    real_open = os.open

    def recording(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        asked.append((os.fspath(path), mode))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", recording)
    monkeypatch.setattr(logging_module, "LOG_MAX_BYTES", 2000)
    configure(tmp_path)
    try:
        for n in range(40):
            log.info("filler", n=n, pad="x" * 50)  # past 2,000 bytes: a rollover starts a new server.log
    finally:
        reset_logging()
    server_log = tmp_path / "logs" / "server.log"
    modes = [mode for path, mode in asked if path == str(server_log)]
    assert len(modes) >= 2 and set(modes) == {0o600}, modes
    if sys.platform != "win32":
        for path in (server_log, server_log.with_name("server.log.1")):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


def test_a_fault_that_repeats_is_written_once_a_minute(tmp_path: Path):
    """Catches a traceback for each request that meets a fault of the server's: whoever finds one could turn server.log
    over with it (C-1a's review 2, finding 1). Another fault has its own line, the next line says how many were held back,
    and an error without a traceback, an alert above all, always passes."""
    clock = FakeClock()
    configure(tmp_path, clock=clock)
    uvicorn_log = logging.getLogger("uvicorn.error")

    def fails(kind: int) -> None:
        try:
            if kind:
                raise ValueError(f"about request {object()!r}")
            raise RuntimeError("another fault")
        except (ValueError, RuntimeError):
            log.exception("api_failed", engine="E4", path="/api/jobs")
            uvicorn_log.error("Exception in ASGI application\n", exc_info=True)

    try:
        for _ in range(50):
            fails(1)
            log.error("stop_not_confirmed", job_id=7)
        fails(0)
        clock.advance(PEER_WARNING_S)
        fails(1)
    finally:
        reset_logging()
    lines = [json.loads(line) for line in (tmp_path / "logs" / "server.log").read_text(encoding="utf-8").splitlines()]
    seen = {event: [(line["error"].split(":")[0], line.get("held_back"), line.get("path")) for line in lines
                    if line["event"] == event] for event in ("api_failed", "Exception in ASGI application\n")}
    assert seen["api_failed"] == [("ValueError", None, "/api/jobs"), ("RuntimeError", None, "/api/jobs"),
                                  ("ValueError", 49, "/api/jobs")]
    assert seen["Exception in ASGI application\n"] == [("ValueError", None, None), ("RuntimeError", None, None),
                                                       ("ValueError", 49, None)]
    assert sum(line["event"] == "stop_not_confirmed" for line in lines) == 50


def test_a_peers_uvicorn_lines_cannot_flood_server_log(tmp_path: Path):
    """Catches uvicorn's per-peer lines reaching server.log at will (C-1b's security review, finding 3): an INFO line
    for each WebSocket handshake with the peer's path and query (up to 8 KiB), a WARNING for each malformed request;
    a loop of either turns 6 x 50 MiB of log over in minutes, login_failed lines with it. The handshake lines are
    dropped (the hub's own are DEBUG, D-119), each WARNING message is written at most once in PEER_WARNING_S with the
    number held back since, and uvicorn's lifecycle lines and ERRORs still pass (E47-SF-1)."""
    clock = FakeClock(1000.0)
    configure(tmp_path, clock=clock)
    uvicorn_log = logging.getLogger("uvicorn.error")
    try:
        for n in range(500):
            uvicorn_log.info('%s - "WebSocket %s" [accepted]', f"10.0.0.{n % 250}:50000", "/ws/events?" + "q" * 8000)
            uvicorn_log.info('%s - "WebSocket %s" 403', "10.0.0.9:50000", "/ws/events")
            uvicorn_log.info('%s - "WebSocket %s" %d', "10.0.0.9:50000", "/ws/events", 404)
            uvicorn_log.warning("Invalid HTTP request received.")
        clock.advance(PEER_WARNING_S - 1)
        uvicorn_log.warning("Invalid HTTP request received.")  # inside the window: held back too
        clock.advance(1)
        uvicorn_log.warning("Invalid HTTP request received.")  # the window over: written, with the 500 held back
        uvicorn_log.warning("Unsupported upgrade request.")  # another message, its own window
        uvicorn_log.info("Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", "http", "127.0.0.1", 8000)
        uvicorn_log.error("Exception in ASGI application\n")
        uvicorn_log.error("Exception in ASGI application\n")
    finally:
        reset_logging()
    lines = [json.loads(line) for line in (tmp_path / "logs" / "server.log").read_text(encoding="utf-8").splitlines()]
    assert [line.get("held_back") for line in lines if line["event"] == "Invalid HTTP request received."] == [None, 500]
    assert [line["event"] for line in lines if line["event"] != "Invalid HTTP request received."] == [
        "Unsupported upgrade request.", "Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)",
        "Exception in ASGI application\n", "Exception in ASGI application\n"]


def in_time(call: Callable[[], object]) -> None:
    """call on a thread of its own; real seconds bound only a failing test, whose call hangs."""
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(30)
    assert not thread.is_alive(), "the call hangs"


@contextlib.contextmanager
def paused_window(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """sys.stdout as a window that takes no output: a pipe, and the descriptor of its other end, which nobody reads yet.
    No fixture: pytest puts its own stdout back between a fixture's set-up and the test. The end is closed before anything
    else is undone, so a write that still hangs fails instead of holding the tests."""
    reader, writer = os.pipe()
    window = open(writer, "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", window)
    try:
        yield reader
    finally:
        monkeypatch.undo()
        os.close(reader)
        in_time(reset_logging)
        with contextlib.suppress(OSError):
            window.close()


def test_a_window_that_takes_no_output_stops_no_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches a paused window (text selected in the old Windows console, or Ctrl+S) that stops every thread that logs,
    and with them the whole server (the incident-thinker's third finding): 5,000 lines return at once and server.log has
    them all. Once the window takes output again it shows the newest lines and says how many it missed."""
    shown = bytearray()
    with paused_window(monkeypatch) as other_end:
        def read() -> None:
            while b'"n": 4999}' not in shown:
                shown.extend(os.read(other_end, 65536))

        configure(tmp_path)
        in_time(lambda: [log.info("filler", n=n) for n in range(5000)])
        assert len(logged(tmp_path / "logs" / "server.log", "filler")) == 5000
        in_time(read)
    seen = [json.loads(line) for line in shown.decode().splitlines()]
    numbers = [line["n"] for line in seen if line["event"] == "filler"]
    missed = sum(line["lines"] for line in seen if line["event"] == "window_lines_missed")
    assert numbers == sorted(numbers) and numbers[-WINDOW_LINES:] == list(range(3000, 5000))
    assert missed == 5000 - len(numbers) > 0


def test_a_window_that_never_takes_output_again_costs_a_stop_one_second(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch):
    """Catches a stop that waits for a paused window for ever: the writer gets WINDOW_STOP_S, once, although its handler
    hangs on four loggers and each of them closes it."""
    waits: list[float | None] = []
    real_join = threading.Thread.join

    def join(self: threading.Thread, timeout: float | None = None) -> None:
        if self.name == "log-window":
            waits.append(timeout)
            timeout = 0.05
        real_join(self, timeout)

    with paused_window(monkeypatch):
        configure(tmp_path)
        in_time(lambda: [log.info("filler", n=n, pad="x" * 100) for n in range(WINDOW_LINES)])
        monkeypatch.setattr(threading.Thread, "join", join)
        in_time(reset_logging)
    assert waits == [logging_module.WINDOW_STOP_S]


def test_a_line_that_cannot_be_written_is_counted_with_its_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                  capsys: pytest.CaptureFixture[str]):
    """Catches a full disk, or an editor that holds server.log open at its rotation, seen by nobody: logging's own answer
    is a traceback on stderr, which a paused window blocks as well. The lines are counted with the last reason, and the
    count stands when lines can be written again."""
    configure(tmp_path)
    try:
        assert unwritten() == (0, "")
        log.info("before")
        [file] = [handler for handler in logging_module.LOGGER.handlers if isinstance(handler, logging.FileHandler)]

        def full(_record: logging.LogRecord) -> bool:
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as patch:
            patch.setattr(file, "shouldRollover", full)
            log.info("lost")
            log.info("lost")
        log.info("after")
        assert unwritten() == (2, "OSError: [Errno 28] No space left on device")
    finally:
        reset_logging()
    assert "Traceback" not in capsys.readouterr().err
    lines = (tmp_path / "logs" / "server.log").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["event"] for line in lines] == ["before", "after"]


def test_wait_written_waits_while_another_thread_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches a disk that hangs in the middle of a write to server.log unseen (disk_silent): wait_written(), which the
    disk's probe calls after it has read the free space, returns only once no write is in progress."""
    configure(tmp_path)
    writing, let_go = threading.Event(), threading.Event()
    [file] = [handler for handler in logging_module.LOGGER.handlers if isinstance(handler, logging.FileHandler)]

    def slow(_record: logging.LogRecord) -> bool:
        writing.set()
        assert let_go.wait(10)
        return False

    monkeypatch.setattr(file, "shouldRollover", slow)
    writer = threading.Thread(target=log.info, args=("slow",))
    waiter = threading.Thread(target=wait_written, daemon=True)
    try:
        wait_written()  # nothing is written: at once
        writer.start()
        assert writing.wait(10)
        waiter.start()
        waiter.join(0.2)
        assert waiter.is_alive()
        let_go.set()
        waiter.join(10)
        assert not waiter.is_alive()
    finally:
        let_go.set()
        writer.join(10)
        reset_logging()
