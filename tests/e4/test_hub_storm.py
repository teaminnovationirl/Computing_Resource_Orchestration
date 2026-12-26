"""The reconnect storm end to end (the owner's Must 1 of 2026-12-03; slice E4-4).

300 students behind one gateway reconnect their sockets: (a) after a restart, their first attempts spread over 10 s;
(b) after a real hub_inbox_full close, all at once. Each page retries a refused handshake or a retryable close after
min(8 s, 0.5 s x 2^n) x uniform(0.5, 1.0) for its n-th retry, as C-5a's live.js will (a proposal), sends its auth at
once and answers pings. The app runs as under uvicorn: one event loop, the real access query, the caps, the query limiter
and the ticker on the RealClock.
"""
from __future__ import annotations

import asyncio
import itertools
import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field

import pytest
from fastapi import FastAPI

from app.common.clock import RealClock
from app.config import Config
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import Auth
from app.e4_monitoring.hub import (INBOX_MAX, QUERIES_AT_ONCE, REPLACED, SERVER_ERROR, SLOW, TOO_MANY, TRY_AGAIN,
                                   UNAUTHENTICATED_AN_ADDRESS, UNAUTHORIZED, Hub)
from tests.e4.sockets import Socket
from tests.e4.support import CHEAP_DUMMY, Checks, make_accounts, session_for

STUDENTS = 300
ARRIVALS_S = 10.0
DONE_S = 60.0
ADDRESS = "10.0.0.1"
RETRIED = frozenset({SLOW, TOO_MANY, SERVER_ERROR, TRY_AGAIN})  # not 4401 (the login), nor 4409 (waits for focus)


def backoff(retry: int, rng: random.Random) -> float:
    return min(8.0, 0.5 * 2**retry) * rng.uniform(0.5, 1.0)


@dataclass
class Student:
    """One student's page: its refusals ("refused" for a handshake, else the close code) and when each hello came."""
    user_id: str
    token: str
    refusals: list[str] = field(default_factory=list)
    hellos: list[float] = field(default_factory=list)


class Storm:
    """The pages of one storm, on the running loop."""

    def __init__(self, app: FastAPI, students: list[Student], seed: int) -> None:
        self.app, self.students = app, students
        self.rng = random.Random(seed)
        self.stop = asyncio.Event()
        self.start = time.monotonic()
        self.ports = itertools.count(20000)

    async def page(self, student: Student, delay: float) -> None:
        """Connects after delay, retries with backoff and jitter, answers pings, reconnects after a retried close."""
        await asyncio.sleep(delay)
        retry = 0
        while not self.stop.is_set():
            socket = Socket(self.app, (ADDRESS, next(self.ports)))
            if not await socket.open():
                student.refusals.append("refused")
            else:
                await socket.send({"type": "auth", "token": student.token})
                hello = await socket.receive(DONE_S)
                if hello is not None and hello["type"] == "hello":
                    student.hellos.append(time.monotonic() - self.start)
                    retry = 0
                    if await self.listen(socket):
                        return
                student.refusals.append(str(socket.close_code))
                if socket.close_code not in RETRIED:
                    return  # the page would go to the login: the test fails on it
            await asyncio.sleep(backoff(retry, self.rng))
            retry += 1

    async def listen(self, socket: Socket) -> bool:
        """Answers pings until the socket ends (False) or the storm stops (True)."""
        while not self.stop.is_set():
            try:
                message = await socket.receive(0.5)
            except TimeoutError:
                continue
            if message is None:
                return False
            if message["type"] == "ping":
                await socket.send({"type": "pong"})
        return True

    async def until_all(self, hellos: int, since: float) -> float:
        """Waits until every student has had hellos hellos, at most DONE_S after since; the seconds it took."""
        while time.monotonic() - since < DONE_S:
            if all(len(student.hellos) >= hellos for student in self.students):
                break
            await asyncio.sleep(0.05)
        return time.monotonic() - since


def _app(config: Config) -> tuple[FastAPI, Hub]:
    clock = RealClock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install(app, config, clock, auth=Auth(config, clock, dummy_hash=CHEAP_DUMMY, check=Checks()))
    return app, app.state.hub


