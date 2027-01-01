"""Test helpers (plan 5.6): the TempDb handle that the db fixture yields, assert_invariants(), the
factories and the race tools of the E3 tests. Import this module as tests.helpers only: a second import
path would load a second copy.
"""
from __future__ import annotations

import io
import json
import logging
import re
import secrets
import stat
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import attrgetter, le
from pathlib import Path
from types import ModuleType
from typing import Any, Final, LiteralString, TypeVar

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from app.common.clock import FakeClock
from app.common.db import Engine, Tx, tx
from app.common.logging import LIBRARY, ROUTED, Repeats, Rest
from app.common.types import Committed, QueueEntry, SubmitRequest, Vector
from app.e2_scheduling import E2Service
from app.e2_scheduling.evaluations import NewEvaluation, create
from app.e2_scheduling.queue import JobQueue
from app.e2_scheduling.service import insert_job
from app.e3_allocation import allocate, service
from app.e4_monitoring.state import JobState, transition
from scripts.capacity import apply, s0_rows
from tests.stubs import Stubs

ROOT = Path(__file__).resolve().parents[1]
INVARIANTS_SQL = ROOT / "db" / "invariants.sql"
PASSWORD_HASH = "$2b$12$" + "." * 53  # the format users requires; no password matches it

# The test oracle, written from the baseline and never computed from the code under test: the 8
# states and the 13 transitions of context §9, each with the engine that makes it (plan 7.2;
# running to failed is also E4's, when a worker is lost).
STATES: Final[tuple[JobState, ...]] = (
    "queued", "admitted", "allocated", "running", "completed", "failed", "cancelled", "released")
ACTOR: Final[dict[tuple[JobState, JobState], Engine]] = {
    ("queued", "admitted"): "E2", ("queued", "cancelled"): "E2",
    ("admitted", "allocated"): "E3", ("admitted", "queued"): "E3",
    ("allocated", "running"): "E1", ("allocated", "cancelled"): "E1",
    ("running", "completed"): "E1", ("running", "failed"): "E1", ("running", "cancelled"): "E1",
    ("completed", "released"): "E3", ("failed", "released"): "E3", ("cancelled", "released"): "E3",
    ("released", "queued"): "E2",
}
ALLOWED: Final = frozenset(ACTOR)
# make_job's way from queued to each state (D-63): cancelled while queued, released after a
# completed run, the order a real job takes.
PATH: Final[dict[JobState, tuple[JobState, ...]]] = {
    "queued": (),
    "admitted": ("admitted",),
    "allocated": ("admitted", "allocated"),
    "running": ("admitted", "allocated", "running"),
    "completed": ("admitted", "allocated", "running", "completed"),
    "failed": ("admitted", "allocated", "running", "failed"),
    "cancelled": ("cancelled",),
    "released": ("admitted", "allocated", "running", "completed", "released"),
}


@dataclass(frozen=True)
class TempDb:
    """One fresh database copied from orch_template; the pool of app.common.db is open on it."""
    name: str
    owner_url: str  # postgres, the owner: constraints apply, privileges do not
    app_url: str    # orch_app, the login of the pool
    stubs: Stubs


def load_seed(conn: psycopg.Connection[Any]) -> None:
    """db/seed.sql, which every install has, then db/demo.sql: the demo's four accounts, exam 7 (a draft) with private
    problem 12, practice evaluation 8 (published) with bank problem 13, and the S0 capacity, with job ids from 1042. conn
    is the owner's, on autocommit."""
    for name in ("seed.sql", "demo.sql"):
        conn.execute((ROOT / "db" / name).read_bytes())


def invariant_queries() -> dict[str, bytes]:
    """The named queries of db/invariants.sql, split at their '-- name:' lines."""
    queries: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in INVARIANTS_SQL.read_text(encoding="utf-8").splitlines():
        if line.startswith("-- name:"):
            current = queries.setdefault(line.removeprefix("-- name:").strip(), [])
        elif current is not None:
            current.append(line)
    return {name: "\n".join(lines).encode() for name, lines in queries.items()}


