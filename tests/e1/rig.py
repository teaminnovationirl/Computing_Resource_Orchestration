"""The E1-2 harness: the real E1Service on a fresh database (the db fixture), on FakeRunner with the thread launcher
and a FakeClock, beside the real E3 and the stub E2 and E4 (or a real E2 where a test asks for one). Jobs are
written as E2 writes them, their payload under DATA_DIR and their row by insert_job(), then admitted and allocated
through the real E3, whose COMMIT dispatches them to E1. E1-3's docker tests run it on a DockerRunner and a RealClock
(the docker_rig fixture). Import this module as tests.e1.rig only.
"""
from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg

import app.e3_allocation as e3
from app.common.clock import Clock, FakeClock
from app.common.db import Tx, tx
from app.common.ports import E2Port, E4Port, Engines, install
from app.common.types import Limits, SubmitRequest, Vector
from app.config import Config
from app.e1_execution.launcher import Channel, Launcher, Received, ThreadLauncher, Worker
from app.e1_execution.sandbox import SandboxRunner, SandboxSpec
from app.e1_execution.service import E1Service
from app.e1_execution.worker import Line
from app.e2_scheduling.service import insert_job
from app.e2_scheduling.validation import LANGUAGE_OF, FileName
from app.e4_monitoring.state import transition
from tests.e1.support import Recorder
from tests.helpers import TempDb, advance, make_user

COMMENT = {"prog.c": "//", "prog.cpp": "//", "Main.java": "//", "prog.py": "#"}
# The workload types of db/seed.sql that E1 runs: (type_code, default_need_class, max_time_limit_s).
TYPES = (("code_eval", 2, 300), ("code_run", 3, 300), ("python_ml", 3, 3600), ("cpu_bound", 3, 600))
VECTOR = Vector(1000, 256)
SETTLE_S = 10.0  # real seconds: a bound on a failing test, never a pause


def text(source: str, *markers: str) -> str:
    """A fake program (FakeRunner's markers, D-152) in source's comment style."""
    return "".join(f"{COMMENT.get(source, '#')} fake: {marker}\n" for marker in markers)


@dataclass(frozen=True)
class Job:
    job_id: int
    user_id: str
    type_code: str
    payload: str     # payloads/<hex>
    source: str      # the stored name
    vector: Vector
    time_limit_s: int


class Runner(Recorder):
    """FakeRunner recording every exec (tests.e1.support.Recorder), whose start() a test can make fail, whose stop a
    test can make impossible to confirm (stuck: list_sandboxes keeps naming every sandbox it started), and whose stop()
    or remove() of a given sandbox a test can make fail, as Docker's can."""

    def __init__(self, clock: Clock) -> None:
        super().__init__(clock)
        self.start_error: Exception | None = None
        self.list_error: Exception | None = None  # raised by list_sandboxes(), as a runner that cannot tell
        self.stop_errors: dict[str, Exception] = {}  # raised by stop(name) after it is recorded; the box runs on
        self.remove_errors: dict[str, Exception] = {}  # raised by remove(name); the box stays
        self.stuck = False
        self.specs: list[SandboxSpec] = []
        self.removed = threading.Event()  # set by every remove(): a stop is being confirmed
        self.stops: list[tuple[str, float]] = []  # (name, grace_s) of every stop()

    def start(self, spec: SandboxSpec) -> None:
        if self.start_error is not None:
            raise self.start_error
        super().start(spec)
        self.specs.append(spec)

    def stop(self, name: str, grace_s: float) -> None:
        self.stops.append((name, grace_s))
        if name in self.stop_errors:
            raise self.stop_errors[name]
        super().stop(name, grace_s)

    def remove(self, name: str) -> None:
        if name in self.remove_errors:
            raise self.remove_errors[name]
        super().remove(name)
        self.removed.set()

    def list_sandboxes(self, job_id: int | None = None) -> list[str]:
        if self.list_error is not None:
            raise self.list_error
        names = super().list_sandboxes(job_id)
        if self.stuck:
            names = names or [spec.name for spec in self.specs
                              if job_id is None or spec.labels["orch.job_id"] == str(job_id)]
        return names


