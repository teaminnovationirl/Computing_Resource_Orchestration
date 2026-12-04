"""The hub's socket protocol on the database (slice E4-4): auth within 5 s through the access query every route runs,
section 19's subscription checks, section 21's message caps, the caps before accept, pings and the re-check (the
owner's focus 2 and 4 of 2026-12-03). The hub runs on the FakeClock; each test syncs with its ticker thread."""
from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.common.clock import FakeClock
from app.e4_monitoring import hub as hub_module
from app.e4_monitoring.auth import Caller, end_session, owns_evaluation, token_hash
from app.e4_monitoring.hub import (ACCESS, POLICY, REFUSALS_MAX, REPLACED, SERVER_ERROR, SLOW, TOO_BIG, TOO_MANY,
                                   TRY_AGAIN, UNAUTHENTICATED_AN_ADDRESS, UNAUTHORIZED)
from tests.e4.sockets import Driver, Page
from tests.e4.support import bearer, make_account, session_for, until
from tests.helpers import TempDb, logged


class Counted:
    """A function with its calls counted, from any thread."""

    def __init__(self, fn: Callable[..., Any]) -> None:
        self.fn = fn
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, *args: Any) -> Any:
        with self._lock:
            self.calls += 1
        return self.fn(*args)


def evaluation(db: TempDb, faculty_id: str) -> int:
    """An evaluation (a lab_sessions row) as E2-8 will write it, written as the owner: E4 only reads E2's tables."""
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        row = conn.execute("INSERT INTO lab_sessions (faculty_id, kind, opens_at, closes_at) VALUES "
                           "(%s, 'lab', now(), now() + interval '1 hour') RETURNING lab_session_id",
                           (faculty_id,)).fetchone()
    assert row is not None
    return row[0]


def signed_in(driver: Driver, role: str = "student") -> tuple[Page, str, str]:
    """A page authenticated as a new account of role: the page, its user_id and its token."""
    user_id = make_account(role)[0]
    token = session_for(user_id)
    page = driver.connect()
    page.auth(token)
    return page, user_id, token


def tick(driver: Driver, clock: FakeClock, seconds: float) -> None:
    """Moves the fake time, then waits until the ticker has seen it and its tick has run on the loop."""
    clock.advance(seconds)
    clock.wait_for_waiters(1)
    driver.settle()


def without_sent_at(message: dict[str, Any] | None) -> dict[str, Any]:
    assert message is not None, "the socket ended"
    return {key: value for key, value in message.items() if key != "sent_at"}


# --- authentication -----------------------------------------------------------------------------------------------------

def test_a_socket_that_does_not_authenticate_within_5_s_is_closed_4401(live: Callable[..., Driver],
                                                                       clock: FakeClock):
    """Focus 2. Catches a socket that may stay without authenticating, holding its address's slot: open at 4.9 s,
    closed 4401 by the tick after 5 s."""
    driver = live()
    page = driver.connect()
    clock.wait_for_waiters(1)
    tick(driver, clock, 4.9)
    assert not page.ended
    tick(driver, clock, 1.0)
    assert page.closed() == UNAUTHORIZED


def test_the_auth_deadline_ends_when_the_auth_message_arrives(live: Callable[..., Driver], clock: FakeClock):
    """Must 1's finding. Catches a valid socket closed 4401 (the page would go to the login) because the database was
    slow to answer its auth query: the 5 s count stops when the auth message comes."""
    gate = threading.Event()

    def slow(hashed: str | None, address: str) -> Caller:
        gate.wait(30)
        return ACCESS.load(hashed, address)

    driver = live(load=slow)
    page = driver.connect()
    page.send({"type": "auth", "token": session_for(make_account()[0])})
    clock.wait_for_waiters(1)
    for _ in range(3):
        tick(driver, clock, 5.0)
    assert not page.ended
    gate.set()
    hello = page.receive()
    assert hello is not None and hello["type"] == "hello"