def invariant_violations(settled: bool = False) -> list[tuple[object, ...]]:
    """Every row of the invariants query of db/invariants.sql on the database of the open pool and,
    once the run has settled, of the leaks query too, each led by its query's name. Every engine role
    may read every table; this one reads as E4."""
    queries = invariant_queries()
    found: list[tuple[object, ...]] = []
    with tx("E4") as cur:
        for name in ["invariants", "leaks"] if settled else ["invariants"]:
            found += [(name, *row) for row in cur.execute(queries[name]).fetchall()]
    return found


def assert_invariants(settled: bool = False) -> None:
    """Fail listing every violating row of invariant_violations(settled)."""
    found = invariant_violations(settled)
    assert not found, "db/invariants.sql found violations:\n" + "\n".join(map(str, found))


def make_user(role: str = "student") -> str:
    """A user with a fresh user_id, written by E4; returns the user_id."""
    user_id = f"{role[:3]}_{secrets.token_hex(4)}"
    with tx("E4") as cur:
        cur.execute("INSERT INTO users (user_id, role, password_hash) VALUES (%s, %s, %s)",
                    (user_id, role, PASSWORD_HASH))
    return user_id


def make_problem(cases: int = 10) -> int:
    """A problem of a new faculty member (FA001) with cases 1 to cases, written by E1; returns its id."""
    owner = make_user("faculty")
    with tx("E1") as cur:
        row = cur.execute("INSERT INTO problems (created_by, title, time_limit_ms) VALUES (%s, %s, 1000) "
                          "RETURNING problem_id", (owner, "Test problem")).fetchone()
        assert row is not None
        problem_id: int = row[0]
        for case_no in range(1, cases + 1):
            cur.execute("INSERT INTO test_cases (problem_id, case_no, input_path, expected_path) "
                        "VALUES (%s, %s, %s, %s)",
                        (problem_id, case_no, f"problems/{problem_id}/{case_no:02d}.in",
                         f"problems/{problem_id}/{case_no:02d}.out"))
    return problem_id


def make_evaluation(kind: str = "exam", opens_s: int = -3600, closes_s: int = 3600, owner: str | None = None,
                    **more: Any) -> int:
    """A published evaluation with one new problem of its owner, a new teacher unless given, from opens_s to closes_s
    seconds from now, for everybody unless more, NewEvaluation's other fields, names classes (R4). It is published by its
    status alone, without publish()'s event, so that its window may lie in the past."""
    now = datetime.now(UTC)
    owner, given = owner or make_user("faculty"), dict(more)
    if "problems" not in given:
        with tx("E1") as cur:
            row = cur.execute("INSERT INTO problems (created_by, title, time_limit_ms) VALUES (%s, 'P', 1000) "
                              "RETURNING problem_id", (owner,)).fetchone()
            assert row is not None
            given["problems"] = ((row[0], 100),)
    if kind == "practice":
        given.setdefault("duration_s", 3600)
    lab_session_id = create(owner, NewEvaluation(**{
        "kind": kind, "title": "Test", "opens_at": now + timedelta(seconds=opens_s),
        "closes_at": now + timedelta(seconds=closes_s), "languages": ("c", "py"), "open_to_all": "classes" not in given} | given))
    with tx("E2") as cur:
        cur.execute("UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = %s", (lab_session_id,))
    return lab_session_id


def school_class(owner: str = "FAC001", *students: str) -> int:
    """A new class of owner, db/demo.sql's teacher unless given, with these students in it, written by E4; returns its
    class_id."""
    with tx("E4") as cur:
        row = cur.execute("INSERT INTO classes (faculty_id, name) VALUES (%s, %s) RETURNING class_id",
                          (owner, f"5A {secrets.token_hex(4)}")).fetchone()
        assert row is not None
        cur.execute("INSERT INTO class_members (class_id, user_id) SELECT %s, unnest(%s::text[])", (row[0], list(students)))
    return row[0]