class Scripted:
    """A launcher whose worker prints the given items and nothing more: no command runs."""

    def __init__(self, *items: Received) -> None:
        self.items = items
        self.workers: list[ScriptedWorker] = []

    def launch(self, spec: Path) -> Worker:
        worker = ScriptedWorker(self.items)
        self.workers.append(worker)
        return worker


class ScriptedWorker:
    def __init__(self, items: Sequence[Received], exit_code: int | None = None) -> None:
        self.channel = Channel()
        for item in items:
            self.channel.put(item)
        self.killed = False
        self.exit_code = exit_code

    def kill(self) -> None:
        self.killed = True

    def join(self, timeout_s: float) -> bool:
        return True


class OomOnKill:
    """Wraps a launcher: its worker prints an oom line as it is killed, a memory kill racing the deadline's kill."""

    def __init__(self, inner: Launcher) -> None:
        self.inner = inner

    def launch(self, spec: Path) -> Worker:
        return _OomOnKillWorker(self.inner.launch(spec))


class _OomOnKillWorker:
    def __init__(self, worker: Worker) -> None:
        self._worker = worker
        self.channel = worker.channel

    def kill(self) -> None:
        self.channel.put(Line("oom", text="input 1"))
        self._worker.kill()

    def join(self, timeout_s: float) -> bool:
        return self._worker.join(timeout_s)

    @property
    def exit_code(self) -> int | None:
        return self._worker.exit_code


class DropTheDatabase:
    """Installed as the supervisor's transition(): the database drops while the job's move to to_state is saved. For
    the first `times` such moves the server ends the saving transaction's backend (pg_terminate_backend from the
    owner's connection, which waits until it is gone) just before the move, so the real server rolls back what the
    transaction wrote and the move fails as a dropped connection does. Each drop releases `dropped`."""

    def __init__(self, owner_url: str, to_state: str, times: int) -> None:
        self.owner_url, self.to_state, self.times = owner_url, to_state, times
        self.dropped = threading.Semaphore(0)

    def __call__(self, t: Tx, job_id: int, to_state: str, *args: Any, **kwargs: Any) -> Any:
        if to_state == self.to_state and self.times > 0:
            self.times -= 1
            row = t.execute("SELECT pg_backend_pid()").fetchone()
            assert row is not None
            with psycopg.connect(self.owner_url, autocommit=True) as owner:
                assert owner.execute("SELECT pg_terminate_backend(%s, 5000)", (row[0],)).fetchone() == (True,)
            self.dropped.release()
        return transition(t, job_id, to_state, *args, **kwargs)  # pyright: ignore[reportArgumentType]


BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0, 16.0, 13.0)  # the waits between the 8 tries of an end's save (D-222)


def fail_saves(drop: DropTheDatabase, clock: FakeClock, saves: int) -> None:
    """Let `saves` tries of an end's save meet the dropped database, advancing the clock through the wait that follows
    each one; none follows the last of the 8."""
    for n in range(saves):
        assert drop.dropped.acquire(timeout=10)  # real seconds bound a failing test
        if n < len(BACKOFF):
            clock.wait_for_waiters(1)  # the supervisor alone, waiting to try again
            clock.advance(BACKOFF[n])