@pytest.mark.parametrize(("name", "message", "code", "queries"), [
    ("a malformed token", {"type": "auth", "token": "short"}, UNAUTHORIZED, 0),
    ("an unknown token", {"type": "auth", "token": "A" * 43}, UNAUTHORIZED, 1),
    ("another message first", {"type": "pong"}, POLICY, 0),
    ("an extra key", {"type": "auth", "token": "A" * 43, "user_id": "x"}, POLICY, 0),
    ("not JSON", "{", POLICY, 0),
    ("not an object", "[1]", POLICY, 0),
    ("a binary frame", b"\x00\x01", POLICY, 0),
    ("over 4 KiB", "x" * 4097, TOO_BIG, 0),
    ("over 4 KiB in UTF-8", '"' + "é" * 2048 + '"', TOO_BIG, 0),
    ("nested 2,000 deep", "[" * 2000 + "]" * 2000, POLICY, 0),
])
def test_a_refused_first_message_closes_with_its_code(live: Callable[..., Driver], name: str, message: object,
                                                      code: int, queries: int):
    """Focus 2 and section 21. Catches a cap checked after the parse, a malformed token that still costs a query,
    deep nesting that escapes as an error, and a refusal that leaves the socket open."""
    load = Counted(ACCESS.load)
    driver = live(load=load)
    page = driver.connect()
    if isinstance(message, bytes):
        page.send_bytes(message)
    else:
        page.send(message)
    assert page.closed() == code, name
    assert load.calls == queries


def test_an_expired_session_and_a_database_error_refuse_the_auth(live: Callable[..., Driver], db: TempDb,
                                                                  json_log: Path):
    """Catches an expired session that still authenticates, and a database error that leaves the socket open or
    closes it 4401 (which would send the page to the login): it closes 1011, which the page retries."""
    driver = live()
    user_id = make_account()[0]
    expired = session_for(user_id)
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        conn.execute("UPDATE login_sessions SET expires_at = now() - interval '1 second' WHERE token_hash = %s",
                     (token_hash(expired),))
    page = driver.connect()
    page.send({"type": "auth", "token": expired})
    assert page.closed() == UNAUTHORIZED

    def broken(_hashed: str | None, _address: str) -> Caller:
        raise psycopg.OperationalError("the server closed the connection")

    failing = live(load=broken)
    page = failing.connect()
    page.send({"type": "auth", "token": session_for(user_id)})
    assert page.closed() == SERVER_ERROR
    assert len(logged(json_log, "hub_auth_failed")) == 1


def test_hello_gives_each_role_its_topics(live: Callable[..., Driver]):
    """Section 15. Catches a student given the staff topic, staff without it, and a hello with other fields."""
    driver = live()
    for role, staff in (("student", False), ("faculty", True), ("administrator", True)):
        user_id = make_account(role)[0]
        hello = driver.connect().auth(session_for(user_id))
        assert without_sent_at(hello) == {"type": "hello", "user_id": user_id, "role": role,
                                          "topics": [f"user:{user_id}", *(["staff"] if staff else [])]}


def test_eleven_messages_within_a_second_close_the_socket_4429(live: Callable[..., Driver], clock: FakeClock):
    """Section 21. Catches a socket that may send without a limit: 10 messages a second pass, the 11th closes it."""
    driver = live()
    page, _user_id, _token = signed_in(driver)  # 1 message
    for _ in range(9):
        page.send({"type": "pong"})
    driver.settle()  # all 9 read at the time they were sent, before the clock moves
    clock.wait_for_waiters(1)
    tick(driver, clock, 1.0)
    for _ in range(10):
        page.send({"type": "pong"})
    driver.settle()
    assert not page.ended
    page.send({"type": "pong"})
    assert page.closed() == TOO_MANY


# --- subscriptions (focus 2) ---------------------------------------------------------------------------------------------

