"""One JSON object per line on stdout and in DATA_DIR/logs/server.log (plan 5.5).

    from app.common.logging import log
    log.info("allocate", job_id=1042, engine="E3", ms=3)
    log.warning("illegal_transition", job_id=1042, to="running")
    log.exception("admission_cycle_failed")  # in an except block: adds error and traceback

Every line has ts, level and event, which no field can overwrite. Until configure() runs (in
tests, for example), the records go to the standard logging tree.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from io import TextIOWrapper, UnsupportedOperation
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Final, TextIO

from app.common.clock import Clock, RealClock

LOGGER: Final = logging.getLogger("orch")
# psycopg and psycopg_pool report what fails beneath the callers (a refused connection, a broken one
# discarded) on this logger, at WARNING; configure() sends it to the same places (D-136) and sets that level itself,
# since psycopg sets it only at import, and only while the level is NOTSET.
LIBRARY: Final = logging.getLogger("psycopg")
# uvicorn's own lines (its start and stop, a failed startup's traceback, a request the app failed); uvicorn logs
# them only to its stderr otherwise (E47-SF-1). Its access log stays off (edge.py).
UVICORN: Final = logging.getLogger("uvicorn.error")
# asyncio's lines at WARNING and above: an exception in a callback of the edge (app/edge.py) above all, which reaches no
# caller. Each fault is written at most once in PEER_WARNING_S, since a client may be able to repeat it (Faults).
ASYNCIO: Final = logging.getLogger("asyncio")
ROUTED: Final = (LOGGER, LIBRARY, UVICORN, ASYNCIO)
# server.log rotates (Q1-05, D-184): at most LOG_BACKUPS old files of LOG_MAX_BYTES each beside it (proposals).
LOG_MAX_BYTES: Final = 50 * 1024 * 1024
LOG_BACKUPS: Final = 5
# uvicorn's lines that any peer can cause at will (C-1b's security review, finding 3), and those of the websockets library,
# which writes to the same logger: their INFO lines for each WebSocket handshake (uvicorn's with the peer's address, path
# and query, up to 8 KiB) are dropped, as the hub keeps its own per-socket lines at DEBUG (D-119); each WARNING message (a
# malformed request, an unsupported upgrade) is written at most once in PEER_WARNING_S, with the number held back since (a
# proposal). So is each fault, a line with a traceback, of uvicorn, of asyncio and of the API (api_failed): a request that
# meets one can be sent again and again (C-1a's review 2, finding 1). uvicorn's lifecycle lines and other ERRORs pass.
_HANDSHAKE: Final = ('%s - "WebSocket ', "connection open", "connection closed", "connection rejected",
                     "HTTP response sent")
PEER_WARNING_S: Final = 60.0
KINDS_MAX: Final = 256
ROTATE_AGAIN_S: Final = 60.0   # after a rotation that somebody's open file stopped (a proposal)
WINDOW_LINES: Final = 2000     # lines that wait for the server's window at most: a proposal of the C-1c plan
WINDOW_STOP_S: Final = 1.0     # what a stop gives the window's writer
_STDERR: Final = "orch-stderr"  # the name of to_stderr()'s handler


class _JsonLines(logging.Formatter):
    """A record as one line of JSON; a traceback stays inside its field."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        fields: dict[str, object] = getattr(record, "fields", {})
        data.update((key, value) for key, value in fields.items() if key not in data)
        if record.exc_info and record.exc_info[1] is not None:
            data.setdefault("error", f"{type(record.exc_info[1]).__name__}: {record.exc_info[1]}")
            data.setdefault("traceback", self.formatException(record.exc_info))
        return json.dumps(data, default=str)


class EventLog:
    """log.<level>(event, **fields): one record per call, the form plan 7.1, 8.3 and 10.6 use."""

    def debug(self, event: str, **fields: object) -> None:
        """Dropped at the INFO level that configure() sets: for lines that would bury the console (D-119)."""
        LOGGER.debug(event, extra={"fields": fields})

    def info(self, event: str, **fields: object) -> None:
        LOGGER.info(event, extra={"fields": fields})

    def warning(self, event: str, **fields: object) -> None:
        LOGGER.warning(event, extra={"fields": fields})

    def error(self, event: str, **fields: object) -> None:
        LOGGER.error(event, extra={"fields": fields})

    def exception(self, event: str, **fields: object) -> None:
        """An error with the exception being handled and its traceback; call it in an except block."""
        LOGGER.exception(event, extra={"fields": fields})


