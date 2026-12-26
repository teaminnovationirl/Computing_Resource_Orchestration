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
from datetime import UTC, datetime
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Final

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
    reset_db.sh makes logs/ 700."""

    def _open(self) -> TextIOWrapper:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)  # the text layer translates
        return open(os.open(self.baseFilename, flags, 0o600), "a", encoding=self.encoding, errors=self.errors)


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


class FailedRequests(Repeats):
    """The filter of the application's own logger: api_failed alone, by its fault. Everything else passes, a job's
    failures and the alerts above all."""

    def kind(self, record: logging.LogRecord) -> str | None:
        return _fault(record) if record.msg == "api_failed" else None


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


def configure(data_dir: Path, clock: Clock | None = None) -> None:
    """Send the records of every logger of ROUTED to stdout and data_dir/logs/server.log as JSON lines, the file
    rotated past LOG_MAX_BYTES and uvicorn's per-peer lines held back on clock (real time unless given); main.py calls
    this once at startup. Calling it again replaces the handlers and the filter."""
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    for logger in ROUTED:
        for old in logger.handlers[:]:
            logger.removeHandler(old)
            old.close()
    for logger, repeats in ((UVICORN, PeerLines), (ASYNCIO, Faults), (LOGGER, FailedRequests)):
        for old_filter in logger.filters[:]:
            if isinstance(old_filter, Repeats):
                logger.removeFilter(old_filter)
        logger.addFilter(repeats(clock if clock is not None else RealClock()))
    formatter = _JsonLines()
    file = _PrivateLog(log_dir / "server.log", maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    for handler in (logging.StreamHandler(sys.stdout), file):
        handler.setFormatter(formatter)
        for logger in ROUTED:
            logger.addHandler(handler)
    for logger in (LOGGER, UVICORN):
        logger.setLevel(logging.INFO)
    for logger in (LIBRARY, ASYNCIO):  # the pool's INFO line for every connection it hands out stays out
        logger.setLevel(logging.WARNING)
    for logger in ROUTED:
        logger.propagate = False