def test_a_student_subscribes_only_to_their_own_topics_and_a_refusal_tells_nothing(live: Callable[..., Driver],
                                                                                   db: TempDb):
    """Focus 2. Catches a student reaching another user's topic, an evaluation that is not theirs, a monitor or the
    staff topic, a refusal that differs between an evaluation that exists and one that does not (ids are
    sequential), a query spent on a student's refusal, and an event of a refused topic reaching the student."""
    owns = Counted(owns_evaluation)
    driver = live(owns=owns)
    page, user_id, _token = signed_in(driver)
    other = make_account()[0]
    theirs = evaluation(db, make_account("faculty")[0])
    missing = theirs + 1000
    asked: list[tuple[str, object, str]] = [
        ("user", other, "refused"), ("user", user_id, "subscribed"),
        ("evaluation", theirs, "refused"), ("evaluation", missing, "refused"),
        ("monitor", theirs, "refused"), ("monitor", missing, "refused"),
        ("staff", None, "refused"), ("system", None, "subscribed"),
    ]
    for topic, ident, outcome in asked:
        assert without_sent_at(page.subscribe(topic, ident)) == {"type": outcome, "topic": topic, "id": ident}
    assert owns.calls == 0
    driver.hub.publish({"type": "alert", "kind": "test", "job_id": 1})
    driver.hub.publish({"type": "evaluation", "lab_session_id": theirs, "kind": "announcement", "at": None})
    driver.hub.publish({"type": "monitor", "lab_session_id": theirs, "kind": "rows", "at": None})
    driver.hub.publish({"type": "job_state", "job_id": 2, "user_id": other, "state": "queued", "at": None})
    driver.hub.publish({"type": "job_state", "job_id": 3, "user_id": user_id, "state": "queued", "at": None})
    marker = page.receive()
    assert marker is not None and (marker["topic"], marker["job_id"]) == (f"user:{user_id}", 3)
    driver.settle()
    assert page.waiting() == []


def test_monitor_topics_need_the_evaluations_staff(live: Callable[..., Driver], db: TempDb):
    """Focus 2. Catches an ownership check that admits any faculty member, one that differs in answer or cost
    between another's evaluation and a missing one (one query each), and monitor events reaching other staff."""
    owns = Counted(owns_evaluation)
    driver = live(owns=owns)
    owner, owner_id, _ = signed_in(driver, "faculty")
    other, _, _ = signed_in(driver, "faculty")
    admin, _, _ = signed_in(driver, "administrator")
    mine = evaluation(db, owner_id)
    missing = mine + 1000
    cases: list[tuple[Page, str, int, str]] = [
        (owner, "monitor", mine, "subscribed"), (other, "monitor", mine, "refused"),
        (other, "monitor", missing, "refused"), (other, "evaluation", mine, "refused"),
        (admin, "monitor", mine, "subscribed"), (admin, "monitor", missing, "refused"),
        (owner, "evaluation", mine, "subscribed"),
    ]
    for page, topic, ident, outcome in cases:
        calls = owns.calls
        assert without_sent_at(page.subscribe(topic, ident)) == {"type": outcome, "topic": topic, "id": ident}
        assert owns.calls == calls + 1, (topic, ident)
    driver.hub.publish({"type": "monitor", "lab_session_id": mine, "kind": "rows", "at": None, "rows": ["x"]})
    for page in (owner, admin):
        got = page.receive()
        assert without_sent_at(got) == {"topic": f"monitor:{mine}", "seq": 1, "type": "monitor",
                                        "lab_session_id": mine, "kind": "rows", "at": None}
    driver.settle()
    assert other.waiting() == []


def test_refusals_and_topics_are_capped(live: Callable[..., Driver], db: TempDb):
    """Section 21. Catches a socket that may probe ids without end (the 9th refusal closes it 1008) and one that
    holds any number of topics (past 8 the answer is a refusal, with no query)."""
    owns = Counted(owns_evaluation)
    driver = live(owns=owns)
    student, _, _ = signed_in(driver)
    for n in range(REFUSALS_MAX):
        assert student.subscribe("monitor", 1 + n)["type"] == "refused"
    student.send({"type": "subscribe", "topic": "monitor", "id": 99})
    assert student.closed() == POLICY
    faculty, faculty_id, _ = signed_in(driver, "faculty")
    owned = [evaluation(db, faculty_id) for _ in range(6)]
    assert faculty.subscribe("system")["type"] == "subscribed"
    for lab_session_id in owned[:5]:
        assert faculty.subscribe("monitor", lab_session_id)["type"] == "subscribed"  # 8 topics now
    calls = owns.calls
    assert faculty.subscribe("monitor", owned[5])["type"] == "refused"
    assert owns.calls == calls