def login_of(user_id: str, seconds: float = 43200.0) -> str:
    """A login of user_id that lasts seconds more, as E4 writes it; returns its token's hash, all that E2 ever sees."""
    hashed = secrets.token_hex(32)
    with tx("E4") as cur:
        cur.execute("INSERT INTO login_sessions (token_hash, user_id, expires_at) "
                    "VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))", (hashed, user_id, seconds))
    return hashed


def sit(lab_session_id: int, user_id: str) -> int:
    """A sitting of user_id in the published evaluation lab_session_id, inserted as E2 does it but without the checks,
    the event and the bound login of join() and start(); returns its sitting_id."""
    with tx("E2") as cur:
        row = cur.execute("INSERT INTO sittings (lab_session_id, kind, user_id) SELECT lab_session_id, kind, %s "
                          "FROM lab_sessions WHERE lab_session_id = %s RETURNING sitting_id",
                          (user_id, lab_session_id)).fetchone()
    assert row is not None, f"no evaluation {lab_session_id}"
    return row[0]


def time_passes(db: TempDb, lab_session_id: int | list[int], seconds: float) -> None:
    """The evaluation, or each of several, its sittings, events and jobs as the database will see them seconds from now:
    nobody can set the database's clock, so every moment in their rows moves back instead, past the triggers, which refuse
    such a move."""
    back = {"by": seconds, "ids": [lab_session_id] if isinstance(lab_session_id, int) else lab_session_id}
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        for table, moments, which in (
                ("lab_sessions", ("opens_at", "closes_at", "served_until", "down_from", "down_to", "cases_released_at"), ""),
                ("sittings", ("started_at", "deadline", "ended_at", "locked_at"), ""),
                ("evaluation_events", ("at",), ""), ("jobs", ("submitted_at",), ""),
                ("job_state_history", ("at",), "job_id IN (SELECT job_id FROM jobs WHERE lab_session_id = ANY(%(ids)s))")):
            moved = ", ".join(f"{name} = {name} - make_interval(secs => %(by)s)" for name in moments)
            conn.execute(f"UPDATE {table} SET {moved} WHERE {which or 'lab_session_id = ANY(%(ids)s)'}".encode(), back)  # noqa: S608
        for event_id, detail in conn.execute("SELECT event_id, detail FROM evaluation_events WHERE lab_session_id = ANY(%(ids)s) "
                                             "AND kind IN ('server_down', 'end_now')", back).fetchall():
            conn.execute("UPDATE evaluation_events SET detail = %s WHERE event_id = %s",
                         (Jsonb(_moved_back(detail, timedelta(seconds=seconds))), event_id))


def later(db: TempDb, evaluation: int, seconds: float) -> None:
    """seconds pass while the server is up and looks at its exams."""
    time_passes(db, evaluation, seconds)
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("UPDATE lab_sessions SET served_until = clock_timestamp() WHERE lab_session_id = %s", (evaluation,))


def crowd(db: TempDb, count: int, kind: str = "exam") -> int:
    """An evaluation in its last hour with count new students who write."""
    evaluation = make_evaluation(kind, opens_s=-3600, closes_s=3600)
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("INSERT INTO users (user_id, role, password_hash) SELECT format('crowd_%%s_%%s', %s::bigint, n), "
                     "'student', %s FROM generate_series(1, %s) n", (evaluation, PASSWORD_HASH, count))
        conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id) SELECT %s, %s, user_id FROM users "
                     "WHERE user_id LIKE format('crowd\\_%%s\\_%%%%', %s::bigint)", (evaluation, kind, evaluation))
    return evaluation