log: Final = EventLog()


class _PrivateLog(RotatingFileHandler):
    """server.log, and the new file each rollover starts, created for the server's user alone (0600 on POSIX): the lines
    hold user_ids, addresses and tracebacks (C-1b's security review, finding 5). A file made before keeps its mode;
    reset_db.sh makes logs/ 700. A line it cannot write (a full disk) is counted in unwritten with the reason, for the
    watchdog's log_not_written (C-1c); logging's own answer, a traceback on stderr, would wait for a paused window with this
    handler's lock held. A file that somebody holds open, which Windows then does not rename, stops only the rotation: the
    lines go on into server.log, and after ROTATE_AGAIN_S it is tried again. logging's own shifts the old files first, so
    each line cost one of them (C-1c's code review, finding 9). not_rotated says why it cannot, "" once it could."""

    def __init__(self, path: Path, clock: Clock) -> None:
        super().__init__(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
        self.unwritten: tuple[int, str] = (0, "")
        self.not_rotated = ""
        self._clock = clock
        self._not_before = float("-inf")  # no rotation until then

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        return self._clock.monotonic() >= self._not_before and bool(super().shouldRollover(record))

    def doRollover(self) -> None:
        """server.log becomes server.log.next, and only then the old files move up and make place for it. What stops in
        between is finished by the next rotation, before it touches server.log; nothing is ever written over but the
        oldest file."""
        if self.stream:
            self.stream.close()
            self.stream = None  # pyright: ignore[reportAttributeAccessIssue] (as logging's own: None while it is closed)
        try:
            self._move_up()
            os.replace(self.baseFilename, f"{self.baseFilename}.next")
            self._move_up()
            self.not_rotated = ""
        except OSError as exc:  # said by the watchdog: a line from here would come back into this handler
            self.not_rotated = f"{type(exc).__name__}: {exc}"
            self._not_before = self._clock.monotonic() + ROTATE_AGAIN_S
        self.stream = self._open()

    def _move_up(self) -> None:
        """Makes server.log.next, if there is one, server.log.1. Done again after a failure it goes on where it stopped."""
        following = f"{self.baseFilename}.next"
        if not os.path.exists(following):
            return
        names = [following, *(f"{self.baseFilename}.{n}" for n in range(1, self.backupCount + 1))]
        gap = next((n for n, name in enumerate(names) if n and not os.path.exists(name)), len(names) - 1)
        for n in range(gap, 0, -1):
            os.replace(names[n - 1], names[n])

    def _open(self) -> TextIOWrapper:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)  # the text layer translates
        return open(os.open(self.baseFilename, flags, 0o600), "a", encoding=self.encoding, errors=self.errors)

    def handleError(self, record: logging.LogRecord) -> None:
        """Called by emit() in its except block, with this handler's lock held."""
        exc = sys.exc_info()[1]
        self.unwritten = (self.unwritten[0] + 1, f"{type(exc).__name__}: {exc}")


class _Window(logging.Handler):
    """The server's window (stdout), written by a daemon thread of its own (C-1c): a window that takes no output (text
    selected in the old Windows console, Ctrl+S) once stopped every thread that logged, and so the server. At most
    WINDOW_LINES lines wait; past them the oldest goes, and a line window_lines_missed says how many are missing where
    they would have stood. server.log has every line either way. The writer writes to a descriptor of its own where the
    stream has one, so a write that hangs holds no lock that Python's exit asks for."""

    def __init__(self, stream: TextIO) -> None:
        super().__init__()
        self._stream = stream
        try:
            self._fd: int | None = os.dup(stream.fileno())
        except (UnsupportedOperation, OSError, ValueError):  # a stream without a descriptor, as a test's
            self._fd = None
        self._changed = threading.Condition(threading.Lock())  # guards the three below, never held across a write
        self._lines: deque[str] = deque()
        self._missed = 0
        self._ended = False
        self._writer = threading.Thread(target=self._write_lines, daemon=True, name="log-window")
        self._writer.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception as exc:  # noqa: BLE001 (server.log counts the same failure; the window says which event it was)
            line = json.dumps({"level": "ERROR", "event": "log_line_failed", "line": str(record.msg),
                               "error": f"{type(exc).__name__}: {exc}"})
        with self._changed:
            if self._ended:
                return
            if len(self._lines) >= WINDOW_LINES:
                self._lines.popleft()
                self._missed += 1
            self._lines.append(line)
            self._changed.notify()

    def show(self, text: str) -> bool:
        """text as a line of its own, in its turn, and in no log; False once the window is closed."""
        with self._changed:
            if self._ended:
                return False
            self._lines.append(text)
            self._changed.notify()
        return True

    def close(self) -> None:
        """Lets the writer write what waits, WINDOW_STOP_S at most. A second call returns at once: configure() and a stop
        close it for each logger that has it."""
        with self._changed:
            first, self._ended = not self._ended, True
            self._changed.notify()
        if first:
            self._writer.join(WINDOW_STOP_S)
        super().close()

    def _write_lines(self) -> None:
        try:
            while True:
                with self._changed:
                    while not self._lines and not self._ended:
                        self._changed.wait()
                    if not self._lines:
                        return
                    missed, self._missed = self._missed, 0
                    line = self._lines.popleft()
                notice = json.dumps({"event": "window_lines_missed", "lines": missed}) + "\n" if missed else ""
                try:
                    self._put(f"{notice}{line}\n")
                except (OSError, ValueError):  # the window was closed; server.log has the line
                    with self._changed:
                        self._missed += missed + 1
                        if self._ended:
                            return
        finally:
            if self._fd is not None:
                os.close(self._fd)

    def _put(self, text: str) -> None:
        if self._fd is None:
            self._stream.write(text)
            self._stream.flush()
            return
        data = text.encode()
        while data:
            data = data[os.write(self._fd, data):]