@pytest.mark.parametrize("message", [
    {"type": "subscribe", "topic": "monitor"},
    {"type": "subscribe", "topic": "monitor", "id": "7"},
    {"type": "subscribe", "topic": "monitor", "id": True},
    {"type": "subscribe", "topic": "monitor", "id": 2**63},
    {"type": "subscribe", "topic": "system", "id": 1},
    {"type": "subscribe", "topic": "user", "id": "a b"},
    {"type": "subscribe", "topic": "jobs"},
    {"type": "subscribe", "topic": "system", "extra": 1},
    {"type": "auth", "token": "A" * 43},
    {"type": "pong", "sent_at": "x"},
])
def test_a_malformed_message_after_auth_closes_1008(live: Callable[..., Driver], message: dict[str, Any]):
    """Section 17's grammar. Catches a malformed subscribe answered as a refusal (which would count no probe) or
    taken as another topic, and a second auth."""
    page, _, _ = signed_in(live())
    page.send(message)
    assert page.closed() == POLICY


# --- pings and the re-check (focus 4) ---------------------------------------------------------------------------------

def test_a_silent_socket_closes_at_40_s_and_one_that_answers_pings_stays_10_minutes(
        live: Callable[..., Driver], clock: FakeClock, json_log: Path):
    """Focus 4. Catches a half-open socket that is never closed (its page would wait for events that never come) and
    a live one closed: the hub pings every 20 s; the page that answers stays 10 minutes through its re-checks, the
    one that does not is closed 4408 (hub_silent_closed) at 40 s."""
    driver = live()
    alive, _, _ = signed_in(driver)
    silent, silent_id, _ = signed_in(driver)
    clock.wait_for_waiters(1)
    pings, closed_at = 0, None
    for second in range(1, 601):
        tick(driver, clock, 1.0)
        for message in alive.waiting():
            if message["type"] == "ping":
                pings += 1
                alive.send({"type": "pong"})
        if closed_at is None and silent_id not in driver.users():
            closed_at = second
    assert closed_at == 40
    assert silent.closed() == SLOW
    assert pings == 30 and not alive.ended
    assert [record["user_id"] for record in logged(json_log, "hub_silent_closed")] == [silent_id]


def _answer_pings(pages: list[Page]) -> None:
    for page in pages:
        if not page.ended:
            for message in page.waiting():
                if message["type"] == "ping":
                    page.send({"type": "pong"})


def test_the_recheck_closes_an_ended_session_and_a_changed_role_4401(live: Callable[..., Driver],
                                                                     clock: FakeClock, db: TempDb):
    """Section 19. Catches a socket that outlives its session or its user's role: the access query runs again every
    60 s, and a session ended without a logout, or a role changed, closes the socket 4401; an unchanged one stays."""
    driver = live()
    ended, _, ended_token = signed_in(driver)
    changed, changed_id, _ = signed_in(driver)
    kept, kept_id, _ = signed_in(driver)
    end_session(token_hash(ended_token))
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        conn.execute("UPDATE users SET role = 'faculty' WHERE user_id = %s", (changed_id,))
    clock.wait_for_waiters(1)
    for _ in range(59):
        tick(driver, clock, 1.0)
        _answer_pings([ended, changed, kept])
    assert not ended.ended and not changed.ended
    tick(driver, clock, 1.0)
    assert ended.closed() == UNAUTHORIZED and changed.closed() == UNAUTHORIZED
    until(lambda: driver.hub.stats.rechecks == 3)  # the code review's T2: kept's re-check ended, then look
    assert driver.users() == {kept_id: 1}


def test_a_database_error_in_the_recheck_closes_nothing(live: Callable[..., Driver], clock: FakeClock,
                                                       json_log: Path):
    """Catches a database outage that would close every socket at its re-check (every page would reconnect into
    the outage): the socket stays and hub_recheck_failed is logged once."""
    calls = {"n": 0}

    def flaky(hashed: str | None, address: str) -> Caller:
        calls["n"] += 1
        if calls["n"] > 1:
            raise psycopg.OperationalError("the server closed the connection")
        return ACCESS.load(hashed, address)

    driver = live(load=flaky)
    page, user_id, _ = signed_in(driver)
    clock.wait_for_waiters(1)
    for _ in range(61):
        tick(driver, clock, 1.0)
        _answer_pings([page])
    until(lambda: driver.hub.stats.rechecks == 1)  # the code review's T2: the re-check ended, then look
    assert calls["n"] == 2 and driver.users() == {user_id: 1}
    assert len(logged(json_log, "hub_recheck_failed")) == 1


# --- caps, replacement, logout ------------------------------------------------------------------------------------