def judged(db: TempDb, evaluation: int | list[int], each: int = 1) -> list[int]:
    """each Submits of every sitting to its evaluation's first problem have been judged, in bulk past the triggers: half of
    them C, half Python. Their job_ids."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        ids = [row[0] for row in conn.execute(
            "INSERT INTO jobs (user_id, type_code, problem_id, lab_session_id, sitting_id, cpu_millicores, ram_mib, "
            "time_limit_s, need_class, state, payload_path, language) SELECT user_id, 'code_eval', "
            "(SELECT min(problem_id) FROM evaluation_problems p WHERE p.lab_session_id = s.lab_session_id), lab_session_id, "
            "sitting_id, 1000, 128, 9, 1, 'released', 'payloads/' || md5(random()::text), (ARRAY['c', 'py'])[1 + n %% 2] "
            "FROM sittings s, generate_series(1, %s) n WHERE lab_session_id = ANY(%s) ORDER BY n, sitting_id RETURNING job_id",
            (each, [evaluation] if isinstance(evaluation, int) else evaluation)).fetchall()]
        conn.execute("INSERT INTO job_state_history (job_id, from_state, to_state, reason, actor) SELECT j, f, s, 'test', 'E3' "
                     "FROM unnest(%s::bigint[]) j, (VALUES ('admitted', 'allocated'), ('completed', 'released')) v (f, s)", (ids,))
    return sorted(ids)


def _moved_back(detail: Any, by: timedelta) -> Any:
    """An event's detail with every moment in it by earlier: when the server was gone, when End now came."""
    if isinstance(detail, dict):
        return {key: _moved_back(value, by) for key, value in detail.items()}
    if isinstance(detail, str) and re.match(r"\d{4}-\d\d-\d\dT", detail):
        return (datetime.fromisoformat(detail) - by).isoformat()
    return detail


def zip_of(files: dict[str, bytes], links: tuple[str, ...] = (), compression: int = zipfile.ZIP_STORED) -> bytes:
    """A zip archive holding files and symbolic links (E2 tests). Each name is stored exactly as given:
    ZipInfo would turn a backslash into a slash on Windows, so the name is set after it is built."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo("placeholder")
            info.filename = name
            info.compress_type = compression
            archive.writestr(info, data)
        for name in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "main.py")
    return buffer.getvalue()


def spooled(data_dir: Path, data: bytes) -> Path:
    """data in a new file directly in data_dir/spool, as E4-3 spools an upload for submit() (D-90); the
    name is made here, never taken from the user's file name (D-76)."""
    folder = data_dir / "spool"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / secrets.token_hex(16)
    path.write_bytes(data)
    return path


def link_folder(link: Path, target: Path) -> None:
    """A folder link that needs no privilege: a junction on Windows, a symbolic link elsewhere."""
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


DEFAULT_JOB_VECTOR = Vector(1000, 512)  # make_job()'s default; a call in the signature trips B008


def make_job(state: JobState = "queued", vector: Vector = DEFAULT_JOB_VECTOR, need_class: int = 3) -> int:
    """A cpu_bound job of a new student in the given state; returns its job_id. E2 inserts it with
    insert_job(), the INSERT that submit() runs, which sets app.actor and app.reason for it (D-81).
    It skips submit()'s validation and payload, so a test may ask allocate() for any vector and needs
    no capacity loaded: the job is queued with need_class (3 unless given) and payload_path payloads/test. Each step
    of PATH[state] then runs in the engine that makes it (plan 7.2), so the trigger checks the test
    data too, and each step publishes one job_state event to the stub hub. A job that ends allocated or running gets
    its allocation of vector from e3 allocate(), which also dispatches it to the stub E1 and
    publishes a capacity event; the S0 capacity is loaded first when resources is empty. Every
    other step runs through transition() in its own tx(), so completed, failed and released jobs
    hold nothing, as after a release (D-73)."""
    PATH[state]  # an unknown state fails here, before anything is written
    user_id = make_user("student")
    with tx("E2") as cur:
        cur.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                    "VALUES ('cpu_bound', 3, 600) ON CONFLICT DO NOTHING")
        request = SubmitRequest("cpu_bound", vector.cpu_millicores, vector.ram_mib, vector.vram_mib, 5)
        job_id, _ = insert_job(cur, user_id, request, need_class, "payloads/test", "c")
    advance(job_id, state, vector)
    return job_id


