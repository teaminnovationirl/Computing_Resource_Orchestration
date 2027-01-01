"""Helpers of the system tests (plan 12.3, slice C-1b). Import this module as tests.system.support only.

Served runs the real server in a thread of the test process: create_app() under uvicorn_config(), the one way main()
builds it, on a loopback port. While it runs, its lifespan's pool is the process's pool, so the helpers of tests.helpers
and tests.e4.support that write through tx() work beside it. Page is a browser page on WS /ws/events: it signs in,
answers pings and keeps every job_state event it receives. Peer is a client on a raw socket, for what no HTTP library
would send.
"""
from __future__ import annotations

import json
import re
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Protocol

import httpx
import psycopg
import uvicorn
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from websockets.sync.client import ClientConnection, connect

from app.common.db import close_pool, init_pool, tx
from app.config import Config
from app.connections import Limits
from app.e1_execution.launcher import Launcher, Worker
from app.edge import LIMITS, Edge, uvicorn_config
from app.main import Running, create_app
from tests.helpers import assert_invariants

HOST: Final = "127.0.0.1"
LIFECYCLE: Final = ("queued", "admitted", "allocated", "running", "completed", "released")
PROBLEM: Final = 12  # db/demo.sql's problem, its ten cases in seed_data/problems/12
STUDENT: Final = "01FE24BCS901"  # db/demo.sql's students, password demo-student
OTHER_STUDENT: Final = "01FE24BCS902"
STUDENT_PASSWORD: Final = "demo-student"  # noqa: S105 (db/demo.sql's documented demo password)
ADMIN: Final = "ADM001"
ADMIN_PASSWORD: Final = "demo-admin"  # noqa: S105 (db/demo.sql's documented demo password)
RUNNING: Final = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+)")  # uvicorn's line once a server is up
# FakeRunner programs (its markers): every case's expected output, so Accepted 10/10; the input echoed; a long sleep.
ACCEPTED_C: Final = b"// fake: print-expected\nint main(void) { return 0; }\n"
ECHO_C: Final = b"// fake: echo\nint main(void) { return 0; }\n"
SLEEP_C: Final = b"// fake: sleep 100\nint main(void) { return 0; }\n"
NAP_C: Final = b"// fake: sleep 3\nint main(void) { return 0; }\n"
# Real programs for SANDBOX_BACKEND=docker (E1-3a), by the source name a page uploads: problem 12 (the sum of n
# integers, 64 bits), Accepted 10/10, and an echo of stdin for a Run.
SUM: Final = {
    "prog.c": b'#include <stdio.h>\nint main(void) {\n    long long n, x, sum = 0;\n'
              b'    if (scanf("%lld", &n) != 1) return 1;\n'
              b'    for (long long i = 0; i < n; i++) { if (scanf("%lld", &x) != 1) return 1; sum += x; }\n'
              b'    printf("%lld\\n", sum);\n    return 0;\n}\n',
    "prog.cpp": b"#include <iostream>\nint main() {\n    long long n, x, sum = 0;\n    std::cin >> n;\n"
                b"    for (long long i = 0; i < n; i++) { std::cin >> x; sum += x; }\n"
                b'    std::cout << sum << "\\n";\n    return 0;\n}\n',
    "Main.java": b"import java.util.Scanner;\npublic class Main {\n    public static void main(String[] args) {\n"
                 b"        Scanner in = new Scanner(System.in);\n        int n = in.nextInt();\n        long sum = 0;\n"
                 b"        for (int i = 0; i < n; i++) sum += in.nextLong();\n        System.out.println(sum);\n"
                 b"    }\n}\n",
    "prog.py": b"import sys\ndata = sys.stdin.read().split()\nn = int(data[0])\n"
               b"print(sum(int(x) for x in data[1:1 + n]))\n",
}
ECHO: Final = {
    "prog.c": b"#include <stdio.h>\nint main(void) { int c; while ((c = getchar()) != EOF) putchar(c); return 0; }\n",
    "prog.cpp": b"#include <iostream>\nint main() { char c; while (std::cin.get(c)) std::cout.put(c); return 0; }\n",
    "Main.java": b"public class Main {\n    public static void main(String[] args) throws Exception {\n"
                 b"        System.out.write(System.in.readAllBytes());\n        System.out.flush();\n    }\n}\n",
    "prog.py": b"import sys\nsys.stdout.write(sys.stdin.read())\n",
}
# A Run that outlives its input's limit, 5 s for C: the job is still running a while after it starts.
SLEEPER_C: Final = b"#include <unistd.h>\nint main(void) { sleep(60); return 0; }\n"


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

    def __init__(self, config: Config, *, port: int = 0, limits: Limits = LIMITS, **seams: Any) -> None:
        self.config = config
        self.app = create_app(config, **seams)
        self.server = uvicorn.Server(uvicorn_config(self.app, host="127.0.0.1", port=port, limits=limits))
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

    @property
    def edge(self) -> Edge:
        return self.app.state.edge

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.url, timeout=30)

    def stop(self, seconds: float = 90.0) -> None:
        """A graceful stop, as a signal asks for one: uvicorn ends its connections, then the lifespan's shutdown."""
        self.server.should_exit = True
        self.thread.join(seconds)
        assert not self.thread.is_alive(), "the server did not stop"