def _students() -> list[Student]:
    return [Student(user_id, session_for(user_id)) for user_id, _password in make_accounts(STUDENTS)]


def _report(name: str, students: list[Student], hub: Hub, took: float) -> Counter[str]:
    refusals = Counter(refusal for student in students for refusal in student.refusals)
    print(f"\nreconnect storm ({name}): {STUDENTS} students, all in after {took:.1f} s; refusals {dict(refusals)}, "
          f"at most {max(len(s.refusals) for s in students)} for one student; at most "
          f"{hub.stats.most_unauthenticated} unauthenticated and {hub.stats.most_queries} queries at once")
    return refusals


def _assert_storm(students: list[Student], hub: Hub, users: dict[str, int], took: float, hellos: int) -> None:
    assert took < DONE_S
    assert [len(student.hellos) for student in students] == [hellos] * STUDENTS
    assert users == {student.user_id: 1 for student in students}
    assert hub.stats.most_unauthenticated <= UNAUTHENTICATED_AN_ADDRESS
    assert hub.stats.most_queries <= QUERIES_AT_ONCE
    seen = {refusal for student in students for refusal in student.refusals}
    assert not {str(UNAUTHORIZED), str(REPLACED), str(TOO_MANY)} & seen, seen


async def _restart(app: FastAPI, hub: Hub, students: list[Student]) -> tuple[Storm, dict[str, int], float]:
    hub.start(asyncio.get_running_loop())
    storm = Storm(app, students, seed=7)
    pages = [asyncio.create_task(storm.page(student, ARRIVALS_S * n / STUDENTS))
             for n, student in enumerate(students)]
    took = await storm.until_all(1, storm.start)
    users = hub.users()
    storm.stop.set()
    await asyncio.gather(*pages)
    assert await hub.stop(10.0)
    return storm, users, took


@pytest.mark.slow
def test_300_sockets_from_one_address_after_a_restart_are_all_in_within_60_s(db, config: Config):
    """Must 1, case (a). Catches an address cap that refuses a lab behind one gateway for good, a slot not given back
    at auth, a 4401 or 4429 for a valid page, and more queries or unauthenticated sockets at once than the caps."""
    app, hub = _app(config)
    students = _students()
    _storm, users, took = asyncio.run(_restart(app, hub, students))
    _report("restart", students, hub, took)
    _assert_storm(students, hub, users, took, hellos=1)


async def _flood(app: FastAPI, hub: Hub, students: list[Student]) -> tuple[dict[str, int], float]:
    hub.start(asyncio.get_running_loop())
    storm = Storm(app, students, seed=11)
    pages = [asyncio.create_task(storm.page(student, 2.0 * n / STUDENTS)) for n, student in enumerate(students)]
    assert await storm.until_all(1, storm.start) < DONE_S
    flooded = threading.Event()

    def flood() -> None:
        for k in range(INBOX_MAX + 1):
            hub.publish({"type": "evaluation", "lab_session_id": k, "kind": "flood", "at": None})
        flooded.set()

    threading.Thread(target=flood, name="flood").start()
    flooded.wait(60)  # the loop is held while the inbox overflows, as by a long stall
    closed_at = time.monotonic()
    took = await storm.until_all(2, closed_at)
    users = hub.users()
    storm.stop.set()
    await asyncio.gather(*pages)
    assert await hub.stop(10.0)
    return users, took


@pytest.mark.slow
def test_300_sockets_closed_by_a_full_inbox_are_all_back_within_60_s(db, config: Config):
    """Must 1, case (b): a real hub_inbox_full close, every page reconnecting at once. Catches the same as case (a)
    under a burst no restart spreads, and a retry path never taken (at least one handshake is refused)."""
    app, hub = _app(config)
    students = _students()
    users, took = asyncio.run(_flood(app, hub, students))
    refusals = _report("full inbox", students, hub, took)
    _assert_storm(students, hub, users, took, hellos=2)
    assert refusals[str(SLOW)] == STUDENTS
    assert refusals["refused"] >= 1
    assert hub.stats.dropped == 1