def advance(job_id: int, state: JobState, vector: Vector = DEFAULT_JOB_VECTOR) -> None:
    """Move a queued job along PATH[state], as make_job() does: each step in the engine that makes it (plan 7.2),
    allocated and running jobs through e3 allocate() of vector, every other step through transition()."""
    current: JobState = "queued"
    for step in PATH[state]:
        engine = ACTOR[(current, step)]
        if step == "allocated" and state in ("allocated", "running"):
            _allocate(job_id, vector)
        else:
            with tx(engine) as cur:
                transition(cur, job_id, step, engine, f"test: {step}")
        current = step


def _allocate(job_id: int, vector: Vector) -> None:
    """Move the admitted job to allocated with a real allocation, on the S0 capacity when none is loaded."""
    with tx("E3") as cur:
        row = cur.execute("SELECT count(*) FROM resources").fetchone()
        if row is not None and row[0] == 0:
            apply(cur, s0_rows())
    result = allocate(job_id, vector)
    assert isinstance(result, Committed), f"make_job: allocate() refused job {job_id}: {result}"


# Races (E3-2, E3-3). Real threads call the engine on separate pooled connections; a gate holds the CPU
# row, the first resource row every allocate() and release() locks (every job holds CPU), so each
# interleaving happens every run, never by luck.
CPU: Final = 1  # the cpu row of S0 (db/demo.sql)
T = TypeVar("T")


@contextmanager
def gate(db: TempDb, resource_id: int = CPU) -> Iterator[None]:
    """Hold resource_id as allocate() and release() do (FOR UPDATE) until the block ends."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SELECT 1 FROM resources WHERE resource_id = %s FOR UPDATE", (resource_id,))
        yield
        conn.rollback()


def wait_until_waiting(db: TempDb, count: int, futures: Sequence[Future[Any]]) -> None:
    """Return once count sessions of this database wait on a lock, or as soon as a racer has ended
    without waiting (its result then fails the test). Every waiting session counts, not only those
    waiting on the gate: the first racer to queue for a row waits on its holder, and each later one
    on the tuple lock of the racer ahead of it, which pg_blocking_pids names instead of the holder.
    Each poll is a transaction of its own: pg_stat_activity stays fixed for the rest of a transaction."""
    deadline = time.monotonic() + 10
    with psycopg.connect(db.owner_url, autocommit=True) as watch:
        while not any(future.done() for future in futures):
            row = watch.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                "AND cardinality(pg_blocking_pids(pid)) > 0").fetchone()
            if row is not None and row[0] >= count:
                return
            assert time.monotonic() < deadline, f"{count} racers never waited on a lock"


def wait_for_waiters(e2: E2Service, count: int, futures: Sequence[Any] = ()) -> None:
    """Return once count threads wait on E2's lock; fail if a racer ends first or 10 s pass."""
    deadline = time.monotonic() + 10
    while e2.lock.waiting < count:
        early = [future for future in futures if future.done()]
        assert not early, f"a racer ended before E2's lock opened: {[f.exception() or f.result() for f in early]}"
        assert time.monotonic() < deadline, f"{count} racers never waited on E2's lock"
        threading.Event().wait(0.001)


def race(db: TempDb, pool: ThreadPoolExecutor, calls: Sequence[Callable[[], T]]) -> list[T | BaseException]:
    """Every call at once, released by one Barrier while the gate holds the CPU row; the gate opens
    once every racer waits on a lock. A racer that ends before then never waited, which fails the test
    whatever it returned: a lock skipped or not taken can still give an accepted outcome (Q1-15). Each
    outcome is the call's result or the exception it raised."""
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], T]) -> T:
        barrier.wait(timeout=10)
        return call()

    with gate(db):
        futures = [pool.submit(run, call) for call in calls]
        wait_until_waiting(db, len(calls), futures)
        early = [future.exception() or future.result() for future in futures if future.done()]
        assert not early, f"a racer ended before the gate opened, without waiting on a lock: {early}"
    return [future.exception(timeout=30) or future.result() for future in futures]


