"""Helpers of the system tests (plan 12.3, slice C-1b). Import this module as tests.system.support only.

Served runs the real server in a thread of the test process: create_app() under uvicorn_config(), the one way main()
builds it, on a loopback port. While it runs, its lifespan's pool is the process's pool, so the helpers of tests.helpers
and tests.e4.support that write through tx() work beside it. Page is a browser page on WS /ws/events: it signs in,
answers pings and keeps every job_state event it receives.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx
import uvicorn
from websockets.sync.client import ClientConnection, connect

from app.common.db import close_pool, init_pool, tx
from app.config import Config
from app.e1_execution.launcher import Launcher, Worker
from app.edge import uvicorn_config
from app.main import Running, create_app
from tests.helpers import assert_invariants

LIFECYCLE: Final = ("queued", "admitted", "allocated", "running", "completed", "released")
PROBLEM: Final = 12  # db/seed.sql's problem, its ten cases in seed_data/problems/12
STUDENT: Final = "01FE24BCS901"  # db/seed.sql's students, password demo-student
OTHER_STUDENT: Final = "01FE24BCS902"
STUDENT_PASSWORD: Final = "demo-student"  # noqa: S105 (db/seed.sql's documented demo password)
ADMIN: Final = "ADM001"
ADMIN_PASSWORD: Final = "demo-admin"  # noqa: S105 (db/seed.sql's documented demo password)
# FakeRunner programs (its markers): every case's expected output, so Accepted 10/10; the input echoed; a long sleep.
ACCEPTED_C: Final = b"// fake: print-expected\nint main(void) { return 0; }\n"
ECHO_C: Final = b"// fake: echo\nint main(void) { return 0; }\n"
SLEEP_C: Final = b"// fake: sleep 100\nint main(void) { return 0; }\n"
NAP_C: Final = b"// fake: sleep 3\nint main(void) { return 0; }\n"


@dataclass(frozen=True)
class SysDb:
    """One fresh database with the seed (the sysdb fixture): the owner's URL (postgres) and the server's (orch_app)."""
    name: str
    owner_url: str
    app_url: str


def wait_for(condition: Callable[[], bool], seconds: float, what: str) -> None:
    """Waits until condition() holds, on the monotonic clock, failing after seconds with what."""
    deadline = time.monotonic() + seconds
    pause = threading.Event()
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"waited {seconds} s for {what}")
        pause.wait(0.005)


class StartFailed(Exception):
    """The server's startup failed: uvicorn ended without binding."""


class Served:
    """The real server on 127.0.0.1 in a thread: create_app(config, **seams) under uvicorn_config(). port 0 lets the
    OS choose one, read once the server is up."""

    def __init__(self, config: Config, *, port: int = 0, **seams: Any) -> None:
        self.config = config
        self.app = create_app(config, **seams)
        self.server = uvicorn.Server(uvicorn_config(self.app, host="127.0.0.1", port=port))
        self.thread = threading.Thread(target=self._run, name="uvicorn", daemon=True)
        self.port = port
        self.exit_code: int | str | None = None

    def _run(self) -> None:
        try:
            self.server.run()
        except SystemExit as exc:  # uvicorn's own exit when the startup fails: the code main() would exit with
            self.exit_code = exc.code

    def start(self, seconds: float = 120.0) -> Served:
        """Starts the thread and waits for the startup; StartFailed if it failed, after checking that uvicorn exited
        with its startup failure, code 3, without binding."""
        self.thread.start()
        wait_for(lambda: self.server.started or not self.thread.is_alive(), seconds, "the server's startup")
        if not self.server.started:
            self.thread.join(30)
            assert self.exit_code == 3, self.exit_code
            assert not getattr(self.server, "servers", None), "a failed startup bound the port"
            raise StartFailed
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/events"

    @property
    def running(self) -> Running:
        return self.app.state.running

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.url, timeout=30)

    def stop(self, seconds: float = 90.0) -> None:
        """A graceful stop, as a signal asks for one: uvicorn ends its connections, then the lifespan's shutdown."""
        self.server.should_exit = True
        self.thread.join(seconds)
        assert not self.thread.is_alive(), "the server did not stop"


@contextmanager
def pool_on(url: str) -> Iterator[None]:
    """The process's pool on url, for checks once the server has stopped (its lifespan closed its own)."""
    init_pool(url, 1, 2)
    try:
        yield
    finally:
        close_pool()


def settled_invariants(url: str) -> None:
    """Both queries of db/invariants.sql on the stopped server's database: no row."""
    with pool_on(url):
        assert_invariants(settled=True)