class Repeats(logging.Filter):
    """Lines that a peer can repeat, each kind written at most once in PEER_WARNING_S on clock; the next one written
    carries held_back, the number dropped since. A subclass's kind() names the kind of a record, None for one that always
    passes."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self._clock = clock
        self._lock = threading.Lock()
        self._written: dict[str, tuple[float, int]] = {}  # kind -> (when last written, how many held back since)

    def kind(self, record: logging.LogRecord) -> str | None:
        raise NotImplementedError

    def filter(self, record: logging.LogRecord) -> bool:
        key, now = self.kind(record), self._clock.monotonic()
        if key is None:
            return True
        with self._lock:
            if len(self._written) >= KINDS_MAX and key not in self._written:
                self._written.clear()
            last = self._written.get(key)
            if last is not None and now - last[0] < PEER_WARNING_S:
                self._written[key] = (last[0], last[1] + 1)
                return False
            self._written[key] = (now, 0)
        if last is not None and last[1]:
            record.__dict__["fields"] = {**getattr(record, "fields", {}), "held_back": last[1]}
        return True


def _fault(record: logging.LogRecord) -> str | None:
    """The exception's type and the line that raised it; None for a record without one."""
    step = record.exc_info[2] if record.exc_info else None
    if record.exc_info is None or step is None:
        return None
    while step.tb_next is not None:
        step = step.tb_next
    return f"{record.exc_info[0]} {step.tb_frame.f_code.co_filename}:{step.tb_lineno}"


class PeerLines(Repeats):
    """uvicorn.error's filter: the per-handshake INFO lines dropped, and a kind is the format string of a WARNING, of which
    uvicorn has a handful, or a fault."""

    def kind(self, record: logging.LogRecord) -> str | None:
        return str(record.msg) if record.levelno == logging.WARNING else _fault(record)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.INFO and str(record.msg).startswith(_HANDSHAKE):
            return False
        return super().filter(record)


class Faults(Repeats):
    """asyncio's filter. Its messages come formatted, with the addresses of objects in them, so a kind is a fault, or the
    message's first words where there is none."""

    def kind(self, record: logging.LogRecord) -> str | None:
        return _fault(record) or str(record.msg)[:30]


class OtherLines(Repeats):
    """The filter of Rest: a kind is a fault, or the logger and the message's first words, since a library may format what
    a peer sent into the message."""

    def kind(self, record: logging.LogRecord) -> str | None:
        return _fault(record) or f"{record.name}: {str(record.msg)[:30]}"


class Rest(logging.Handler):
    """The root logger's: what a library outside ROUTED logs at WARNING and above goes where the server's lines go
    (python_multipart warns of each malformed upload). Without it logging writes it to stderr on the thread that logged,
    which a paused window blocks (C-1c's code review, finding 2)."""

    def __init__(self, handlers: Sequence[logging.Handler], clock: Clock) -> None:
        super().__init__(logging.WARNING)
        self._handlers = handlers
        self.addFilter(OtherLines(clock))

    def emit(self, record: logging.LogRecord) -> None:
        for handler in self._handlers:
            handler.handle(record)