class Rig:
    def __init__(self, db: TempDb, data: Path, clock: Clock, *, e2: E2Port | None = None, e4: E4Port | None = None,
                 launcher: Callable[[Runner], Launcher] | None = None, config: Config | None = None,
                 sandbox: SandboxRunner | None = None, settle_s: float = SETTLE_S) -> None:
        """launcher builds the launcher from the rig's runner; the thread launcher when not given. e2 and e4 replace
        the stubs (E4-5+6+7's end-to-end tests run the real E4). sandbox replaces the recording FakeRunner (rig.runner
        then serves no job) by a real runner, with the thread launcher; settle_s bounds settle() in real seconds."""
        if sandbox is not None and launcher is not None:
            raise ValueError("a launcher is built from the rig's FakeRunner: give it or a sandbox, not both")
        self.db = db
        self.data = data
        self.clock = clock
        self.settle_s = settle_s
        for name in ("payloads", "problems", "runs"):
            (data / name).mkdir(parents=True, exist_ok=True)
        self.config = config if config is not None else Config(data_dir=data)
        self.runner = Runner(clock)
        self.sandbox: SandboxRunner = sandbox if sandbox is not None else self.runner
        self.launcher = launcher(self.runner) if launcher is not None else ThreadLauncher(self.sandbox, clock)
        self.e1 = E1Service(self.config, self.sandbox, self.launcher, clock)
        self.e2: E2Port = e2 if e2 is not None else db.stubs.e2
        self._threads: list[threading.Thread] = []
        install(Engines(e1=self.e1, e2=self.e2, e3=e3, e4=e4 if e4 is not None else db.stubs.e4))
        with tx("E2") as t:
            for row in TYPES:
                t.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                          "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", row)

    # ---- data ------------------------------------------------------------------------------------------------

    def problem(self, outputs: Sequence[bytes], *, time_limit_ms: int = 1000, memory_limit_mib: int = 256,
                samples: Sequence[tuple[bytes, bytes]] = ()) -> int:
        """A problem of a new faculty member with cases 1 to n (the input of case n is its number) and samples."""
        owner = make_user("faculty")
        with tx("E1") as t:
            row = t.execute("INSERT INTO problems (created_by, title, time_limit_ms, memory_limit_mib) "
                            "VALUES (%s, 'P', %s, %s) RETURNING problem_id",
                            (owner, time_limit_ms, memory_limit_mib)).fetchone()
            assert row is not None
            problem_id: int = row[0]
            for n in range(1, len(outputs) + 1):
                t.execute("INSERT INTO test_cases (problem_id, case_no, input_path, expected_path) "
                          "VALUES (%s, %s, %s, %s)",
                          (problem_id, n, f"problems/{problem_id}/{n:02d}.in", f"problems/{problem_id}/{n:02d}.out"))
        folder = self.data / "problems" / str(problem_id)
        folder.mkdir(parents=True)
        for n, output in enumerate(outputs, 1):
            (folder / f"{n:02d}.in").write_bytes(b"%d\n" % n)
            (folder / f"{n:02d}.out").write_bytes(output)
        if samples:
            (folder / "samples").mkdir()
            for n, (given, expected) in enumerate(samples, 1):
                (folder / "samples" / f"{n}.in").write_bytes(given)
                (folder / "samples" / f"{n}.out").write_bytes(expected)
        return problem_id

    def job(self, type_code: str, source: str, program: str = "", *, problem_id: int | None = None,
            inputs: Sequence[bytes] = (b"",), samples: Sequence[int | None] = (), user_id: str | None = None,
            vector: Vector = VECTOR, time_limit_s: int = 28) -> Job:
        """A queued job as E2 writes one: payloads/<hex>/<source>, a Run's inputs/<k>.in and inputs.json (D-194),
        and its row by insert_job()."""
        ref = f"payloads/{uuid.uuid4().hex}"
        folder = self.data / ref
        folder.mkdir(parents=True)
        (folder / source).write_bytes(program.encode())
        if type_code == "code_run":
            (folder / "inputs").mkdir()
            for k, given in enumerate(inputs, 1):
                (folder / "inputs" / f"{k}.in").write_bytes(given)
            listing = [{"k": k, "sample": samples[k - 1] if k <= len(samples) else None}
                       for k in range(1, len(inputs) + 1)]
            (folder / "inputs.json").write_bytes(json.dumps(listing).encode())
        user = user_id if user_id is not None else make_user("student")
        request = SubmitRequest(type_code, vector.cpu_millicores, vector.ram_mib, vector.vram_mib, time_limit_s,
                                problem_id=problem_id)
        with tx("E2") as t:
            job_id, _ = insert_job(t, user, request, 3, ref, LANGUAGE_OF[cast(FileName, source)])
        return Job(job_id, user, type_code, ref, source, vector, time_limit_s)

    # ---- running ---------------------------------------------------------------------------------------------

    def start(self, job: Job) -> None:
        """Admitted (E2) and allocated (the real E3), whose COMMIT dispatches the job to E1."""
        with self._supervising():
            advance(job.job_id, "allocated", job.vector)

    def dispatch(self, job: Job, limits: Limits) -> int:
        """E1's dispatch called directly, as E3 calls it after an allocation's COMMIT."""
        with self._supervising():
            return self.e1.dispatch(job.job_id, 0, limits, job.payload)

    @contextmanager
    def _supervising(self) -> Iterator[None]:
        """Note the supervisor threads that start in the block: job ids start at 1 in every fresh database, so a
        thread's name alone could be an earlier test's."""
        before = set(threading.enumerate())
        yield
        self._threads += [thread for thread in threading.enumerate()
                          if thread not in before and thread.name.startswith("e1-supervisor-")]

    def recover(self, job: Job) -> bool:
        """E4's recover() of plan 10.6 for a lost worker (E4-5+6+7 builds it), played: stop and confirm, failed by E4,
        release, requeue; what requeue() answered."""
        self.e1.stop(job.job_id)
        with tx("E4") as t:
            transition(t, job.job_id, "failed", "E4", "worker lost", expected="running")
        e3.release(job.job_id)
        return self.e2.requeue(job.job_id)

    def settle(self, job: Job) -> None:
        """Join the job's supervisor threads that this rig started; real seconds bound only a failing test."""
        for thread in self._threads:
            if thread.name.startswith(f"e1-supervisor-{job.job_id}-"):
                thread.join(self.settle_s)
                assert not thread.is_alive(), f"{thread.name} still runs"

    def run(self, job: Job) -> None:
        self.start(job)
        self.settle(job)

    # ---- reading ---------------------------------------------------------------------------------------------

    def one(self, query: str, params: Sequence[Any] = ()) -> Any:
        with psycopg.connect(self.db.owner_url, autocommit=True) as conn:
            row = conn.execute(query, params).fetchone()  # pyright: ignore[reportArgumentType]
        return row

    def all(self, query: str, params: Sequence[Any] = ()) -> list[Any]:
        with psycopg.connect(self.db.owner_url, autocommit=True) as conn:
            return conn.execute(query, params).fetchall()  # pyright: ignore[reportArgumentType]

    def state(self, job: Job) -> str:
        row = self.one("SELECT state FROM jobs WHERE job_id = %s", (job.job_id,))
        return row[0]

    def attempts(self, job: Job) -> list[tuple[Any, ...]]:
        """(attempt_no, sandbox_name, started, end_reason, verdict) of each attempt."""
        return self.all("SELECT attempt_no, sandbox_name, started_at IS NOT NULL, end_reason, verdict FROM attempts "
                        "WHERE job_id = %s ORDER BY attempt_no", (job.job_id,))

    def results(self, job: Job) -> list[tuple[int, str, int]]:
        return self.all("SELECT r.case_no, r.verdict, r.time_ms FROM test_results r JOIN attempts a USING (attempt_id) "
                        "WHERE a.job_id = %s ORDER BY r.case_no", (job.job_id,))

    def reasons(self, job: Job) -> list[tuple[str, str, str]]:
        """(to_state, actor, reason) of each history row after queued."""
        return self.all("SELECT to_state::text, actor, reason FROM job_state_history WHERE job_id = %s "
                        "AND from_state IS NOT NULL ORDER BY event_id", (job.job_id,))

    def folder(self, job: Job, attempt_no: int = 1) -> Path:
        return self.data.resolve() / "runs" / str(job.job_id) / f"a{attempt_no}"

    def result(self, job: Job, attempt_no: int = 1) -> dict[str, Any]:
        content: dict[str, Any] = json.loads((self.folder(job, attempt_no) / "result.json").read_bytes())
        return content

    def payload(self, job: Job) -> Path:
        return self.data.resolve() / job.payload

    def holds(self, job: Job) -> bool:
        """The job holds an open allocation."""
        return self.one("SELECT count(*) FROM allocations WHERE job_id = %s AND status = 'open'", (job.job_id,))[0] == 1

    def events(self, job: Job) -> list[str]:
        """The states of the job_state events the hub received for the job, in order."""
        return [event["state"] for event in self.db.stubs.hub.events
                if event.get("type") == "job_state" and event.get("job_id") == job.job_id]

    def calls(self, name: str) -> list[tuple[object, ...]]:
        """The arguments of each call of one stub method, as 'e4.close_worker'."""
        engine, method = name.split(".")
        stub = getattr(self.db.stubs, engine)
        return [args for called, args in stub.calls if called == method]