def login(client: httpx.Client, user_id: str, password: str) -> str:
    reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
    assert reply.status_code == 200, reply.text
    token: str = reply.json()["token"]
    return token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def submit(client: httpx.Client, token: str, workload_type: str, source_name: str, source: bytes, *,
           problem_id: int | None = None, inputs: Sequence[bytes] = (), **fields: int) -> httpx.Response:
    """POST /api/jobs as a page sends it: the text fields first (fields: cpu_millicores, ram_mib, time_limit_s), then
    the source, then input_1 onwards."""
    data = {"workload_type": workload_type} | ({"problem_id": str(problem_id)} if problem_id is not None else {})
    data |= {name: str(value) for name, value in fields.items()}
    files = [("source", (source_name, source, "text/plain"))]
    files += [(f"input_{k}", (f"input_{k}.txt", text, "text/plain")) for k, text in enumerate(inputs, 1)]
    return client.post("/api/jobs", headers=bearer(token), data=data, files=files)


def submitted(reply: httpx.Response) -> int:
    assert reply.status_code == 201, reply.text
    job_id: int = reply.json()["job_id"]
    return job_id


def publish_problem(problem_id: int = PROBLEM) -> None:
    """problem_id into the bank, so a student may submit it outside a sitting (sittings come with E2-8 and E4-8)."""
    with tx("E1") as t:
        t.execute("UPDATE problems SET visibility = 'bank' WHERE problem_id = %s", (problem_id,))


def history(job_id: int) -> list[tuple[str, Any]]:
    """(to_state, at) of each move of the job, in order."""
    with tx("E4") as t:
        rows = t.execute("SELECT to_state::text, at FROM job_state_history WHERE job_id = %s ORDER BY event_id",
                         (job_id,)).fetchall()
    return [(state, at) for state, at in rows]


def finished(job_id: int) -> bool:
    """The job's end: released after a completed run, not a release on its way to a requeue."""
    return [state for state, _ in history(job_id)][-2:] == ["completed", "released"]


def state_of(job_id: int) -> str:
    with tx("E4") as t:
        row = t.execute("SELECT state::text FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None
    state: str = row[0]
    return state


@dataclass
class Page:
    """A signed-in page on the hub: hello read, every job_state event kept by job_id with its seq."""
    socket: ClientConnection
    hello: dict[str, Any]
    events: dict[int, list[dict[str, Any]]] = field(default_factory=dict)

    @classmethod
    @contextmanager
    def open(cls, ws_url: str, token: str) -> Iterator[Page]:
        """The page, signed in, until the block ends; its events stay readable after."""
        with connect(ws_url, open_timeout=10) as socket:
            socket.send(json.dumps({"type": "auth", "token": token}))
            hello = json.loads(socket.recv(timeout=10))
            assert hello["type"] == "hello", hello
            yield cls(socket, hello)

    def states(self, job_id: int) -> list[str]:
        return [event["state"] for event in self.events.get(job_id, [])]

    def until(self, condition: Callable[[], bool], seconds: float, what: str) -> None:
        """Reads messages until condition() holds; a ping is answered."""
        deadline = time.monotonic() + seconds
        while not condition():
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"waited {seconds} s for {what}; job events so far: {self.events}")
            try:
                message = json.loads(self.socket.recv(timeout=left))
            except TimeoutError:
                continue
            if message.get("type") == "ping":
                self.socket.send(json.dumps({"type": "pong"}))
            elif message.get("type") == "job_state":
                self.events.setdefault(message["job_id"], []).append(message)


class Kept:
    """A launcher seam: the thread launcher, keeping each worker under (job_id, attempt_no) as E1 writes its spec at
    runs/<job_id>/a<n>/spec.json, so a test can kill one attempt's worker as a crash would."""

    def __init__(self, inner: Launcher) -> None:
        self._inner = inner
        self.workers: dict[tuple[int, int], Worker] = {}

    def launch(self, spec: Path) -> Worker:
        worker = self._inner.launch(spec)
        self.workers[int(spec.parent.parent.name), int(spec.parent.name.removeprefix("a"))] = worker
        return worker


def fresh_user_id() -> str:
    return f"stu_{secrets.token_hex(5)}"


def copy_problems(seed: Path, problems: Path) -> None:
    """seed_data/problems into DATA_DIR/problems, as the reset script copies them."""
    for path in seed.rglob("*"):
        target = problems / path.relative_to(seed)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
