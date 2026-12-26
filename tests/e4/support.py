"""Helpers of the E4 API tests. Import this module as tests.e4.support only.

Accounts get bcrypt hashes at CHEAP_COST, so a login costs about a millisecond; session_for() makes a session as login
does, without bcrypt. Checks stands in for bcrypt.checkpw, counting the checks (the expensive operation the throttle
bounds) and how many ran at once. drive() calls the ASGI app the way uvicorn does, one event loop with anyio's 40
request threads, and counts the body messages the app pulls. multipart() builds a POST /api/jobs body.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import bcrypt
from fastapi.testclient import TestClient

from app.common.db import tx
from app.common.types import SubmitRequest, Vector
from app.e2_scheduling.service import insert_job
from app.e4_monitoring.auth import token_hash
from app.e4_monitoring.state import JobState
from tests.helpers import advance

CHEAP_COST: Final = 4
CHEAP_DUMMY: Final = bcrypt.hashpw(b"the dummy matches no password", bcrypt.gensalt(CHEAP_COST))
INSERT_USERS: Final = ("INSERT INTO users (user_id, role, password_hash) "
                       "SELECT * FROM unnest(%s::text[], %s::text[], %s::text[])")
STORED_VECTOR: Final = Vector(100, 64)
BOUNDARY: Final = "e4test7MA4YWxkTrZu0gW"


def make_accounts(count: int, role: str = "student", password: str | None = None) -> list[tuple[str, str]]:
    """count new users of role, written by E4 in capitals as every new account is, each with its own password unless one
    is given; [(user_id, password)]."""
    made = [(f"{role[:3]}_{secrets.token_hex(5)}".upper(), password or secrets.token_urlsafe(9)) for _ in range(count)]
    hashes = [bcrypt.hashpw(pw.encode(), bcrypt.gensalt(CHEAP_COST)).decode() for _, pw in made]
    with tx("E4") as t:
        t.execute(INSERT_USERS, ([u for u, _ in made], [role] * count, hashes))
    return made


def make_account(role: str = "student") -> tuple[str, str]:
    return make_accounts(1, role)[0]


def make_person(user_id: str, role: str = "student", status: str = "active", name: str | None = None,
                password: str | None = None) -> str:
    """The account user_id exactly as spelled, in any state, written by E4; without a password unless one is given."""
    hashed = None if password is None else bcrypt.hashpw(password.encode(), bcrypt.gensalt(CHEAP_COST)).decode()
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, password_hash, name, status) VALUES (%s, %s, %s, %s, %s)",
                  (user_id, role, hashed, name, status))
    return user_id


def give_name(user_id: str, name: str | None) -> None:
    with tx("E4") as t:
        t.execute("UPDATE users SET name = %s WHERE user_id = %s", (name, user_id))


def open_signup(faculty_id: str, code: str, name: str = "5A", seconds: float = 7200.0) -> int:
    """A class of faculty_id whose sign up is open with code; returns its id."""
    with tx("E4") as t:
        row = t.execute("INSERT INTO classes (faculty_id, name, signup_code, signup_ends_at) VALUES (%s, %s, %s, "
                        "clock_timestamp() + make_interval(secs => %s)) RETURNING class_id",
                        (faculty_id, name, code, seconds)).fetchone()
    assert row is not None
    return row[0]


def open_code(user_id: str, code: str = "ABCDEFGH2345", seconds: float = 604800.0) -> str:
    """An open personal code of user_id, written as POST /api/people/{user_id}/code writes it; returns the code."""
    with tx("E4") as t:
        t.execute("INSERT INTO personal_codes VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))",
                  (user_id, hashlib.sha256(code.encode()).hexdigest(), seconds))
    return code


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def login(client: TestClient, user_id: str, password: str) -> str:
    """A token from POST /api/auth/login."""
    reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
    assert reply.status_code == 200, reply.text
    return reply.json()["token"]


def session_for(user_id: str) -> str:
    """A login session for user_id written as login writes it (only the token's SHA-256), without bcrypt."""
    token = secrets.token_urlsafe(32)
    with tx("E4") as t:
        t.execute("INSERT INTO login_sessions VALUES (%s, %s, clock_timestamp() + interval '1 hour')",
                  (token_hash(token), user_id))
    return token


def store_job(user_id: str, state: JobState = "queued", type_code: str = "cpu_bound",
              problem_id: int | None = None) -> int:
    """A job of user_id inserted by E2's insert_job() (as submit() does) and walked to state as make_job() walks
    one; allocated and running jobs hold a real allocation on S0. Its workload type is added first when the
    database has none (the template has no seed), as make_job() does."""
    req = SubmitRequest(type_code, STORED_VECTOR.cpu_millicores, STORED_VECTOR.ram_mib, 0, 5, problem_id=problem_id)
    with tx("E2") as t:
        t.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                  "VALUES (%s, 3, 600) ON CONFLICT DO NOTHING", (type_code,))
        job_id, _ = insert_job(t, user_id, req, 3, "payloads/" + secrets.token_hex(16),
                               "py" if type_code == "python_ml" else "c")
    if state != "queued":
        advance(job_id, state, STORED_VECTOR)
    return job_id


def store_attempt(job_id: int, attempt_no: int = 1, *, started: bool = True, ended: bool = True,
                  verdict: str | None = None, cases: Iterable[tuple[int, str, int]] = ()) -> int:
    """An attempt of job_id written by E1, with its case results (case_no, verdict, time_ms)."""
    with tx("E1") as t:
        row = t.execute(
            "INSERT INTO attempts (job_id, attempt_no, started_at, ended_at, end_reason, verdict) VALUES "
            "(%s, %s, CASE WHEN %s THEN clock_timestamp() END, CASE WHEN %s THEN clock_timestamp() END, "
            "CASE WHEN %s THEN 'completed' END, %s) RETURNING attempt_id",
            (job_id, attempt_no, started, ended, ended, verdict)).fetchone()
        assert row is not None
        for case_no, case_verdict, time_ms in cases:
            t.execute("INSERT INTO test_results VALUES (%s, %s, %s, %s)", (row[0], case_no, case_verdict, time_ms))
    return row[0]


