"""The server (plan 12.1; PRODUCT_SPEC section 9 row 6, slice C-1b): create_app() builds the FastAPI app, its lifespan
starts the engines in plan 12.1's order and stops them in reverse, and main() runs it under uvicorn:

    python -m app.main --host 0.0.0.0 --port 8000

uvicorn binds the port only once the lifespan's startup has ended, so no request arrives before E4's reconciliation
(FR-14) and E2's rebuild; a startup that fails undoes the steps it did and uvicorn exits with code 3 without ever
binding. app/edge.py bounds every connection (C-1a). The watchdog (app/watchdog.py, C-1c) starts last and stops first, so
neither a start nor a stop raises an alert.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import importlib
import ipaddress
import os
import selectors
import shutil
import stat
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, cast

import anyio
import psycopg
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import ExecStatus
from psycopg.rows import TupleRow
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, PathLike
from starlette.types import Scope

import app.e3_allocation as e3
from app.common.clock import Clock, RealClock
from app.common.db import CONNECT_TIMEOUT_S, Troubles, close_pool, init_pool, troubles, tx
from app.common.logging import configure, dead_threads_logged, log, to_window, wait_written
from app.common.ports import Engines, install
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner, worker_env
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.launcher import Launcher, SubprocessLauncher, ThreadLauncher
from app.e1_execution.sandbox import SandboxError, SandboxRunner
from app.e1_execution.service import E1Service
from app.e3_allocation.capacity import CapacityError, load_docker
from app.e2_scheduling.loop import AdmissionLoop
from app.e2_scheduling.sweep import SittingSweep
from app.e2_scheduling.service import E2Service
from app.e4_monitoring.api import E4State
from app.e4_monitoring.api import install as install_api
from app.e4_monitoring.hub import Hub
from app.e4_monitoring.liveness import E4Service, Liveness, LivenessSweep, Pool, open_liveness_pool
from app.e4_monitoring.recovery import GRACE_S, Recovery, RecoveryPass, reconcile
from app.e4_monitoring.setup import new_setup
from app.edge import LIMITS, PYTHON_ON_WINDOWS, Edge, uvicorn_config
from app.watchdog import Disk, Parts, Probe, Seen, Watchdog, checks_of

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

WEB: Final = Path(__file__).resolve().parents[1] / "web"  # the pages; mounted at / once the review page slice adds them
DEFAULT_HOST: Final = "127.0.0.1"  # loopback unless asked: the lab PC passes --host 0.0.0.0
DEFAULT_PORT: Final = 8000
BAD_SETTING: Final = 2  # exit code of a setting Config refuses; uvicorn's own STARTUP_FAILURE is 3
FOLDERS: Final = ("problems", "payloads", "runs", "logs", "spool")  # DATA_DIR's five (PRODUCT_SPEC section 19)
# db/schema.sql's tables; a test reads them from the file, so the two cannot drift apart.
TABLES: Final = frozenset({
    "users", "login_sessions", "workload_types", "lab_sessions", "problems", "problem_tags", "test_cases", "jobs",
    "job_state_history", "attempts", "worker_liveness", "test_results", "resources", "allocations",
    "allocation_items", "allocation_audit", "classes", "class_members", "personal_codes", "account_events",
    "evaluation_problems", "evaluation_languages", "evaluation_classes", "sittings", "evaluation_events"})
# The columns that a database made by an older db/schema.sql lacks (C-3, D-317; E4-10, D-374; E2-8): it is rebuilt, never
# upgraded (D-321).
COLUMNS: Final = frozenset({"jobs.language", "attempts.peak_ram_mib", "users.name", "users.status", "jobs.sitting_id"})
_TABLES_SQL: Final = ("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                      "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')")
_COLUMNS_SQL: Final = ("SELECT c.relname || '.' || a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                       "WHERE c.relnamespace = 'public'::regnamespace AND a.attnum > 0 AND NOT a.attisdropped "
                       "AND c.relname || '.' || a.attname = ANY(%s)")
# One server per database (advisory locks are per database): the key reads "CROSYS01" in ASCII.
INSTANCE_LOCK_KEY: Final = 0x43524F5359533031
# The main pool's bounds (C-1b, approved 2026-12-05): a transaction left open, a statement that hangs and a lock wait
# each end as a database error, which invariant 10 governs; retrying() still retries only 40P01 and 40001. The
# liveness pool keeps its own (decision 7).
MAIN_POOL_OPTIONS: Final = ("-c idle_in_transaction_session_timeout=30s -c statement_timeout=30s "
                            "-c lock_timeout=5s")
# Open files the server may need: the edge's connections, those it is refusing, and 1,056 for the pools' 43, files, pipes
# and workers (C-1a).
NOFILE_NEEDED: Final = LIMITS.connections_max + LIMITS.refusals_max + 1056
# How long the watchdog's probe waits for one answer on the instance lock's connection, in real seconds, and how often it
# looks meanwhile whether the server stops (C-1c, proposals).
LOCK_ANSWER_S: Final = 10.0
LOCK_LOOK_S: Final = 0.5
# Each step of the stop is bounded, in real seconds (plan 12.1's order; proposals).
WATCHDOG_STOP_S: Final = 5.0
LOCK_CLOSE_S: Final = 5.0
ADMISSION_STOP_S: Final = 5.0
SITTINGS_STOP_S: Final = 5.0
SWEEP_STOP_S: Final = 5.0
RECOVERY_STOP_S: Final = 10.0
E1_STOP_S: Final = 10.0
HUB_STOP_S: Final = 5.0
# A static path longer than this is answered 404 before its lookup: Starlette resolves each path with os.path.realpath,
# whose cost grows with the square of the path's length (C-1b's security review, finding 1; a proposal). The pages'
# own paths are a few dozen characters.
STATIC_PATH_MAX: Final = 255
# The pages' types, pinned (D-300); Starlette adds charset=utf-8 to each. Every other type keeps Starlette's guess.
PAGE_TYPES: Final = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
NO_CACHE: Final = "no-cache"
LOCK_FILE: Final = "server.lock"  # DATA_DIR's lock (C-1b's security review, finding 6)
_REAL: Final = RealClock()  # the steps' times, whatever clock the engines run on


class StartRefused(Exception):
    """The server will not start: event names the log line, reason says why, and neither holds a secret."""

    def __init__(self, event: str, reason: str) -> None:
        super().__init__(reason)
        self.event = event
        self.reason = reason


class Rlimits(Protocol):
    """The part of the resource module (POSIX only) that the open-files step uses; tests pass a fake."""
    RLIMIT_NOFILE: int
    RLIM_INFINITY: int

    def getrlimit(self, resource: int, /) -> tuple[int, int]: ...

    def setrlimit(self, resource: int, limits: tuple[int, int], /) -> None: ...


@dataclass(frozen=True)
class _Seams:
    config: Config
    clock: Clock
    runner: SandboxRunner | None
    launcher: Launcher | None


@dataclass
class Running:
    """What the startup built, on app.state.running while the server runs: for the watchdog and for tests."""
    e1: E1Service
    e2: E2Service
    e4: E4Service
    hub: Hub
    liveness: Liveness
    recovery: Recovery
    lock: InstanceLock
    admission: AdmissionLoop | None = None
    sittings: SittingSweep | None = None
    sweep: LivenessSweep | None = None
    watchdog: Watchdog | None = None


def create_app(config: Config | None = None, *, clock: Clock | None = None, runner: SandboxRunner | None = None,
               launcher: Launcher | None = None, web: Path = WEB) -> FastAPI:
    """The app, its settings read now (Config.from_env() unless config is given: a bad one raises ValueError naming
    its variable). FastAPI's docs routes are off, so app.routes holds only declared routes; web is mounted at / only
    when the folder exists (a missing one would answer every other path with a 500). clock, runner and launcher are
    seams for tests: a launcher comes with the runner it was built on; without them the lifespan builds them from
    SANDBOX_BACKEND."""
    cfg = config if config is not None else Config.from_env()
    if launcher is not None and runner is None:
        raise ValueError("create_app(): a launcher comes with the runner it was built on")
    used: Clock = clock if clock is not None else RealClock()
    app = FastAPI(title="Computing Resource Allocation & Utilization Orchestration System", docs_url=None,
                  redoc_url=None, openapi_url=None, lifespan=_lifespan)
    app.state.seams = _Seams(cfg, used, runner, launcher)
    install_api(app, cfg, used)
    if web.is_dir():
        app.mount("/", _Pages(directory=web, html=True), name="web")
    return app


# --- the checks before anything starts ---------------------------------------------------------------------------------

def folder_refusal(path: Path, st: os.stat_result | None, owner: int | None) -> str | None:
    """Why the server refuses the folder at path, given its lstat (None when it does not exist), or None: it must be a
    folder and not a link; with owner (POSIX: the effective uid), owned by owner and writable by no group and no other
    user, since what lies there is the server's alone (payloads, results, the spool, the logs)."""
    if st is None:
        return f"{path} does not exist"
    if stat.S_ISLNK(st.st_mode):
        return f"{path} is a link"
    if not stat.S_ISDIR(st.st_mode):
        return f"{path} is not a folder"
    if owner is not None:
        if st.st_uid != owner:
            return f"{path} is not owned by the server's user"
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return f"{path} can be written by other users (chmod go-w, as scripts/reset_db.sh does)"
    return None