def together(pool: ThreadPoolExecutor, *calls: Callable[[], Any]) -> list[Any]:
    """What each call returned or raised, all let go by one Barrier."""
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> Any:
        barrier.wait(30)
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 (the test judges it)
            return exc

    return [future.result(60) for future in [pool.submit(run, call) for call in calls]]


class Start:
    """Where the two sides of a race start to write together. Over the turns, which the test counts in turn, one of them is
    late by late_most to 0 round trips to the database, and then the other, so that each comes first in some turns and the
    steps of the two meet in many ways."""

    def __init__(self, db: TempDb, late_most: int = 6) -> None:
        self._barrier = threading.Barrier(2)
        self._conn = psycopg.connect(db.owner_url, autocommit=True)
        self._late_most = late_most
        self.turn = 0

    def go(self, side: int) -> None:
        self._barrier.wait(30)
        for _ in range(side * (self.turn % (2 * self._late_most + 1) - self._late_most)):  # below 0: the other side is late
            self._conn.execute("SELECT 1")

    def first(self, call: Callable[[], Any]) -> Any:
        self.go(1)
        return call()

    def other(self, call: Callable[[], Any]) -> Any:
        self.go(-1)
        return call()

    def close(self) -> None:
        self._conn.close()


def lockable(probe: psycopg.Connection[Any], query: LiteralString, key: int) -> bool:
    """True when query, a FOR UPDATE NOWAIT on one row, gets its lock; autocommit lets go at once."""
    try:
        probe.execute(query, (key,))
    except errors.LockNotAvailable:
        return False
    return True


def fail_at_end_of_body(monkeypatch: pytest.MonkeyPatch, *failures: Exception, module: ModuleType = service) -> None:
    """Make the transactions of module (app.e3_allocation.service unless given) raise each failure in turn
    once the body has run, that is after every write and every after_commit registration, inside the real
    tx(), which then rolls back. A fault at the transaction boundary: the code under test runs unchanged."""
    real = module.tx
    pending = list(failures)

    @contextmanager
    def failing_tx(engine: Engine) -> Iterator[Tx]:
        with real(engine) as t:
            yield t
            if pending:
                raise pending.pop(0)

    monkeypatch.setattr(module, "tx", failing_tx)


def lose_commit_ack(monkeypatch: pytest.MonkeyPatch, module: ModuleType, *failures: Exception) -> None:
    """Make the next transactions of module commit and then raise each failure in turn instead of running their
    hooks: a lost COMMIT acknowledgement (D-105), the work committed and every after_commit hook skipped."""
    real = module.tx
    pending = list(failures)

    @contextmanager
    def ack_lost(engine: Engine) -> Iterator[Tx]:
        failure = pending.pop(0) if pending else None
        with real(engine) as t:
            yield t
            if failure is not None:
                t.hooks.clear()
        if failure is not None:
            raise failure

    monkeypatch.setattr(module, "tx", ack_lost)


def reset_logging() -> None:
    """Undo app.common.logging.configure(): every logger it routes back to the standard tree, its handlers closed
    (a later test's caplog sees records again, and the file of a temporary DATA_DIR is let go), at its level before:
    NOTSET, and psycopg's WARNING, which psycopg sets only at import."""
    root = logging.getLogger()
    for handler in [entry for entry in root.handlers if isinstance(entry, Rest)]:
        root.removeHandler(handler)
    for logger in ROUTED:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        for peer_filter in [entry for entry in logger.filters if isinstance(entry, Repeats)]:
            logger.removeFilter(peer_filter)
        logger.propagate = True
        logger.setLevel(logging.WARNING if logger is LIBRARY else logging.NOTSET)


def logged(path: Path, event: str) -> list[dict[str, Any]]:
    """The JSON log records of one event, in order, from the file the json_log fixture names."""
    return [record for record in map(json.loads, path.read_text(encoding="utf-8").splitlines())
            if record["event"] == event]


