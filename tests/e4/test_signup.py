"""Sign up with a class code (E4-10, docs/plans/E4-10.md sections 2 and 3, step 5): who is on the class's list works at once,
anybody else waits for the teacher, and whoever cannot sign up is refused before a password is hashed."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import bcrypt
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.common.clock import RealClock
from app.common.db import tx
from app.e4_monitoring.accounts import CODE_OPEN, NO_CLASS_CODE, OTHER_LIST, STAFF_ID, TAKEN, WAITING_FULL, WAITING_MAX
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import BUSY, WAITING, Auth, token_hash
from tests.e4.support import CHEAP_DUMMY, Hashes, bearer, call, make_person, open_code, open_signup, session_for, until
from tests.helpers import TempDb, assert_invariants

PASSWORD, OTHER = "a long password", "another password"
CODE = "ABCD2345"
USN = "01FE24BCS034"


@pytest.fixture
def class_id(db: TempDb) -> int:
    """FAC001's class with CODE open for two hours and USN on its list, who has not signed up."""
    make_person("FAC001", "faculty", password=OTHER)
    made = open_signup("FAC001", CODE)
    join(made, make_person(USN, status="new", name="Asha Rao"))
    return made


def join(class_id: int, user_id: str) -> None:
    with tx("E4") as t:
        t.execute("INSERT INTO class_members VALUES (%s, %s)", (class_id, user_id))


def sign_up(client: TestClient, user_id: str = USN, code: str = CODE, password: str = PASSWORD, **more):
    return client.post("/api/auth/signup", json={"user_id": user_id, "class_code": code, "password": password, **more})


def test_a_refused_sign_up_waits_for_nobody(client, db, class_id):
    """The hostile input budget: a USN that is taken costs a read. Catches a first look that locks the class: a flood of
    refused sign ups would stand in one queue, each with a connection that every Submit needs."""
    make_person("01FE24BCS050", password=OTHER)
    with psycopg.connect(db.owner_url) as conn, ThreadPoolExecutor(1) as pool:
        conn.execute("SELECT 1 FROM classes WHERE class_id = %s FOR UPDATE", (class_id,))
        refused = pool.submit(sign_up, client, "01FE24BCS050")
        try:
            reply = refused.result(10)
        finally:
            conn.rollback()
    assert (reply.status_code, reply.json()["error"]) == (409, TAKEN)


def login(client: TestClient, user_id: str, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"user_id": user_id, "password": password})


def stored(db: TempDb) -> list[Any]:
    """Every row that a sign up may change."""
    with psycopg.connect(db.owner_url) as conn:
        return [conn.execute(query).fetchall() for query in (
            "SELECT user_id, role, name, status, password_hash FROM users ORDER BY user_id",
            "SELECT user_id, kind, actor_id, class_id, address FROM account_events ORDER BY event_id",
            "SELECT user_id FROM login_sessions ORDER BY user_id", "SELECT user_id FROM personal_codes ORDER BY user_id")]


# --- on the list, and not -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("typed", [USN, "01fe24bcs034", " 01Fe24Bcs034 "])
def test_who_is_on_the_list_is_logged_in_at_once(client, db, class_id, typed):
    reply = sign_up(client, typed)
    said = reply.json()
    assert (reply.status_code, said["status"], said["user_id"], said["role"]) == (201, "active", USN, "student")
    me = client.get("/api/me", headers=bearer(said["token"])).json()
    assert (me["user_id"], me["name"]) == (USN, "Asha Rao")
    assert login(client, typed).status_code == 200
    _, signed_up, sessions, _ = stored(db)
    assert signed_up == [(USN, "signed_up", USN, class_id, "10.0.0.1")] and sessions == [(USN,), (USN,)]


def test_who_is_not_on_the_list_waits_for_the_teacher(client, db, class_id):
    """Catches a stranger who reads the code from the projector and is in."""
    reply = sign_up(client, "01fe24bcs099")
    assert (reply.status_code, reply.json()) == (201, {"status": "waiting", "user_id": "01FE24BCS099"})
    refused = login(client, "01FE24BCS099")
    assert (refused.status_code, refused.json()) == (403, {"error": WAITING})
    page = client.get(f"/api/classes/{class_id}", headers=bearer(session_for("FAC001"))).json()
    assert [(row["user_id"], row["name"], row["address"]) for row in page["waiting"]] == [("01FE24BCS099", None, "10.0.0.1")]
    assert stored(db)[2] == [("FAC001",)]