class HasPort(Protocol):
    """A server on loopback: Served here, or test_edge.py's small app."""
    port: int


class Peer:
    """A client on a raw socket, from host's address."""

    def __init__(self, server: HasPort, host: str = HOST, window: int | None = None) -> None:
        self.sock = socket.socket()
        if window is not None:  # what this side takes in without reading it
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, window)
        self.sock.settimeout(6)
        self.sock.bind((host, 0))
        self.sock.connect((HOST, server.port))
        self._read = b""

    def __enter__(self) -> Peer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sock.close()

    def send(self, data: bytes) -> Peer:
        self.sock.sendall(data)
        return self

    def _more(self) -> bool:
        data = self.sock.recv(262144)
        self._read += data
        return bool(data)

    def reply(self) -> tuple[int, dict[str, str], bytes]:
        """The next answer: its status, headers and body."""
        while b"\r\n\r\n" not in self._read:
            assert self._more(), f"the connection ended before an answer: {self._read[:100]!r}"
        head, _, rest = self._read.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
        self._read, size = rest, int(headers.get("content-length", "0"))
        while len(self._read) < size:
            assert self._more(), f"the answer was cut at {len(self._read)} of {size} bytes"
        body, self._read = self._read[:size], self._read[size:]
        return int(lines[0].split()[1]), headers, body

    def rest(self) -> bytes:
        """What still comes until the server ends the connection; ConnectionError when it resets it."""
        while self._more():
            pass
        data, self._read = self._read, b""
        return data

    def ended(self) -> bool:
        """Whether the server has ended the connection: an end or a reset, with nothing before it."""
        try:
            return self.rest() == b""
        except ConnectionError:
            return True

    def upgrade(self, path: str = "/ws") -> Peer:
        """The WebSocket handshake; what comes after it is left to be read."""
        self.send(handshake(path))
        status, _, _ = self.reply()
        assert status == 101, status
        return self


def handshake(path: str = "/ws", more: bytes = b"", body: bytes = b"") -> bytes:
    return (b"GET %s HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n%s\r\n%s" % (path.encode(), more, body))