def check_data_dir(data_dir: Path, owner: int | None) -> list[str]:
    """The refusals of DATA_DIR and its five folders, checked before configure() would make logs/."""
    refusals: list[str] = []
    for path in (data_dir, *(data_dir / name for name in FOLDERS)):
        try:
            st: os.stat_result | None = path.lstat()
        except FileNotFoundError:
            st = None
        except OSError as exc:
            refusals.append(f"{path} cannot be read: {exc.strerror}")
            continue
        refusal = folder_refusal(path, st, owner)
        if refusal is not None:
            refusals.append(refusal)
    return refusals


def raise_open_files(limits: Rlimits) -> int:
    """POSIX: the soft limit of open files raised to the hard one, both logged; a WARNING when it stays under
    NOFILE_NEEDED (Linux's usual 1,024 would cap a full lab). A refused raise is logged and the start goes on. Returns
    the soft limit in force."""
    infinite = limits.RLIM_INFINITY
    soft, hard = limits.getrlimit(limits.RLIMIT_NOFILE)
    target = hard if hard != infinite else max(soft, NOFILE_NEEDED)
    if soft != infinite and soft < target:
        try:
            limits.setrlimit(limits.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as exc:
            log.warning("open_files_not_raised", soft=soft, hard=hard, error=str(exc))
        else:
            soft = target
    log.info("open_files", soft=soft, hard=hard)
    if soft != infinite and soft < NOFILE_NEEDED:
        log.warning("open_files_low", soft=soft, needed=NOFILE_NEEDED)
    return soft


def _rlimits() -> Rlimits | None:
    """The resource module, or None where there is none (Windows has no such limit for sockets)."""
    try:
        return cast(Rlimits, importlib.import_module("resource"))
    except ImportError:
        return None


def check_python(platform: str, version: tuple[int, int]) -> None:
    """On Windows the edge accepts connections with parts of asyncio that belong to one version of Python (edge.AcceptLoop):
    with any other the server does not start (D-347). On Linux it uses asyncio's own loop."""
    if platform == "win32" and version != PYTHON_ON_WINDOWS:
        raise StartRefused("python_refused", "on Windows the server needs Python %d.%d, and this is Python %d.%d: make "
                                             ".venv again with that version" % (*PYTHON_ON_WINDOWS, *version))


def check_dsn(url: str) -> None:
    """A DATABASE_URL that does not parse is refused by name, never by value: psycopg's message can quote the URL
    with its password (D-137)."""
    try:
        conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        raise StartRefused("database_url_invalid", "DATABASE_URL does not parse") from None


def check_schema() -> None:
    """Exactly db/schema.sql's tables (plan 12.1) with the columns of COLUMNS (D-321), or the server does not start."""
    with tx("E4") as t:
        found = {name for (name,) in t.execute(_TABLES_SQL).fetchall()}
        columns = {name for (name,) in t.execute(_COLUMNS_SQL, (sorted(COLUMNS),)).fetchall()}
    # first, since an older database lacks newer tables too, and this answer has the fix
    if older := sorted(name for name in COLUMNS - columns if name.partition(".")[0] in found):
        raise StartRefused("schema_mismatch", f"the database is older than this server: missing column "
                                              f"{', '.join(older)}; rebuild it with scripts/reset_db")
    missing, extra = sorted(TABLES - found), sorted(found - TABLES)
    if missing or extra:
        raise StartRefused("schema_mismatch", f"the database does not hold db/schema.sql's {len(TABLES)} tables: "
                                              f"missing {', '.join(missing) or 'none'}; extra {', '.join(extra) or 'none'}")


def take_instance_lock(dsn: str) -> psycopg.Connection[TupleRow]:
    """INSTANCE_LOCK_KEY on a connection of its own, held while the server runs: a second server on this database
    is refused (two would admit against one capacity and recover each other's live jobs)."""
    conn = psycopg.connect(dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
    try:
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (INSTANCE_LOCK_KEY,)).fetchone()
    except BaseException:
        conn.close()
        raise
    if row is None or not row[0]:
        conn.close()
        raise StartRefused("instance_locked", "another server runs on this database")
    return conn


class InstanceLock:
    """The instance lock over the server's whole run (C-1c). The watchdog's probe asks on its connection every few seconds;
    one that does not answer, because the database started again or the network went silent, is dropped, and the lock is
    taken again on a new one. The database may still keep the old connection, and the lock with it, so that one is ended
    first. It is known by its process number and its start together: a database that started again may have given the
    number to somebody else (D-363). lost says that another server holds the lock; every check() tries for it again."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._using = threading.Lock()  # by one check(), or close()
        self._closed = False
        self._lost = False
        self._conn: psycopg.Connection[TupleRow] | None = take_instance_lock(dsn)
        self._holder: tuple[bytes, bytes] | None = None  # the last connection of ours that may hold the lock
        try:
            self._holder = self._itself(self._conn)
        except BaseException:
            self._drop()
            raise

    @property
    def lost(self) -> bool:
        return self._lost

    def check(self) -> datetime:
        """The database's clock, asked on the lock's connection, which holds the lock as long as it answers. psycopg.Error
        when the database does not answer on a new connection either; the next check() tries that again."""
        with self._using:
            try:
                return self._check()
            except BaseException:  # whatever it was: a connection kept here would pass for one that holds the lock
                self._drop()
                raise
            finally:
                if self._closed:  # close() came meanwhile and did not wait any longer
                    self._drop()

    def close(self) -> bool:
        """Lets the lock go. A check() under way ends within LOCK_LOOK_S, or with its new connection, and lets go what it
        has by then, so nothing stays held even when this returns False: it did not end within LOCK_CLOSE_S."""
        self._closed = True
        if not self._using.acquire(timeout=LOCK_CLOSE_S):
            log.warning("instance_lock_stop_late", timeout_s=LOCK_CLOSE_S)
            return False
        try:
            self._drop()
        finally:
            self._using.release()
        return True

    def _check(self) -> datetime:
        if self._closed:
            raise RuntimeError("the instance lock is closed")
        why = "the connection had ended"
        if self._conn is not None:
            try:
                if self._lost:
                    self._take(self._conn, "the other server let it go", False)
                return self._time(self._conn)
            except psycopg.Error as exc:
                why = _first_line(exc)
                self._drop()
                if self._closed:
                    raise
        conn = self._conn = psycopg.connect(self._dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
        me, ended = self._itself(conn), False
        if self._holder is not None:
            old = self._answer(conn, b"SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                                     b"WHERE pid = $1::int AND backend_start = $2::timestamptz", *self._holder)
            if old and old[0][0] != b"t":
                raise psycopg.OperationalError("the old connection of the instance lock does not end")
            ended = bool(old)
        self._holder = me
        self._take(conn, why, ended)
        return self._time(conn)

    def _take(self, conn: psycopg.Connection[TupleRow], why: str, ended: bool) -> None:
        [[taken]] = self._answer(conn, b"SELECT pg_try_advisory_lock($1::bigint)", str(INSTANCE_LOCK_KEY).encode())
        self._lost = taken != b"t"
        if not self._lost:
            log.warning("instance_lock_retaken", reason=why, ended_old=ended)

    def _itself(self, conn: psycopg.Connection[TupleRow]) -> tuple[bytes, bytes]:
        [[pid, began]] = self._answer(conn, b"SELECT pid, backend_start FROM pg_stat_activity "
                                            b"WHERE pid = pg_backend_pid()")
        return pid, began

    def _time(self, conn: psycopg.Connection[TupleRow]) -> datetime:
        [[now]] = self._answer(conn, b"SELECT extract(epoch FROM clock_timestamp())")
        return datetime.fromtimestamp(float(now), UTC)

    def _answer(self, conn: psycopg.Connection[TupleRow], query: bytes, *params: bytes) -> list[list[bytes]]:
        """The rows of one statement, within LOCK_ANSWER_S. On libpq's own calls, since psycopg waits for an answer as
        long as it takes and the time limits of a statement are the database's, which a silent network keeps to itself.
        No column asked for here is ever null."""
        pg, rows = conn.pgconn, list[list[bytes]]()
        deadline = _REAL.monotonic() + LOCK_ANSWER_S
        pg.send_query_params(query, params)
        with selectors.DefaultSelector() as answer:
            answer.register(pg.socket, selectors.EVENT_READ)
            while True:
                pg.flush()
                pg.consume_input()
                while not pg.is_busy():
                    result = pg.get_result()
                    if result is None:
                        return rows
                    if result.status != ExecStatus.TUPLES_OK:
                        raise psycopg.OperationalError(result.get_error_message())
                    rows += [[result.get_value(row, column) or b"" for column in range(result.nfields)]
                             for row in range(result.ntuples)]
                left = deadline - _REAL.monotonic()
                if self._closed or left <= 0:
                    raise psycopg.OperationalError("the server stops" if self._closed else
                                                   f"no answer within {LOCK_ANSWER_S:.0f} s")
                answer.select(min(left, LOCK_LOOK_S))

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()


def _first_line(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__qualname__])[0]


class DataDirLock:
    """An OS lock on DATA_DIR/server.lock, held while the server runs (C-1b's security review, finding 6; the owner's
    answer of 2026-12-06): two servers on one DATA_DIR, even on two databases, would remove each other's payloads at
    the reconciliation and write the same runs/<job_id>. The OS lets it go when the process ends, crash or not."""

    def __init__(self, data_dir: Path) -> None:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(data_dir / LOCK_FILE, flags, 0o600)
        try:
            _lock(fd)
        except OSError:
            os.close(fd)
            raise StartRefused("data_dir_locked", f"another server uses {data_dir}") from None
        self._fd: int | None = fd

    def release(self) -> None:
        """Unlocked and closed, once; a second call does nothing."""
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                _unlock(fd)
            finally:
                os.close(fd)


def _lock(fd: int) -> None:
    """Exclusive, without waiting: OSError when another open file holds it (flock and msvcrt both lock per open file,
    so a second lock in one process is refused as well)."""
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class _Pages(StaticFiles):
    """web/ at /: a route path longer than STATIC_PATH_MAX is answered 404 in get_path, before any per-part work, so
    neither realpath nor the API's threads ever see it (C-1b's security review, finding 1). Pages, scripts and the
    stylesheet get fixed types, never the OS's table (D-300: Windows reads it from the registry, and under nosniff a
    script served as text/plain never runs); every file gets Cache-Control: no-cache, so a changed page reaches the
    browser at its next load and an unchanged one costs a 304. A name Windows refuses is a file that is not there
    (D-310)."""

    def get_path(self, scope: Scope) -> str:
        if len(scope["path"]) > STATIC_PATH_MAX:
            raise HTTPException(status_code=404)
        return super().get_path(scope)

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        try:
            return super().lookup_path(path)
        except OSError as exc:
            if exc.errno != errno.EINVAL:  # < > ? * | " and control characters, on Windows
                raise
            return "", None

    def file_response(self, full_path: PathLike, stat_result: os.stat_result, scope: Scope,
                      status_code: int = 200) -> Response:
        pinned = PAGE_TYPES.get(os.path.splitext(full_path)[1].lower())
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result, media_type=pinned)
        response.headers["cache-control"] = NO_CACHE
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response


# --- the lifespan --------------------------------------------------------------------------------------------------

class _Steps:
    """Each step's time in ms, in the order the steps ran (logged by server_started and server_stopped), and the one
    worker thread the stop's steps take turns on: requests still running may hold every token of anyio's default
    limiter, which would hold the stop up past its bounds (C-1b's security review, finding 8)."""

    def __init__(self) -> None:
        self.ms: dict[str, float] = {}
        self.current = ""
        self.limiter = anyio.CapacityLimiter(1)

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        self.current = name
        start = _REAL.monotonic()
        yield
        self.ms[name] = _ms_since(start)


def _ms_since(start: float) -> float:
    return round((_REAL.monotonic() - start) * 1000, 1)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    seams = cast(_Seams, app.state.seams)
    stops = _Steps()
    stack = AsyncExitStack()
    try:
        await _start(app, seams, stack, stops)
    except BaseException:
        await stack.aclose()  # the steps done, undone in reverse
        log.info("start_undone", steps=stops.ms)
        raise
    try:
        yield
    finally:
        await stack.aclose()
        log.info("server_stopped", steps=stops.ms)


async def _start(app: FastAPI, seams: _Seams, stack: AsyncExitStack, stops: _Steps) -> None:
    """Plan 12.1's startup. Each step that leaves something running pushes its stop onto stack, so a failing step
    undoes the steps done, in reverse, and the server's stop runs them in plan 12.1's order: the watchdog, admission, E2's
    sweep and E4's, recovery, E1, the hub, the liveness pool, the instance lock, the main pool, then the DATA_DIR lock."""
    cfg, clock = seams.config, seams.clock
    steps = _Steps()
    started, counted = _REAL.monotonic(), troubles()  # what fails from here on is the watchdog's, though it starts last
    configured = False
    try:
        with steps.step("data_dir"):
            owner = os.geteuid() if sys.platform != "win32" else None
            refusals = check_data_dir(cfg.data_dir, owner)
            if refusals:
                for refusal in refusals:  # logging is not configured yet: stderr is where this goes
                    print(f"start refused: {refusal}", file=sys.stderr)
                raise StartRefused("data_dir_refused", "; ".join(refusals))
        with steps.step("data_dir_lock"):  # before configure(): a second server must not write the first's log
            try:
                dir_lock = DataDirLock(cfg.data_dir)
            except StartRefused as refused:
                print(f"start refused: {refused.reason}", file=sys.stderr)
                raise
            stack.push_async_callback(_stop, stops, "data_dir_lock", dir_lock.release)  # pushed first: let go last
        with steps.step("logging"):
            configure(cfg.data_dir)
            configured = True
            log.info("data_dir", path=str(cfg.data_dir.resolve()))
            if owner is None:
                log.info("data_dir_owner_unchecked", reason="Windows: who may write DATA_DIR is NTFS's to decide")
        with steps.step("python"):
            check_python(sys.platform, sys.version_info[:2])
        with steps.step("open_files"):
            limits = _rlimits()
            if limits is not None:
                raise_open_files(limits)
        with steps.step("pool"):
            check_dsn(cfg.database_url)
            init_pool(cfg.database_url, cfg.db_pool_min, cfg.db_pool_max, options=MAIN_POOL_OPTIONS)
            stack.push_async_callback(_stop, stops, "pool", close_pool)
        with steps.step("schema"):
            check_schema()
        with steps.step("instance_lock"):
            lock = InstanceLock(cfg.database_url)
            stack.push_async_callback(_stop, stops, "instance_lock", lock.close)
        with steps.step("setup"):
            app.state.setup, setup_line = new_setup()
        with steps.step("runner"):
            sandbox = _sandbox(seams)
        with steps.step("liveness"):
            lpool: Pool = open_liveness_pool(cfg.database_url)
            stack.push_async_callback(_stop, stops, "liveness_pool", lpool.close)
            liveness = Liveness(lpool, clock, cfg.lost_after_s)
        with steps.step("engines"):
            hub = cast(Hub, app.state.hub)
            e1 = E1Service(cfg, sandbox.runner, sandbox.launcher, clock)
            e2 = E2Service(cfg, clock)
            e4 = E4Service(liveness, hub.publish, hub.close_users)  # the one Liveness: the sweep below gets it too (D-242)
            install(Engines(e1=e1, e2=e2, e3=e3, e4=e4))
        with steps.step("hub"):
            hub.start(asyncio.get_running_loop())  # before the reconciliation, whose alerts staff must get (E47-CR-3)
            stack.push_async_callback(_stop_async, stops, "hub", lambda: hub.stop(HUB_STOP_S))
            stack.push_async_callback(_stop, stops, "e1", lambda: e1.shutdown(E1_STOP_S))
        with steps.step("reconcile"):
            recovery = Recovery(clock=clock)
            stack.push_async_callback(_stop, stops, "recovery", lambda: recovery.shutdown(RECOVERY_STOP_S))
            running = Running(e1, e2, e4, hub, liveness, recovery, lock)
            app.state.running = running
            await anyio.to_thread.run_sync(reconcile, recovery, cfg)
        with steps.step("sandboxes"):  # after the reconciliation's recoveries, which stop their own (invariant 4)
            await anyio.to_thread.run_sync(_remove_leftovers, e1)
        if sandbox.info is not None:
            with steps.step("capacity"):  # before admission: no allocation can open meanwhile
                await anyio.to_thread.run_sync(_capacity, sandbox.info, cfg)
        with steps.step("rebuild"):
            await anyio.to_thread.run_sync(e2.rebuild)  # after the reconciliation's requeues (plan 12.1)
        with steps.step("loops"):
            stack.push_async_callback(_stop_loops, stops, running)
            running.admission = AdmissionLoop(e2, clock, cfg)
            running.admission.start()
            running.sittings = SittingSweep(e2, clock)
            running.sittings.start()
            running.sweep = LivenessSweep(liveness, clock, cfg, on_lost=recovery.on_lost,
                                          on_pass=RecoveryPass(recovery, liveness).start, grace_s=GRACE_S)
            running.sweep.start()
        with steps.step("watchdog"):  # last: what it watches runs by now
            watchdog = running.watchdog = _watchdog(app, running, running.admission, running.sittings, running.sweep,
                                                     cfg, clock, counted)
            stack.push_async_callback(_stop_watchdog, stops, hub, watchdog)
            watchdog.start()
            hub.watch(watchdog.last_look)
    except StartRefused as refused:
        if configured:
            log.error(refused.event, step=steps.current, reason=refused.reason)
        raise
    except BaseException:
        if configured:
            log.exception("start_failed", step=steps.current)
        raise
    log.info("server_started", ms=_ms_since(started), steps=steps.ms, sandbox=cfg.sandbox_backend,
             policy=cfg.default_policy, pid=os.getpid())
    if setup_line is not None and not to_window(setup_line):  # never through log: server.log would keep the code
        log.warning("setup_code_not_shown", reason="this server has no administrator and no window to show the setup code in: "
                                                   "make one with scripts.add_users")


@dataclass(frozen=True)
class _Sandbox:
    runner: SandboxRunner
    launcher: Launcher
    info: dict[str, Any] | None  # docker info, when this server built its DockerRunner: the capacity step reads it


def _sandbox(seams: _Seams) -> _Sandbox:
    """The tests' runner and launcher, else SANDBOX_BACKEND's: fake is FakeRunner with the thread launcher; docker is
    DockerRunner, checked (Docker answers, on cgroup version 2, the image is built, GPU_MODE asks for nothing E1-3a
    runs), with the subprocess launcher, which hands every worker the server's own DATA_DIR and SANDBOX_IMAGE
    (E1-3's design 7). StartRefused sandbox_unavailable, in the runner's words that name the fix, otherwise."""
    if seams.runner is not None:
        launcher = seams.launcher if seams.launcher is not None else ThreadLauncher(seams.runner, seams.clock)
        return _Sandbox(seams.runner, launcher, None)
    cfg = seams.config
    if cfg.sandbox_backend == "fake":
        runner = FakeRunner(seams.clock)
        return _Sandbox(runner, ThreadLauncher(runner, seams.clock), None)
    try:
        docker = DockerRunner(cfg, seams.clock)
        info = docker.check()
    except SandboxError as exc:
        raise StartRefused("sandbox_unavailable", str(exc)) from None
    return _Sandbox(docker, SubprocessLauncher(env=worker_env(cfg)), info)


def _remove_leftovers(e1: E1Service) -> None:
    """The sandboxes step (design 7, plan 10.7's container row): the sandboxes a stopped server left behind. Only a
    runner that cannot list them refuses the start; one it cannot stop or remove is named and alerted (E13-CR-4a)."""
    try:
        e1.remove_leftovers()
    except SandboxError as exc:
        raise StartRefused("sandbox_unavailable", f"the sandboxes of the last run cannot be listed: {exc}") from None


def _capacity(info: dict[str, Any], cfg: Config) -> None:
    """The capacity step on docker (design 13): this machine, less the headrooms, written over the last one when a
    number changed; an unchanged machine is left as it is, even under an open allocation (E13-CR-4b)."""
    try:
        load_docker(info, cfg)
    except CapacityError as exc:
        raise StartRefused("capacity_refused", str(exc)) from None


def _watchdog(app: FastAPI, running: Running, admission: AdmissionLoop, sittings: SittingSweep, sweep: LivenessSweep,
              cfg: Config, clock: Clock, counted: Troubles) -> Watchdog:
    """The watchdog and its two probes, on what the start has built; counted is what db.py had counted before it. Called on
    the event loop, whose own limiter of request threads it needs."""
    e1, hub, lock = running.e1, running.hub, running.lock
    state, edge = cast(E4State, app.state.e4), cast("Edge | None", getattr(app.state, "edge", None))
    threads = anyio.to_thread.current_default_thread_limiter()

    def disk() -> Disk:
        usage = shutil.disk_usage(cfg.data_dir)
        wait_written()  # a write to server.log that hangs is a disk that does not answer
        return Disk(usage.total, usage.free)

    def ahead() -> float:
        """How far the database's clock is ahead of this one, by less than which the question's own time cannot tell."""
        asked = clock.time()
        there = lock.check().timestamp()
        answered = clock.time()
        return max(there - answered, 0.0) or min(there - asked, 0.0)

    def seen() -> Seen:
        used, failed = threads.statistics(), state.failed_requests
        refused = 0 if edge is None else edge.stats.taken + edge.stats.refused
        return Seen(hub.last_tick(), used.borrowed_tokens, int(used.total_tokens), used.tasks_waiting, *failed, refused,
                    None if edge is None else edge.places.busiest())

    probes = (Probe("disk", disk, clock), Probe("database", ahead, clock))
    parts = Parts(admission=admission, sittings=sittings, sweep=sweep, recovery=running.recovery,
                  uploads=state.uploads, state=running.e2.admission_state, running=lambda: len(e1.supervised()), faults=e1.faults,
                  disk=probes[0], database=probes[1], lock_lost=lambda: lock.lost,
                  post=asyncio.get_running_loop().call_soon_threadsafe, seen=seen, counted=counted)
    return Watchdog(checks_of(parts), clock, hub.publish, probes)


async def _stop_watchdog(stops: _Steps, hub: Hub, watchdog: Watchdog) -> None:
    """First of all, so that nothing the stop ends is an alert; the hub is told before, so its silence is none either."""
    hub.watch(None)
    await _stop(stops, "watchdog", lambda: watchdog.stop(WATCHDOG_STOP_S))


async def _stop(stops: _Steps, name: str, stop: Callable[[], object]) -> None:
    """One step of the stop, in a worker thread so the event loop goes on (the hub stops on it later); a step that
    raises is logged and the next one runs; one that returns False ran out of its time, which it logged itself."""
    start = _REAL.monotonic()
    try:
        await anyio.to_thread.run_sync(stop, limiter=stops.limiter)
    except Exception:  # noqa: BLE001 (logged; every later step still runs)
        log.exception("stop_failed", step=name)
    stops.ms[name] = _ms_since(start)


async def _stop_async(stops: _Steps, name: str, stop: Callable[[], Awaitable[object]]) -> None:
    start = _REAL.monotonic()
    try:
        if await stop() is False:
            log.warning("stop_late", step=name)
    except Exception:  # noqa: BLE001 (logged; every later step still runs)
        log.exception("stop_failed", step=name)
    stops.ms[name] = _ms_since(start)


async def _stop_loops(stops: _Steps, running: Running) -> None:
    """Admission first, so nothing more is dispatched; then E2's sweep and E4's; each only if its thread started."""
    admission, sittings, sweep = running.admission, running.sittings, running.sweep
    if admission is not None and admission.ident is not None:
        await _stop(stops, "admission", lambda: admission.stop(ADMISSION_STOP_S))
    if sittings is not None and sittings.ident is not None:
        await _stop(stops, "sittings", lambda: sittings.stop(SITTINGS_STOP_S))
    if sweep is not None and sweep.ident is not None:
        await _stop(stops, "sweep", lambda: sweep.stop(SWEEP_STOP_S))


# --- the command ---------------------------------------------------------------------------------------------------

def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"must be a port number from 0 to 65535, got {text!r}")
    return port