def test_a_student_of_another_class_uses_that_classs_code(client, db, hashes: Hashes, class_id):
    """D-382: the code says which class. Catches a sign up that takes any list for this class's, and one PC with this
    class's code that parks the USNs of another teacher's list, whom that teacher can neither accept nor refuse."""
    make_person("FAC002", "faculty", password=OTHER)
    join(open_signup("FAC002", "WXYZ6789"), make_person("01FE24BCS035", status="new", name="Ravi K"))
    before = stored(db)
    reply = sign_up(client, "01fe24bcs035")
    assert (reply.status_code, reply.json()) == (409, {"error": OTHER_LIST})
    assert "use your own class's code" in OTHER_LIST and "ask this teacher to add you to the list" in OTHER_LIST
    assert stored(db) == before and hashes.calls == 0
    assert sign_up(client, "01FE24BCS035", "WXYZ6789").json()["status"] == "active"


def test_a_student_on_two_lists_uses_either_code(client, class_id):
    make_person("FAC002", "faculty", password=OTHER)
    join(open_signup("FAC002", "WXYZ6789"), USN)
    assert sign_up(client).json()["status"] == "active"


@pytest.mark.parametrize("code", ["abcd2345", "ABCD-2345", " abcd 2345 ", "a-b-c-d-2-3-4-5"])
def test_the_code_counts_without_dashes_spaces_and_capitals(client, class_id, code):
    assert sign_up(client, code=code).status_code == 201


# --- refused, before any hash ---------------------------------------------------------------------------------------

def _account(user_id: str = "01FE24BCS050", **kwargs) -> Callable[[int], str]:
    return lambda _class_id: make_person(user_id, **kwargs)


def _on_the_list(user_id: str = "01FE24BCS050", **kwargs) -> Callable[[int], str]:
    def make(class_id: int) -> str:
        join(class_id, make_person(user_id, **kwargs))
        return user_id
    return make


def _reset(class_id: int) -> str:
    open_code(USN)
    return USN


def _full(class_id: int) -> str:
    fill_waiting(class_id, WAITING_MAX)
    return "01FE24BCS050"


def fill_waiting(class_id: int, count: int) -> None:
    """count accounts that wait with class_id's code."""
    ids = [f"01FE24WAIT{n:03d}" for n in range(count)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, password_hash, status) SELECT u, 'student', %s, 'waiting' "
                  "FROM unnest(%s::text[]) u", (CHEAP_DUMMY.decode(), ids))
        t.execute("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT u, u, 'signed_up', %s, "
                  "'10.0.0.9' FROM unnest(%s::text[]) u", (class_id, ids))


@pytest.mark.parametrize(("make", "error"), [
    pytest.param(_account(password=OTHER), TAKEN, id="active"),
    pytest.param(_on_the_list(password=OTHER), TAKEN, id="active, on the list"),
    pytest.param(_account(password=OTHER, status="waiting"), TAKEN, id="waiting"),
    pytest.param(_on_the_list(password=OTHER, status="blocked"), TAKEN, id="blocked"),
    pytest.param(_on_the_list(status="blocked"), TAKEN, id="blocked, no password"),
    pytest.param(_account("FAC010", role="faculty", status="new"), STAFF_ID, id="a new teacher"),
    pytest.param(_account("ADM010", role="administrator", password=OTHER), STAFF_ID, id="an administrator"),
    pytest.param(_reset, CODE_OPEN, id="a personal code"), pytest.param(_full, WAITING_FULL, id="100 wait"),
])
def test_a_usn_that_may_not_sign_up_is_refused_before_a_hash(client, db, hashes: Hashes, class_id, make, error):
    """Catches a password put on somebody's account with the code that a whole room can read, and 0.25 s of bcrypt spent
    on each refusal."""
    user_id = make(class_id)
    before = stored(db)
    reply = sign_up(client, user_id.lower())
    assert (reply.status_code, reply.json()) == (409, {"error": error})
    assert stored(db) == before and hashes.calls == 0


def test_a_full_list_of_waiting_keeps_out_nobody_who_is_on_the_list(client, class_id):
    fill_waiting(class_id, WAITING_MAX)
    assert sign_up(client).json()["status"] == "active"