class FailedRequests(Repeats):
    """The filter of the application's own logger: api_failed alone, by its fault. Everything else passes, a job's
    failures and the alerts above all."""

    def kind(self, record: logging.LogRecord) -> str | None:
        return _fault(record) if record.msg == "api_failed" else None


_file: _PrivateLog | None = None  # the server.log that configure() opened last
_window: _Window | None = None    # and its window, None without one


def to_stderr() -> None:
    """For a worker child (app/e1_execution/worker.py), whose stdout is its protocol and whose stderr is its attempt's
    worker.txt: LOGGER's records at WARNING and above go to stderr as the same JSON lines as server.log's, every field
    kept (E13-SR-4, D-288); with no handler they reached it through logging's lastResort as bare event names. Calling it
    again replaces the handler; the logger's level and propagation stay as they are."""
    for old in [handler for handler in LOGGER.handlers if handler.get_name() == _STDERR]:
        LOGGER.removeHandler(old)
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_STDERR)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(_JsonLines())
    LOGGER.addHandler(handler)


@contextmanager
def dead_threads_logged() -> Iterator[None]:
    """While it lasts, a thread that an exception ends is the line thread_died, with its traceback. Python's own answer goes
    to stderr on the dying thread: a paused window blocks it, so a loop that died counted as alive, and the cause stood in
    no file (C-1c's code review, findings 3 and 8)."""
    before = threading.excepthook

    def died(args: threading.ExceptHookArgs) -> None:
        if args.exc_value is not None and not isinstance(args.exc_value, SystemExit):  # which ends a thread quietly
            LOGGER.error("thread_died", exc_info=args.exc_value,
                         extra={"fields": {"thread": args.thread.name if args.thread is not None else None}})

    threading.excepthook = died
    try:
        yield
    finally:
        threading.excepthook = before


def configure(data_dir: Path, clock: Clock | None = None) -> None:
    """Send the records of every logger of ROUTED, and the warnings of any other (Rest), to stdout, through a thread of its
    own (_Window), and to data_dir/logs/server.log as JSON lines, the file rotated past LOG_MAX_BYTES and uvicorn's per-peer
    lines held back on clock (real time unless given); main.py calls this once at startup. Calling it again replaces the
    handlers and the filter."""
    global _file, _window
    used, root = clock if clock is not None else RealClock(), logging.getLogger()
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    for old in [handler for handler in root.handlers if isinstance(handler, Rest)]:
        root.removeHandler(old)
    for logger in ROUTED:
        for old in logger.handlers[:]:
            logger.removeHandler(old)
            old.close()
    for logger, repeats in ((UVICORN, PeerLines), (ASYNCIO, Faults), (LOGGER, FailedRequests)):
        for old_filter in logger.filters[:]:
            if isinstance(old_filter, Repeats):
                logger.removeFilter(old_filter)
        logger.addFilter(repeats(used))
    formatter = _JsonLines()
    _file = _PrivateLog(log_dir / "server.log", used)
    handlers: list[logging.Handler] = [_file]
    _window = _Window(sys.stdout) if sys.stdout is not None else None  # a program without a window (pythonw) has none
    if _window is not None:
        handlers.append(_window)
    for handler in handlers:
        handler.setFormatter(formatter)
        for logger in ROUTED:
            logger.addHandler(handler)
    root.addHandler(Rest(handlers, used))
    for logger in (LOGGER, UVICORN):
        logger.setLevel(logging.INFO)
    for logger in (LIBRARY, ASYNCIO):  # the pool's INFO line for every connection it hands out stays out
        logger.setLevel(logging.WARNING)
    for logger in ROUTED:
        logger.propagate = False


def to_window(text: str) -> bool:
    """Shows text in the server's window and writes it to no file: for the setup code alone (E4-10). False when there is no
    window to show it in."""
    return _window is not None and _window.show(text)


def unwritten() -> tuple[int, str]:
    """How many lines server.log could not take since configure(), and the last reason (C-1c)."""
    return (0, "") if _file is None else _file.unwritten


def not_rotated() -> str:
    """Why server.log could not be rotated at the last try, "" when it could: it grows past its bound meanwhile (C-1c)."""
    return "" if _file is None else _file.not_rotated


def wait_written() -> None:
    """Returns once no thread is writing to server.log, which on a disk that hangs is never: for the thread that asks the
    disk (C-1c), never for one that others wait for."""
    file = _file
    if file is not None:
        file.acquire()
        file.release()