def make_bank(problem_id: int, tags: Sequence[str] = ()) -> None:
    """problem_id published to the bank with tags, written by E1."""
    with tx("E1") as t:
        t.execute("UPDATE problems SET visibility = 'bank' WHERE problem_id = %s", (problem_id,))
        for tag in tags:
            t.execute("INSERT INTO problem_tags VALUES (%s, %s)", (problem_id, tag))


def until(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    """Waits until condition() holds, failing after seconds: a wait on a state, not on luck."""
    pause = threading.Event()
    for _ in range(int(seconds * 1000)):
        if condition():
            return
        pause.wait(0.001)
    raise AssertionError("the condition never held")


def write_tree(root: Path, files: Mapping[str, bytes]) -> None:
    """Each file under root at its relative path, folders made as needed."""
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def multipart(fields: Sequence[tuple[str, str]], files: Sequence[tuple[str, str, bytes]],
              boundary: str = BOUNDARY) -> tuple[str, bytes]:
    """(Content-Type, body) of a multipart/form-data request: the text fields first, then the file parts in
    order, each (name, file name, bytes)."""
    body = bytearray()
    for name, value in fields:
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode()
    for name, file_name, data in files:
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{file_name}"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", bytes(body)


def split_at_first_file(body: bytes) -> tuple[bytes, bytes]:
    """body cut right after the headers of its first file part: (everything up to that part's data, the rest)."""
    at = body.find(b'filename="')
    if at < 0:
        return body, b""
    end = body.index(b"\r\n\r\n", at) + 4
    return body[:end], body[end:]


class Checks:
    """bcrypt.checkpw that counts its calls and the most that ran at once. hold_s keeps each check that long (real
    time, no CPU: a stand-in for bcrypt's cost on the lab PC); gate, when set, makes each check wait for it; started
    is set when a check begins; then, when set, runs at the end of each check, so that a race can start what follows it
    together with something else."""

    def __init__(self, hold_s: float = 0.0) -> None:
        self.hold_s = hold_s
        self.gate: threading.Event | None = None
        self.then: Callable[[], object] | None = None
        self.started = threading.Event()
        self.calls = 0
        self.against: list[bytes] = []  # the hash of each check, in order
        self.running = 0
        self.most = 0
        self._lock = threading.Lock()

    def __call__(self, password: bytes, hashed: bytes) -> bool:
        with self._lock:
            self.calls += 1
            self.against.append(hashed)
            self.running += 1
            self.most = max(self.most, self.running)
        self.started.set()
        try:
            if self.gate is not None:
                self.gate.wait(30)
            if self.hold_s:
                time.sleep(self.hold_s)
            matched = bcrypt.checkpw(password, hashed)
            if self.then is not None:
                self.then()
            return matched
        finally:
            with self._lock:
                self.running -= 1


class Hashes(Checks):
    """bcrypt.hashpw at CHEAP_COST, counted and held as Checks holds a check: what a new password costs."""

    def __init__(self, hold_s: float = 0.0) -> None:
        super().__init__(hold_s)
        self.made = 0

    def make(self, secret: bytes) -> bytes:
        hashed = bcrypt.hashpw(secret, bcrypt.gensalt(CHEAP_COST))
        self(secret, CHEAP_DUMMY)  # counted, gated and held; its verdict does not matter
        self.made += 1
        return hashed


@dataclass
class Reply:
    """One answer of drive(): status, headers (lower-case names), body, and how many body messages the app pulled."""
    status: int
    headers: dict[str, str]
    body: bytes
    pulled: int = 0
    seen: list[str] = field(default_factory=list)

    def json(self) -> Any:
        return json.loads(self.body)


async def call(app: Callable[..., Awaitable[None]], method: str, path: str, *,
               headers: Sequence[tuple[str, str]] = (), chunks: Sequence[bytes] = (),
               client: tuple[str, int] = ("10.0.0.1", 50000),
               end: Literal["complete", "disconnect", "hang"] = "complete") -> Reply:
    """One HTTP request to the ASGI app. chunks are the body's messages, handed out one per receive(). With end
    "complete" the last chunk ends the body; with "disconnect" every chunk says more is coming and then the client
    goes away; with "hang" it never sends the rest. pulled counts the receive() calls that returned a chunk."""
    path_only, _, query = path.partition("?")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path_only, "raw_path": path_only.encode(), "query_string": query.encode(), "root_path": "",
             "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
             "client": client, "server": ("testserver", 80)}
    reply = Reply(0, {}, b"")
    done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if reply.pulled < len(chunks):
            reply.pulled += 1
            return {"type": "http.request", "body": chunks[reply.pulled - 1],
                    "more_body": end != "complete" or reply.pulled < len(chunks)}
        if end == "hang":
            await done.wait()
        return {"type": "http.disconnect"}

    parts: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            reply.status = message["status"]
            reply.headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            parts.append(message.get("body", b""))
            if not message.get("more_body"):
                done.set()

    try:
        await app(scope, receive, send)
    except Exception:  # noqa: BLE001 (Starlette re-raises an endpoint's error after sending its 500, as uvicorn sees)
        if reply.status == 0:
            raise
    reply.body = b"".join(parts)
    return reply


def drive(app: Callable[..., Awaitable[None]], method: str, path: str, **kwargs: Any) -> Reply:
    """call() on a new event loop."""
    return asyncio.run(call(app, method, path, **kwargs))