@pytest.mark.parametrize("how", ["wrong", "ended", "closed", "replaced"])
def test_a_code_that_opens_no_class_is_refused_before_a_hash(client, db, hashes: Hashes, class_id, how):
    change = {"ended": "signup_ends_at = clock_timestamp() - interval '1 second'",
              "closed": "signup_code = NULL, signup_ends_at = NULL", "replaced": "signup_code = 'WXYZ6789'"}.get(how)
    if change is not None:
        with psycopg.connect(db.owner_url) as conn:
            conn.execute(b"UPDATE classes SET " + change.encode())
    before = stored(db)
    reply = sign_up(client, code="ZZZZ9999" if how == "wrong" else CODE)
    assert (reply.status_code, reply.json()) == (400, {"field": "class_code", "error": NO_CLASS_CODE})
    assert stored(db) == before and hashes.calls == 0


def test_without_a_valid_code_nobody_learns_which_usns_have_an_account(client, class_id):
    make_person("01FE24BCS050", password=OTHER)
    replies = [sign_up(client, user_id, "ZZZZ9999") for user_id in ("01FE24BCS050", "01FE24BCS051", USN, "FAC001")]
    assert {(reply.status_code, reply.text) for reply in replies} == {(400, replies[0].text)}
    assert replies[0].json()["error"] == NO_CLASS_CODE


@pytest.mark.parametrize(("body", "field"), [
    ({"user_id": "TOTAL"}, "user_id"), ({"user_id": "01 FE"}, "user_id"), ({"user_id": ""}, "user_id"),
    ({"user_id": "01FE24BCS034\n"}, "user_id"),
    ({"class_code": "ABCD234"}, "class_code"), ({"class_code": "ABCD2340"}, "class_code"), ({"class_code": ""}, "class_code"),
    ({"class_code": "ABCD23451234"}, "class_code"), ({"password": "short"}, "password"), ({"password": USN}, "password"),
    ({"password": "x" * 73}, "password"), ({"name": "Asha"}, "name")])
def test_a_sign_up_that_cannot_be_is_a_400_naming_its_field(client, hashes: Hashes, class_id, body, field):
    """No name either: no text from a stranger reaches a teacher's page (choice E)."""
    reply = client.post("/api/auth/signup", json={"user_id": USN, "class_code": CODE, "password": PASSWORD, **body})
    assert (reply.status_code, reply.json()["field"]) == (400, field), reply.text
    assert hashes.calls == 0


# --- between the first look and the write ---------------------------------------------------------------------------

@pytest.mark.parametrize(("change", "status", "error"), [
    ("UPDATE classes SET signup_code = 'WXYZ6789'", 400, NO_CLASS_CODE),
    ("INSERT INTO personal_codes VALUES ('01FE24BCS034', repeat('a', 64), clock_timestamp() + interval '1 day')", 409, CODE_OPEN),
    ("UPDATE users SET status = 'blocked' WHERE user_id = '01FE24BCS034'", 409, TAKEN),
    ("WITH other AS (INSERT INTO classes (faculty_id, name) VALUES ('FAC001', '5B') RETURNING class_id) "
     "UPDATE class_members SET class_id = (SELECT class_id FROM other)", 409, OTHER_LIST),
    ("DELETE FROM class_members", 201, None)])
def test_what_changes_during_the_hash_counts(client, db, hashes: Hashes, class_id, change, status, error):
    """Catches a sign up that writes what it decided before its 0.25 s of bcrypt."""
    hashes.gate = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(sign_up, client)
        until(lambda: hashes.started.is_set() or waiting.done())
        with psycopg.connect(db.owner_url) as conn:
            conn.execute(change.encode())
        hashes.gate.set()
        reply = waiting.result(30)
    assert reply.status_code == status, reply.text
    if error is None:
        assert reply.json() == {"status": "waiting", "user_id": USN}
    else:
        assert reply.json()["error"] == error and stored(db)[2] == []


def test_pressing_again_after_a_lost_answer_says_to_log_in(client, class_id):
    first, again = sign_up(client), sign_up(client)
    assert first.status_code == 201
    assert (again.status_code, again.json()) == (409, {"error": TAKEN}) and "log in with the password" in TAKEN
    assert login(client, USN).status_code == 200


def test_a_refused_sign_up_may_be_tried_again(client, class_id):
    """Refuse makes the account new again, in no class: the next sign up waits, with its own password."""
    make_person("01FE24BCS050", status="new")
    assert sign_up(client, "01FE24BCS050").json()["status"] == "waiting"