class Relay:
    """Stands between a server and its database on a loopback port of its own. mute() makes the connections open now go
    silent, as a network that fails: nothing passes and neither side learns of it. Later connections pass."""

    def __init__(self, url: str) -> None:
        there = conninfo_to_dict(url)
        self._database = (str(there["host"]), int(there["port"] or 5432))
        self._server = socket.create_server((HOST, 0))
        self._pairs: list[tuple[socket.socket, socket.socket]] = []
        self._muted: set[socket.socket] = set()
        self.url = make_conninfo(url, host=HOST, port=self._server.getsockname()[1])
        threading.Thread(target=self._accept, name="relay", daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                near, _ = self._server.accept()
            except OSError:
                return  # close()
            far = socket.create_connection(self._database)
            self._pairs.append((near, far))
            for source, to in ((near, far), (far, near)):
                threading.Thread(target=self._pass_on, args=(source, to), name="relay", daemon=True).start()

    def _pass_on(self, source: socket.socket, to: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                if source not in self._muted:
                    to.sendall(data)
            if source not in self._muted:
                to.shutdown(socket.SHUT_WR)
        except OSError:
            return  # one side is gone

    def mute(self) -> None:
        self._muted.update(one for pair in self._pairs for one in pair)

    def close(self) -> None:
        self._server.close()
        for one in [one for pair in self._pairs for one in pair]:
            one.close()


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
    """problem_id into the bank, so a student may submit it outside a sitting (E4-8 brings the sittings' requests). The
    demo's draft exam, for which problem 12 waits unseen (EV003), is cancelled first."""
    with tx("E2") as t:
        t.execute("UPDATE lab_sessions SET status = 'cancelled' WHERE lab_session_id = 7")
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
    """A signed-in page on the hub: hello read, every job_state event kept by job_id with its seq, and every list of
    alerts, the newest last."""
    socket: ClientConnection
    hello: dict[str, Any]
    events: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    lists: list[dict[str, Any]] = field(default_factory=list)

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

    def alert(self, kind: str) -> dict[str, Any] | None:
        """The entry of kind in the newest list."""
        return next((one for one in (self.lists[-1]["alerts"] if self.lists else []) if one["kind"] == kind), None)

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
            elif message.get("type") == "alerts":
                self.lists.append(message)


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


def started(launcher: Kept, job_id: int, attempt_no: int, seconds: float = 30.0) -> int:
    """Waits until attempt attempt_no of the job runs: its worker launched, the job running and the attempt's liveness
    row alive. Returns the attempt's id. seconds bounds a failing test; it is never a pause."""

    def alive() -> bool:
        if (job_id, attempt_no) not in launcher.workers or state_of(job_id) != "running":
            return False
        with tx("E4") as t:
            row = t.execute("SELECT w.status::text FROM attempts a JOIN worker_liveness w ON w.attempt_id = a.attempt_id "
                            "WHERE a.job_id = %s AND a.attempt_no = %s", (job_id, attempt_no)).fetchone()
        return row is not None and row[0] == "alive"

    wait_for(alive, seconds, f"attempt {attempt_no} of job {job_id} running")
    with tx("E4") as t:
        row = t.execute("SELECT attempt_id FROM attempts WHERE job_id = %s AND attempt_no = %s",
                        (job_id, attempt_no)).fetchone()
    assert row is not None
    attempt_id: int = row[0]
    return attempt_id


def kill(launcher: Kept, job_id: int, attempt_no: int) -> int:
    """Kills attempt attempt_no's worker once it runs, as a crash would; returns the attempt's id."""
    attempt_id = started(launcher, job_id, attempt_no)
    launcher.workers[job_id, attempt_no].kill()
    return attempt_id


def moves(job_id: int) -> list[tuple[str, str, str, datetime]]:
    """(to_state, actor, reason, at) of each move of the job."""
    with tx("E4") as t:
        rows = t.execute("SELECT to_state::text, actor, reason, at FROM job_state_history WHERE job_id = %s "
                         "ORDER BY event_id", (job_id,)).fetchall()
    return [(state, actor, reason, at) for state, actor, reason, at in rows]


def ended_by_losses(job_id: int, losses: int) -> bool:
    """The job released after its losses-th failure: its end once its retries are used up."""
    states = [state for state, *_ in moves(job_id)]
    return states.count("failed") == losses and states[-1] == "released"


def served_port(log: Path, child: subprocess.Popen[bytes]) -> int:
    """The port a child server (`python -m app.main --port 0`) bound, from uvicorn's line in server.log."""
    found: list[int] = []

    def up() -> bool:
        assert child.poll() is None, f"the server exited with {child.returncode}"
        match = RUNNING.search(log.read_text(encoding="utf-8")) if log.is_file() else None
        if match is not None:
            found.append(int(match.group(1)))
        return bool(found)

    wait_for(up, 60, "the child server's startup")
    return found[0]


def advisory_locks(sysdb: SysDb) -> int:
    """The advisory locks held on sysdb's database: the instance lock of a server that runs on it."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        row = conn.execute("SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                           "WHERE l.locktype = 'advisory' AND d.datname = %s", (sysdb.name,)).fetchone()
    assert row is not None
    count: int = row[0]
    return count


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