def queue_entry(job_id: int) -> QueueEntry:
    """The QueueEntry that submit() pushes for job_id, built from its row (make_job pushes nothing)."""
    with tx("E2") as cur:
        row = cur.execute("SELECT user_id, need_class, submitted_at, cpu_millicores, ram_mib, vram_mib "
                          "FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None, f"no job {job_id}"
    return QueueEntry(job_id, row[0], row[1], row[2], Vector(row[3], row[4], row[5]))


# JobQueue's contract (plan 8.2, D-103), checked from outside: moved here from test_queue.py for E2-7's races.
ARRIVAL: Final = attrgetter("submitted_at", "job_id")  # the two orders of plan 8.2, written out
NEED: Final = attrgetter("need_class", "submitted_at", "job_id")


def assert_same(q: JobQueue, model: list[QueueEntry]) -> None:
    """The map, the live heap items and the live FIFO items hold exactly the model's jobs, each once and in
    the model's orders; the heap keeps the heap property and the FIFO list is sorted from its head. Calls
    nothing that changes the queue, so stale items stay where the operations left them."""
    by_arrival, by_need = sorted(model, key=ARRIVAL), sorted(model, key=NEED)
    assert {job_id: entry for job_id, (entry, _) in q._map.items()} == {e.job_id: e for e in model}
    version = {job_id: v for job_id, (_, v) in q._map.items()}
    heap, fifo = q._heap, q._fifo[q._head:]
    assert all(map(le, heap, heap[1::2])) and all(map(le, heap, heap[2::2]))  # each parent <= its children
    assert [e.job_id for _, _, e in sorted(i for i in heap if version.get(i[2].job_id) == i[1])] == [
        e.job_id for e in by_need]
    assert all(map(le, fifo, fifo[1:]))
    assert [e.job_id for _, v, e in fifo if version.get(e.job_id) == v] == [e.job_id for e in by_arrival]
    assert len(q) == len(model)
    assert q.in_fifo_order() == by_arrival and q.in_need_order() == by_need


def assert_queue_is_the_queued_rows(q: JobQueue) -> None:
    """E2's queue holds exactly the jobs the database has queued, with the entries submit() pushes (assert_same)."""
    with tx("E2") as cur:
        ids = [row[0] for row in cur.execute("SELECT job_id FROM jobs WHERE state = 'queued'").fetchall()]
    assert_same(q, [queue_entry(job_id) for job_id in ids])


# Admission (E2-3): jobs in an E2Service queue, what the database says about them, and a clock.
SMALL: Final = Vector(100, 64)  # the smallest vector submit() accepts (plan 8.1)


def queued(queue: JobQueue, vector: Vector = SMALL, need_class: int = 3) -> int:
    """make_job("queued") pushed into queue as submit() would push it; returns the job_id."""
    job_id = make_job("queued", vector, need_class)
    queue.push(queue_entry(job_id))
    return job_id


def job_state(job_id: int) -> str:
    with tx("E2") as cur:
        row = cur.execute("SELECT state FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None, f"no job {job_id}"
    return row[0]


def job_history(job_id: int) -> list[tuple[str | None, str, str, str]]:
    """(from_state, to_state, actor, reason) of every move of job_id, oldest first."""
    with tx("E2") as cur:
        rows = cur.execute("SELECT from_state, to_state, actor, reason FROM job_state_history "
                           "WHERE job_id = %s ORDER BY event_id", (job_id,)).fetchall()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


class OffsetClock(FakeClock):
    """A FakeClock whose time() runs a fixed offset ahead of monotonic(): monotonic() starts at 0 and time()
    at wall_start, so code that reads one where it needs the other fails its test instead of passing by
    luck (with a plain FakeClock both return the same value)."""

    def __init__(self, wall_start: float) -> None:
        super().__init__(0.0)
        self._offset = wall_start

    def time(self) -> float:
        return self.monotonic() + self._offset