def test_an_expired_personal_code_does_not_open_the_account_to_the_class_code(client, db, hashes: Hashes, class_id):
    """Catches a USN that was taken, given back by a code its owner did not use in 7 days, and taken once more with the
    code on the projector: it needs a new personal code."""
    open_code(USN, seconds=-1)
    before, reply = stored(db), sign_up(client)
    assert (reply.status_code, reply.json()) == (409, {"error": CODE_OPEN})
    assert stored(db) == before and hashes.calls == 0


def test_no_place_for_the_hash_is_a_429_and_nothing_is_written(app, client, db, auth: Auth, class_id, monkeypatch):
    monkeypatch.setattr(auth, "_slot", lambda: False)
    before = stored(db)
    reply = sign_up(client)
    assert (reply.status_code, reply.json(), reply.headers["retry-after"]) == (429, {"error": BUSY}, "1")
    assert stored(db) == before


def test_neither_the_code_nor_the_password_reaches_the_log(client, class_id, json_log: Path):
    sign_up(client, "01FE24BCS099")
    sign_up(client, code="ZZZZ9999")
    token = sign_up(client).json()["token"]
    text = json_log.read_text(encoding="utf-8")
    assert "signed_up" in text and USN in text
    assert not [secret for secret in (CODE, "ZZZZ9999", PASSWORD, token, token_hash(token)) if secret in text]


# --- a lab of 300 ---------------------------------------------------------------------------------------------------

STUDENTS, ARRIVALS_S, DONE_S, HOLD_S = 300, 10.0, 60.0, 0.4  # as tests/e4/test_login_burst.py


async def _burst(app: FastAPI, users: list[str]) -> list[tuple[int, float, set[str]]]:
    start = time.monotonic()

    async def page(n: int, user_id: str) -> tuple[int, float, set[str]]:
        busy: set[str] = set()
        await asyncio.sleep(ARRIVALS_S * n / len(users))
        body = json.dumps({"user_id": user_id, "class_code": CODE, "password": f"password {n}"}).encode()
        while True:
            reply = await call(app, "POST", "/api/auth/signup", headers=[("content-type", "application/json")], chunks=[body],
                               client=("10.0.0.1", 40000 + n))
            if reply.status != 429:
                return reply.status, time.monotonic() - start, busy
            busy.add(reply.json()["error"])
            await asyncio.sleep(int(reply.headers["retry-after"]))

    return list(await asyncio.gather(*(page(n, user_id) for n, user_id in enumerate(users))))


@pytest.mark.slow
def test_300_sign_ups_from_one_address_within_10_s_all_succeed_within_60_s(db, config, json_log: Path):
    """Catches a class lock held during the hash (300 students one by one), a sign up counted as a failed login, and a
    lab that cannot start. A hash holds its place for bcrypt's time on the lab PC, without its CPU."""
    hashes, clock = Hashes(HOLD_S), RealClock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install(app, config, clock, auth=Auth(config, clock, dummy_hash=CHEAP_DUMMY, check=hashes, make=hashes.make))
    make_person("FAC001", "faculty", password=OTHER)
    class_id, users = open_signup("FAC001", CODE), [f"01FE24BCS{n:03d}" for n in range(STUDENTS)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, status) SELECT u, 'student', 'new' FROM unnest(%s::text[]) u", (users,))
        t.execute("INSERT INTO class_members SELECT %s, u FROM unnest(%s::text[]) u", (class_id, users))
    done = asyncio.run(_burst(app, users))
    slowest = max(at for _, at, _ in done)
    print(f"\nsign up burst: the last in at {slowest:.1f} s, {hashes.most} hashes at once")
    assert [status for status, _, _ in done] == [201] * STUDENTS
    assert set().union(*(busy for _, _, busy in done)) <= {BUSY} and slowest <= DONE_S
    assert hashes.made == STUDENTS and "login_failures" not in json_log.read_text(encoding="utf-8")
    with psycopg.connect(db.owner_url) as conn:
        rows = conn.execute("SELECT user_id, password_hash FROM users WHERE status = 'active' AND role = 'student'").fetchall()
    assert len(rows) == STUDENTS
    assert all(bcrypt.checkpw(f"password {int(user_id[-3:])}".encode(), hashed.encode()) for user_id, hashed in rows)
    assert_invariants()