def test_an_address_holds_20_unauthenticated_sockets_and_a_lab_is_one_address(live: Callable[..., Driver]):
    """Section 19, with the security review's finding 2 (D-240): at its cap a newcomer closes its address's oldest
    idle socket (1013). Catches an address that may hold more than 20 unauthenticated sockets, a slot not given back
    at auth, an IPv6 host escaping by moving within its /64, and one address's limit holding another's."""
    driver = live()
    waiting = [driver.connect() for _ in range(UNAUTHENTICATED_AN_ADDRESS)]
    assert all(page.accepted for page in waiting)
    assert driver.connect().accepted and waiting[0].closed() == TRY_AGAIN
    assert driver.hub.stats.evicted == 1
    assert driver.connect("10.0.0.2").accepted and driver.hub.stats.evicted == 1
    waiting[1].auth(session_for(make_account()[0]))
    assert driver.connect().accepted and driver.hub.stats.evicted == 1
    assert driver.connect().accepted and waiting[2].closed() == TRY_AGAIN
    assert driver.hub.stats.evicted == 2
    v6 = [driver.connect(f"2001:db8::{n + 1:x}") for n in range(UNAUTHENTICATED_AN_ADDRESS)]
    assert all(page.accepted for page in v6) and driver.hub.stats.evicted == 2
    assert driver.connect("2001:db8::ffff:1").accepted and v6[0].closed() == TRY_AGAIN
    assert driver.connect("2001:db8:0:1::1").accepted and driver.hub.stats.evicted == 3
    assert driver.hub.stats.most_unauthenticated == UNAUTHENTICATED_AN_ADDRESS


def test_the_hub_refuses_sockets_past_its_cap_and_while_not_running(app: FastAPI, live: Callable[..., Driver],
                                                                   monkeypatch: pytest.MonkeyPatch):
    """Catches a hub that takes sockets without a cap, or before it is started (C-1's lifespan starts it), and a
    publish() that fails while it is not running (an engine's commit must never fail for the hub)."""
    idle = Driver(app, app.state.hub, start=False)
    try:
        page = idle.connect()
        assert page.refused and page.close_code == TRY_AGAIN
        idle.hub.publish({"type": "alert", "kind": "test", "job_id": 1})
    finally:
        idle.close()
    monkeypatch.setattr(hub_module, "SOCKETS_MAX", 3)
    driver = live(close_wait_s=0.2)
    for n in range(3):  # authenticated, so none gives its place (D-240)
        page = driver.connect(f"10.0.1.{n}")
        assert page.accepted
        page.auth(session_for(make_account()[0]))
    assert driver.connect("10.0.2.1").refused


def test_a_fourth_socket_closes_the_users_oldest_4409(live: Callable[..., Driver], json_log: Path):
    """Owner decision f, with the owner's close code of 2026-12-04 (D-238). Catches a fourth socket refused
    (half-open sockets would lock a reload out), one that closes another than the oldest, and a replaced page told
    to retry (4429) rather than to wait for its user (4409)."""
    driver = live()
    user_id = make_account()[0]
    pages = []
    for _ in range(4):
        page = driver.connect()
        page.auth(session_for(user_id))
        pages.append(page)
    assert pages[0].closed() == REPLACED
    driver.settle()
    assert not any(page.ended for page in pages[1:])
    assert driver.users() == {user_id: 3}
    assert [record["user_id"] for record in logged(json_log, "hub_socket_replaced")] == [user_id]


def test_logout_closes_the_tokens_sockets_4401(live: Callable[..., Driver], client: TestClient):
    """Section 19. Catches a socket that outlives its token's logout, and a logout that closes the user's other
    sessions' sockets."""
    driver = live()
    user_id = make_account()[0]
    token, kept_token = session_for(user_id), session_for(user_id)
    ended, kept = driver.connect(), driver.connect()
    ended.auth(token)
    kept.auth(kept_token)
    assert client.post("/api/auth/logout", headers=bearer(token)).status_code == 204
    assert ended.closed() == UNAUTHORIZED
    driver.settle()
    assert not kept.ended


def test_a_peer_that_leaves_is_forgotten(live: Callable[..., Driver]):
    """Catches a socket kept after its peer left without a close frame (it would hold the user's slot)."""
    driver = live()
    page, user_id, _ = signed_in(driver)
    page.leave()
    until(lambda: user_id not in driver.users())
    assert page.closed() is None