def _loopback(host: str) -> bool:
    """host reaches this machine alone: localhost, or an address of 127.0.0.0/8 or ::1."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: Sequence[str] | None = None) -> None:
    """`python -m app.main --host H --port P`: the settings from the environment (.env.example lists them), then the
    server until a stop signal. Exit code 2 for a setting Config refuses or for SANDBOX_BACKEND=fake on a host that
    is not loopback, 3 when the startup fails (uvicorn's), 0 after a graceful stop by Ctrl+C. After a stop by another
    signal uvicorn raises that signal again, so the process ends by it (SIGTERM on Linux)."""
    parser = argparse.ArgumentParser(prog="python -m app.main", description="Run the server (plan 12.1).")
    parser.add_argument("--host", default=DEFAULT_HOST, help="the address to listen on (default: loopback)")
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env()
    except ValueError as exc:  # Config's message names the variable
        print(f"start refused: {exc}", file=sys.stderr)
        raise SystemExit(BAD_SETTING) from None
    # FakeRunner runs no program and its markers can copy a case's expected output, so its verdicts are not real:
    # never on the LAN (C-1b's security review, finding 4; the owner's answer of 2026-12-06).
    if config.sandbox_backend == "fake" and not _loopback(args.host):
        print(f"start refused: SANDBOX_BACKEND=fake runs no program, so its verdicts are not real; it serves loopback "
              f"only (--host 127.0.0.1), not {args.host}", file=sys.stderr)
        raise SystemExit(BAD_SETTING)
    server = uvicorn.Server(uvicorn_config(create_app(config), host=args.host, port=args.port))
    try:
        with dead_threads_logged():
            server.run()
    except KeyboardInterrupt:  # uvicorn raises Ctrl+C's SIGINT again after its graceful stop, as uvicorn.run() expects
        return


if __name__ == "__main__":
    main()
