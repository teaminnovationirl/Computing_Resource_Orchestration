"""Who may do what to whose account (E4-10, docs/plans/E4-10.md sections 1 to 3, step 6): accept, refuse, name, personal code,
block and unblock, the list of people, and the accounts of teachers and administrators (R2)."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.common.db import tx
from app.e4_monitoring.accounts import (CLASS_MAX, CODE_OPEN, IS_BLOCKED, LAST_ADMINISTRATOR, NO_CLASS_CODE, NOT_FOR_YOURSELF, NOT_WAITING,
                                        REFUSE_FIRST, SCRIPT, STAFF_ID, By, record)
from app.e4_monitoring.auth import BLOCKED, LOGIN_FAILED
from tests.e4.support import bearer, make_person, open_code, open_signup, session_for, store_job
from tests.helpers import TempDb, assert_invariants, make_evaluation

PASSWORD, OTHER = "a long password", "another password"
CODE, CODE_2 = "ABCD2345", "WXYZ6789"
USN, WAITS = "01FE24BCS034", "01FE24BCS050"
UNKNOWN = {"error": "not found"}


class World:
    """FAC001's class with USN on its list and WAITS waiting for it, FAC002 with a class of their own, two administrators."""

    def __init__(self, client: TestClient, db: TempDb) -> None:
        self.client, self.db = client, db
        for user_id, role in (("FAC001", "faculty"), ("FAC002", "faculty"), ("ADM001", "administrator"),
                              ("ADM002", "administrator"), (USN, "student"), ("01FE24BCS035", "student")):
            make_person(user_id, role, name=f"The {user_id}", password=PASSWORD)
        self.tokens = {user_id: session_for(user_id) for user_id in ("FAC001", "FAC002", "ADM001", "ADM002", USN)}
        self.class_id, self.other_class = open_signup("FAC001", CODE), open_signup("FAC002", CODE_2, "5B")
        self.join(self.class_id, USN)
        self.join(self.other_class, "01FE24BCS035")
        assert self.sign_up(WAITS).json()["status"] == "waiting"

    def join(self, class_id: int, user_id: str) -> None:
        with tx("E4") as t:
            t.execute("INSERT INTO class_members VALUES (%s, %s)", (class_id, user_id))

    def __call__(self, method: str, path: str, who: str = "ADM001", **kwargs: Any):
        return self.client.request(method, f"/api/people{path}", headers=bearer(self.tokens[who]), **kwargs)

    def sign_up(self, user_id: str, code: str = CODE, password: str = PASSWORD):
        return self.client.post("/api/auth/signup", json={"user_id": user_id, "class_code": code, "password": password})

    def login(self, user_id: str, password: str = PASSWORD):
        return self.client.post("/api/auth/login", json={"user_id": user_id, "password": password})

    def use(self, user_id: str, code: str, password: str = OTHER):
        return self.client.post("/api/auth/code", json={"user_id": user_id, "code": code, "password": password})

    def account(self, user_id: str) -> tuple[str, str, str | None, bool]:
        """(role, status, name, whether it has a password)."""
        with psycopg.connect(self.db.owner_url) as conn:
            row = conn.execute("SELECT role, status, name, password_hash IS NOT NULL FROM users WHERE user_id = %s", (user_id,)).fetchone()
        assert row is not None
        return row

    def events(self, user_id: str) -> list[tuple[str, str | None, str]]:
        with psycopg.connect(self.db.owner_url) as conn:
            return conn.execute("SELECT kind, actor_id, address FROM account_events WHERE user_id = %s ORDER BY event_id",
                                (user_id,)).fetchall()

    def everything(self) -> list[Any]:
        with psycopg.connect(self.db.owner_url) as conn:
            return [conn.execute(query).fetchall() for query in (
                "SELECT * FROM users ORDER BY user_id", "SELECT * FROM class_members ORDER BY user_id, class_id",
                "SELECT * FROM personal_codes ORDER BY user_id", "SELECT * FROM account_events ORDER BY event_id",
                "SELECT * FROM login_sessions ORDER BY token_hash")]


@pytest.fixture
def world(client: TestClient, db: TempDb) -> World:
    return World(client, db)


# --- who may do what ------------------------------------------------------------------------------------------------

# (method, path, body, whose account, the answers to: its class's teacher, another teacher, an administrator, a student)
ACTIONS = [
    ("GET", "", None, USN, (200, 404, 200, 403)),
    ("PUT", "", {"name": "Asha R"}, USN, (200, 404, 200, 403)),
    ("POST", "/code", None, USN, (201, 404, 201, 403)),
    ("POST", "/block", None, USN, (403, 403, 200, 403)),
    ("POST", "/unblock", None, USN, (403, 403, 200, 403)),
    ("POST", "/accept", {"name": "Meena"}, WAITS, (200, 404, 200, 403)),
    ("POST", "/refuse", None, WAITS, (200, 404, 200, 403)),
    # An account that waits is in no class yet: the teacher whose class it asked accepts it, refuses it or gives its owner a
    # personal code (D-383), and nothing else
    ("GET", "", None, WAITS, (404, 404, 200, 403)), ("PUT", "", {"name": "Meena"}, WAITS, (404, 404, 200, 403)),
    ("POST", "/code", None, WAITS, (201, 404, 201, 403)),
    # Nobody's student: only administrators
    ("GET", "", None, "FAC002", (404, 404, 200, 403)), ("GET", "", None, "ADM002", (404, 404, 200, 403)),
    ("PUT", "", {"name": "Boss"}, "ADM002", (404, 404, 200, 403)), ("POST", "/code", None, "FAC002", (404, 404, 201, 403)),
    ("POST", "/code", None, "ADM002", (404, 404, 201, 403)),
]


@pytest.mark.parametrize("caller", range(4), ids=["its teacher", "another teacher", "an administrator", "a student"])
@pytest.mark.parametrize("action", ACTIONS, ids=[f"{m} {w}{p}" for m, p, _, w, _ in ACTIONS])
def test_who_may_do_what_to_whom(world: World, action, caller):
    """Choice C. Catches any teacher who reaches any student, a teacher who blocks, and a refusal that writes."""
    method, path, body, whom, expected = action
    who = ("FAC001", "FAC002", "ADM001", USN)[caller]
    before = world.everything()
    reply = world(method, f"/{whom}{path}", who, **({} if body is None else {"json": body}))
    assert reply.status_code == expected[caller], reply.text
    if reply.status_code >= 400:
        assert world.everything() == before
    if reply.status_code == 404:
        unknown = world(method, f"/01FE24BCS999{path}", who, **({} if body is None else {"json": body}))
        assert (unknown.status_code, unknown.json(), reply.json()) == (404, UNKNOWN, UNKNOWN)


@pytest.mark.parametrize("path", ["", "/code", "/block", "/accept"])
def test_an_id_that_cannot_be_is_not_found(world: World, path):
    for typed in ("%00", "a%20b", "x" * 33, "%E0%B2%85%E0%B2%B5%E0%B2%A8"):
        reply = world("GET" if path == "" else "POST", f"/{typed}{path}", json={"name": "x"} if path == "/accept" else None)
        assert (reply.status_code, reply.json()) == (404, UNKNOWN), typed


# --- accept and refuse ----------------------------------------------------------------------------------------------

def test_an_accepted_student_is_in_the_class_with_the_password_they_chose(world: World):
    reply = world("POST", f"/{WAITS.lower()}/accept", "FAC001", json={"name": "  Meena   K "})
    assert (reply.status_code, reply.json()) == (200, {"user_id": WAITS, "name": "Meena K", "status": "active"})
    assert world.account(WAITS) == ("student", "active", "Meena K", True) and world.login(WAITS).status_code == 200
    page = world.client.get(f"/api/classes/{world.class_id}", headers=bearer(world.tokens["FAC001"])).json()
    assert [row["user_id"] for row in page["members"]] == [USN, WAITS] and page["waiting"] == []
    assert world.events(WAITS) == [("signed_up", WAITS, "10.0.0.1"), ("accepted", "FAC001", "10.0.0.1"),
                                   ("joined", "FAC001", "10.0.0.1")]


def test_who_is_accepted_into_a_class_they_are_in_already_joins_it_once(world: World):
    world.join(world.class_id, WAITS)
    assert world("POST", f"/{WAITS}/accept", "FAC001", json={"name": "Meena"}).status_code == 200
    assert world.events(WAITS) == [("signed_up", WAITS, "10.0.0.1"), ("accepted", "FAC001", "10.0.0.1")]


def test_accepting_needs_a_name_from_somebody(world: World):
    """Choice E: the teacher types it, unless a list has given one."""
    for body in ({}, {"name": " "}):
        missing = world("POST", f"/{WAITS}/accept", "FAC001", json=body)
        assert (missing.status_code, missing.json()) == (400, {"field": "name", "error": "is missing"})
    assert world("PUT", f"/{WAITS}", json={"name": "Meena"}).status_code == 200
    assert world("POST", f"/{WAITS}/accept", "FAC001", json={}).json()["name"] == "Meena"


@pytest.mark.parametrize("action", ["accept", "refuse"])
@pytest.mark.parametrize("who", ["FAC001", "ADM001"])
def test_only_an_account_that_waits_is_accepted_or_refused(world: World, action, who):
    """Catches a second press of Refuse that takes away the password of a student who works already."""
    assert world("POST", f"/{WAITS}/accept", "ADM002", json={"name": "Meena"}).status_code == 200
    before = world.everything()
    again = world("POST", f"/{WAITS}/{action}", who, json={"name": "Meena"} if action == "accept" else None)
    assert (again.status_code, again.json()) == (409, {"error": NOT_WAITING}) and world.everything() == before


def test_the_class_whose_code_was_used_last_decides(world: World):
    """Catches a teacher who lets in somebody who asked another teacher."""
    assert world("POST", f"/{WAITS}/refuse", "FAC001").status_code == 200
    assert world.sign_up(WAITS, CODE_2).json()["status"] == "waiting"
    assert world("POST", f"/{WAITS}/accept", "FAC001", json={"name": "M"}).status_code == 404
    assert world("POST", f"/{WAITS}/accept", "FAC002", json={"name": "M"}).status_code == 200
    with psycopg.connect(world.db.owner_url) as conn:
        assert conn.execute("SELECT class_id FROM class_members WHERE user_id = %s", (WAITS,)).fetchall() == [(world.other_class,)]


def test_nobody_is_accepted_into_a_full_class(world: World):
    ids = [f"01FE24FULL{n:03d}" for n in range(CLASS_MAX - 1)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, status) SELECT u, 'student', 'new' FROM unnest(%s::text[]) u", (ids,))
        t.execute("INSERT INTO class_members SELECT %s, u FROM unnest(%s::text[]) u", (world.class_id, ids))
    reply = world("POST", f"/{WAITS}/accept", "FAC001", json={"name": "Meena"})
    assert (reply.status_code, reply.json()) == (409, {"error": "a class has at most 500 students, and this would make 501"})
    assert world.account(WAITS)[1] == "waiting"


def test_a_refused_account_is_new_again(world: World):
    reply = world("POST", f"/{WAITS}/refuse", "FAC001")
    assert (reply.status_code, reply.json()) == (200, {"user_id": WAITS, "name": None, "status": "new"})
    assert world.account(WAITS) == ("student", "new", None, False)
    refused = world.login(WAITS)
    assert (refused.status_code, refused.json()) == (401, {"error": LOGIN_FAILED})
    assert world.events(WAITS)[-1] == ("refused", "FAC001", "10.0.0.1")


# --- a personal code ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("who", ["FAC001", "ADM001"])
def test_making_a_code_ends_the_password_and_every_login_at_once(world: World, live, who):
    """Choice B: whoever took the USN is out when the code is made, not when the student uses it."""
    driver = live()
    theirs, mine = driver.connect(), driver.connect()
    theirs.auth(world.tokens[USN])
    mine.auth(world.tokens["FAC002"])
    reply = world("POST", f"/{USN.lower()}/code", who)
    said = reply.json()
    assert reply.status_code == 201 and len(said["code"]) == 12 and set(said) == {"user_id", "code", "expires_at"}
    assert theirs.closed() == 4401
    driver.settle()
    assert not mine.ended
    assert world.client.get("/api/me", headers=bearer(world.tokens[USN])).status_code == 401
    assert world.login(USN).status_code == 401 and world.account(USN) == ("student", "new", f"The {USN}", False)
    assert world.sign_up(USN).status_code == 409  # the code on the projector does not help
    assert world.use(USN, said["code"]).status_code == 200 and world.login(USN, OTHER).status_code == 200
    assert world.events(USN) == [("code_made", who, "10.0.0.1"), ("code_used", USN, "10.0.0.1")]


def test_a_new_code_replaces_the_one_before(world: World):
    first, second = (world("POST", f"/{USN}/code", "FAC001").json()["code"] for _ in range(2))
    assert first != second
    assert world.use(USN, first).status_code == 401 and world.use(USN, second).status_code == 200


def test_a_code_holds_for_seven_days(world: World):
    world("POST", f"/{USN}/code")
    with psycopg.connect(world.db.owner_url) as conn:
        left = conn.execute("SELECT extract(epoch FROM expires_at - clock_timestamp()) FROM personal_codes").fetchone()
    assert left is not None and 604_790 < left[0] <= 604_800


@pytest.mark.parametrize("who", ["FAC001", "ADM001"])
def test_a_code_for_an_account_that_waits_ends_the_strangers_password(world: World, who):
    """D-383: catches a teacher who can only refuse, which opens the USN to the same code on the projector once more."""
    code = world("POST", f"/{WAITS}/code", who).json()["code"]
    assert world.account(WAITS) == ("student", "new", None, False) and world.login(WAITS).status_code == 401
    again = world.sign_up(WAITS)
    assert (again.status_code, again.json()) == (409, {"error": CODE_OPEN})
    assert world.use(WAITS, code).status_code == 200
    assert world.events(WAITS)[1:] == [("code_made", who, "10.0.0.1"), ("code_used", WAITS, "10.0.0.1")]


def test_only_the_teacher_who_was_asked_last_makes_the_code_of_one_who_waits(world: World):
    """Catches a teacher who keeps the reach over everybody who ever typed their class's code."""
    assert world("POST", f"/{WAITS}/refuse", "FAC001").status_code == 200
    assert world("POST", f"/{WAITS}/code", "FAC001").status_code == 404  # it waits for nobody
    assert world.sign_up(WAITS, CODE_2).json()["status"] == "waiting"
    assert world("POST", f"/{WAITS}/code", "FAC001").status_code == 404
    assert world("POST", f"/{WAITS}/code", "FAC002").status_code == 201
    assert world("POST", f"/{WAITS}/code", "FAC002").status_code == 404  # no longer waiting, and in no class of theirs


def test_nobody_makes_a_code_for_themselves_or_for_a_blocked_account(world: World):
    own = world("POST", "/adm001/code")
    assert (own.status_code, own.json()) == (409, {"error": NOT_FOR_YOURSELF})
    world("POST", f"/{USN}/block")
    before = world.everything()
    for who in ("ADM001", "FAC001"):
        blocked = world("POST", f"/{USN}/code", who)
        assert (blocked.status_code, blocked.json()) == (409, {"error": IS_BLOCKED})
    assert world.everything() == before


# --- block and unblock ----------------------------------------------------------------------------------------------

def test_a_blocked_student_is_out_and_keeps_jobs_and_password(world: World, live):
    job_id = store_job(USN)
    driver = live()
    page = driver.connect()
    page.auth(world.tokens[USN])
    reply = world("POST", f"/{USN}/block")
    assert (reply.status_code, reply.json()) == (200, {"user_id": USN, "name": f"The {USN}", "status": "blocked"})
    assert page.closed() == 4401
    refused = world.login(USN)
    assert (refused.status_code, refused.json()) == (403, {"error": BLOCKED})
    with psycopg.connect(world.db.owner_url) as conn:
        assert conn.execute("SELECT state FROM jobs WHERE job_id = %s", (job_id,)).fetchone() == ("queued",)
    assert world("POST", f"/{USN}/unblock").json()["status"] == "active" and world.login(USN).status_code == 200
    assert world.events(USN) == [("blocked", "ADM001", "10.0.0.1"), ("unblocked", "ADM001", "10.0.0.1")]
    assert_invariants()


def test_a_block_ends_an_open_code_and_unblock_gives_no_password_back(world: World):
    code = world("POST", f"/{USN}/code").json()["code"]
    world("POST", f"/{USN}/block")
    assert world.use(USN, code).status_code == 401
    assert world("POST", f"/{USN}/unblock").json()["status"] == "new" and world.use(USN, code).status_code == 401
    taken = world.sign_up(USN)  # nor does it open an account that was reset to the code on the projector
    assert (taken.status_code, taken.json()) == (409, {"error": CODE_OPEN})
    assert world.use(USN, world("POST", f"/{USN}/code").json()["code"]).status_code == 200


def signups(world: World) -> dict[int, bool]:
    """Each class, and whether its sign up is open."""
    with psycopg.connect(world.db.owner_url) as conn:
        return dict(conn.execute("SELECT class_id, signup_code IS NOT NULL FROM classes ORDER BY class_id").fetchall())


def test_blocking_a_teacher_ends_the_sign_ups_of_their_classes(world: World):
    """D-384: catches a class code that a blocked teacher put on a projector, or gave to strangers, and that goes on
    opening accounts. Nobody else's sign up ends, and an unblock opens none again."""
    third = open_signup("FAC001", "MNPQ2345", "6C")
    assert world("POST", f"/{USN}/block").status_code == 200
    assert signups(world) == {world.class_id: True, world.other_class: True, third: True}  # a student's block ends none
    assert world("POST", "/FAC001/block").status_code == 200
    ended = {world.class_id: False, world.other_class: True, third: False}
    assert signups(world) == ended
    refused = world.sign_up("01FE24BCS051")
    assert (refused.status_code, refused.json()) == (400, {"field": "class_code", "error": NO_CLASS_CODE})
    assert world("POST", "/FAC001/unblock").status_code == 200 and signups(world) == ended


def test_a_second_block_leaves_the_sign_up_an_administrator_opened(world: World):
    """An administrator may go on with a blocked teacher's class: catches a second press that ends it."""
    assert world("POST", "/FAC001/block").status_code == 200
    opened = world.client.post(f"/api/classes/{world.class_id}/signup", headers=bearer(world.tokens["ADM001"]))
    assert opened.status_code == 200
    assert world("POST", "/FAC001/block").status_code == 200 and signups(world)[world.class_id]


def test_a_second_press_changes_nothing(world: World):
    world("POST", f"/{USN}/block")
    before = world.everything()
    assert world("POST", f"/{USN}/block").json()["status"] == "blocked" and world.everything() == before
    world("POST", f"/{USN}/unblock")
    before = world.everything()
    assert world("POST", f"/{USN}/unblock").json()["status"] == "active" and world.everything() == before


def test_an_account_that_waits_is_refused_not_blocked(world: World):
    for action in ("block", "unblock"):
        reply = world("POST", f"/{WAITS}/{action}")
        assert (reply.status_code, reply.json()) == (409, {"error": REFUSE_FIRST})


def test_the_last_administrator_stays(world: World):
    """Catches a server that nobody can administer: a new administrator who has set no password yet does not count."""
    make_person("ADM003", "administrator", status="new")
    assert world("POST", "/ADM002/block").status_code == 200
    alone = world("POST", "/ADM001/block")
    assert (alone.status_code, alone.json()) == (409, {"error": LAST_ADMINISTRATOR})
    assert world.account("ADM001")[1] == "active"
    assert world("POST", "/ADM003/block").status_code == 200  # was none that anybody could use


# --- names, the account's page --------------------------------------------------------------------------------------

def test_a_corrected_name_is_an_event_and_the_same_name_is_none(world: World):
    reply = world("PUT", f"/{USN}", "FAC001", json={"name": " Asha  Rao "})
    assert (reply.status_code, reply.json()) == (200, {"user_id": USN, "name": "Asha Rao", "status": "active"})
    assert world("PUT", f"/{USN}", "FAC001", json={"name": "Asha Rao"}).status_code == 200
    assert world.events(USN) == [("named", "FAC001", "10.0.0.1")]
    for name, error in (("", "is missing"), ("x" * 101, "has more than 100 characters"), ("a\x07b", "has a character that cannot be shown")):
        refused = world("PUT", f"/{USN}", json={"name": name})
        assert (refused.status_code, refused.json()) == (400, {"field": "name", "error": error})


def test_the_accounts_page_says_who_did_what_from_where(world: World):
    world("POST", f"/{WAITS}/accept", "FAC001", json={"name": "Meena"})
    expires_at = world("POST", f"/{WAITS}/code").json()["expires_at"]
    said = world("GET", f"/{WAITS}").json()
    at = [event.pop("at") for event in said["events"]]
    assert at == sorted(at, reverse=True)
    assert said == {
        "user_id": WAITS, "role": "student", "name": "Meena", "status": "new", "code_expires_at": expires_at,
        "classes": [{"class_id": world.class_id, "name": "5A", "faculty_id": "FAC001", "faculty_name": "The FAC001"}],
        "events": [
            {"kind": "code_made", "actor_id": "ADM001", "actor_name": "The ADM001", "class_id": None, "class_name": None, "address": "10.0.0.1"},
            {"kind": "joined", "actor_id": "FAC001", "actor_name": "The FAC001", "class_id": world.class_id, "class_name": "5A",
             "address": "10.0.0.1"},
            {"kind": "accepted", "actor_id": "FAC001", "actor_name": "The FAC001", "class_id": None, "class_name": None, "address": "10.0.0.1"},
            {"kind": "signed_up", "actor_id": WAITS, "actor_name": "Meena", "class_id": world.class_id, "class_name": "5A",
             "address": "10.0.0.1"}]}


def test_a_teacher_sees_of_a_student_their_own_classes_and_no_address_of_staff(world: World):
    """D-380: catches a student's page that tells a teacher which other teachers have the student, through the classes or
    through the history, and from which PC a colleague or an administrator works."""
    mine, theirs = world.class_id, world.other_class
    assert world("POST", f"/{WAITS}/refuse", "FAC001").status_code == 200
    assert world.sign_up(WAITS, CODE_2).json()["status"] == "waiting"
    assert world("POST", f"/{WAITS}/accept", "FAC002", json={"name": "Meena"}).status_code == 200
    add = {"json": {"user_id": WAITS, "name": "Meena"}}
    assert world.client.post(f"/api/classes/{mine}/members", headers=bearer(world.tokens["FAC001"]), **add).status_code == 200
    with tx("E4") as t:
        record(t, "password_reset", [WAITS], SCRIPT)
    said = world("GET", f"/{WAITS}", "FAC001").json()
    assert [row["class_id"] for row in said["classes"]] == [mine]
    seen = [(event["kind"], event["actor_id"], event["class_id"], event["class_name"], event["address"]) for event in said["events"]]
    assert seen == [
        ("password_reset", None, None, None, "server"), ("joined", "FAC001", mine, "5A", None), ("accepted", "FAC002", None, None, None),
        # the code of another teacher's class: that they signed up says who has the USN, the class is that teacher's
        ("signed_up", WAITS, None, None, "10.0.0.1"), ("refused", "FAC001", None, None, None), ("signed_up", WAITS, mine, "5A", "10.0.0.1")]
    everything = world("GET", f"/{WAITS}").json()
    assert [row["class_id"] for row in everything["classes"]] == [mine, theirs]
    assert [(event["kind"], event["class_id"]) for event in everything["events"]] == [
        ("password_reset", None), ("joined", mine), ("joined", theirs), ("accepted", None), ("signed_up", theirs), ("refused", None),
        ("signed_up", mine)]
    assert all(event["address"] for event in everything["events"])


def test_a_teacher_sees_the_last_50_events_that_are_for_them(world: World):
    """Catches a history cut to 50 before the other teachers' events are left out, which shows nothing at all."""
    with tx("E4") as t:
        for n in range(60):
            record(t, "code_used", [USN], By(USN, f"n{n}"))
        for _ in range(60):
            record(t, "joined", [USN], By("FAC002", "10.0.0.1"), world.other_class)
    assert [event["address"] for event in world("GET", f"/{USN}", "FAC001").json()["events"]] == [f"n{n}" for n in range(59, 9, -1)]


def test_the_accounts_page_shows_the_last_50_events_and_no_expired_code(world: World):
    with tx("E4") as t:
        t.execute("INSERT INTO account_events (user_id, kind, address) SELECT %s, 'named', 'n' || n FROM generate_series(1, 60) n", (USN,))
    open_code(USN, seconds=-1)
    said = world("GET", f"/{USN}").json()
    assert [event["address"] for event in said["events"]] == [f"n{n}" for n in range(60, 10, -1)] and said["code_expires_at"] is None


# --- the list of people ---------------------------------------------------------------------------------------------

def ids(reply) -> list[str]:
    assert reply.status_code == 200, reply.text
    return [row["user_id"] for row in reply.json()["people"]]


def test_the_list_of_people_is_for_administrators(world: World):
    assert [world("GET", "", who).status_code for who in ("ADM001", "FAC001", USN)] == [200, 403, 403]
    first = world("GET", "").json()["people"][0]
    assert first == {"user_id": "01FE24BCS034", "name": "The 01FE24BCS034", "role": "student", "status": "active"}


@pytest.mark.parametrize(("query", "found"), [
    ("q=fac00", ["FAC001", "FAC002"]), ("q=THE+adm", ["ADM001", "ADM002"]), ("role=faculty", ["FAC001", "FAC002"]),
    ("status=waiting", [WAITS]), ("status=waiting&role=faculty", []), ("q=%25", []), ("q=_", []), ("q=+fac001+", ["FAC001"]),
    ("q=&role=administrator", ["ADM001", "ADM002"])])
def test_people_are_found_by_id_name_role_and_state(world: World, query, found):
    """A % or a _ is a character like any other: catches a search made of LIKE."""
    assert ids(world("GET", f"?{query}")) == found


@pytest.mark.parametrize("query", ["q=" + "x" * 65, "q=%00", "role=boss", "status=gone", "after=%00", "after=" + "x" * 33, "page=2"])
def test_a_search_that_cannot_be_is_a_400(world: World, query):
    assert world("GET", f"?{query}").status_code == 400


def test_people_come_50_at_a_time(world: World):
    more = [f"01FE25BCS{n:03d}" for n in range(120)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, status) SELECT u, 'student', 'new' FROM unnest(%s::text[]) u", (more,))
    seen, after = [], ""
    for size in (50, 50, 20):
        reply = world("GET", f"?q=01FE25&after={after}")
        assert len(ids(reply)) == size
        seen += ids(reply)
        after = reply.json()["next"]
    assert seen == more and after is None


# --- teachers and administrators (R2) -------------------------------------------------------------------------------

def make_staff(world: World, user_id: str = "FAC010", name: str = "Dr. Ten", role: str = "faculty", who: str = "ADM001"):
    return world("POST", "", who, json={"user_id": user_id, "name": name, "role": role})


@pytest.mark.parametrize("role", ["faculty", "administrator"])
def test_a_new_teacher_starts_with_a_personal_code(world: World, role):
    reply = make_staff(world, "hod.cse", role=role)
    said = reply.json()
    assert (reply.status_code, said["user_id"], len(said["code"])) == (201, "HOD.CSE", 12)
    assert world.account("HOD.CSE") == (role, "new", "Dr. Ten", False) and world.login("HOD.CSE").status_code == 401
    assert world.use("HOD.CSE", said["code"]).json()["role"] == role
    assert world.events("HOD.CSE") == [("created", "ADM001", "10.0.0.1"), ("code_made", "ADM001", "10.0.0.1"),
                                       ("code_used", "HOD.CSE", "10.0.0.1")]


@pytest.mark.parametrize("when", ["while it waits", "after Refuse"])
def test_an_id_that_a_sign_up_took_becomes_the_teachers(world: World, when):
    """R2: catches FAC010 lost to its teacher for good because a student signed up as FAC010."""
    assert world.sign_up("fac010").json()["status"] == "waiting"
    if when == "after Refuse":
        assert world("POST", "/FAC010/refuse", "FAC001").status_code == 200
    reply = make_staff(world)
    assert reply.status_code == 201 and world.account("FAC010") == ("faculty", "new", "Dr. Ten", False)
    refused = world.login("FAC010")
    assert (refused.status_code, refused.json()) == (401, {"error": LOGIN_FAILED})
    again = world.sign_up("FAC010")
    assert (again.status_code, again.json()) == (409, {"error": STAFF_ID})
    opened = world.use("FAC010", reply.json()["code"])
    assert (opened.status_code, opened.json()["role"]) == (200, "faculty")


def _in_a_class(world: World) -> None:
    world.join(world.class_id, make_person("FAC010", status="new"))


def _waits_in_a_class(world: World) -> None:
    assert world.sign_up("FAC010", CODE_2).json()["status"] == "waiting"
    world.join(world.class_id, "FAC010")


def _with_a_job(world: World) -> None:
    store_job(make_person("FAC010", password=PASSWORD))
    with tx("E4") as t:
        t.execute("UPDATE users SET status = 'new', password_hash = NULL WHERE user_id = 'FAC010'")


def _with_a_sitting(world: World) -> None:
    """Without a job; a personal code then makes the account new again."""
    make_person("FAC010", password=PASSWORD)
    lab_session_id = make_evaluation("practice")
    with tx("E2") as t:
        t.execute("INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (%s, 'practice', 'FAC010')", (lab_session_id,))
    with tx("E4") as t:
        t.execute("UPDATE users SET status = 'new', password_hash = NULL WHERE user_id = 'FAC010'")


@pytest.mark.parametrize(("make", "error"), [
    (lambda _: make_person("FAC010", password=PASSWORD), "a student uses this ID"),
    (lambda _: make_person("FAC010", password=PASSWORD, status="blocked"), "a blocked account has this ID"),
    (_in_a_class, "a student of a class has this ID"), (_waits_in_a_class, "a student of a class has this ID"),
    (_with_a_job, "a student with jobs has this ID"), (_with_a_sitting, "a student who sat an evaluation has this ID"),
    (lambda _: make_person("FAC010", "faculty", status="new"), "a teacher or an administrator has this ID already"),
    (lambda _: make_person("FAC010", "administrator", password=PASSWORD), "a teacher or an administrator has this ID already"),
], ids=["active", "blocked", "in a class", "waits, in a class", "with a job", "with a sitting", "a new teacher",
        "an administrator"])
def test_an_id_that_somebody_uses_is_not_taken_over(world: World, make: Callable[[World], object], error):
    make(world)
    before = world.everything()
    reply = make_staff(world, "fac010")
    assert (reply.status_code, reply.json()) == (409, {"field": "user_id", "error": error}) and world.everything() == before


@pytest.mark.parametrize(("body", "field"), [
    ({"user_id": "x"}, "user_id"), ({"name": ""}, "name"), ({"role": "student"}, "role"), ({"password": PASSWORD}, "password")])
def test_a_teacher_who_cannot_be_made_is_a_400(world: World, body, field):
    """No password: the administrator would know it."""
    reply = world("POST", "", json={"user_id": "FAC010", "name": "Dr. Ten", "role": "faculty", **body})
    assert (reply.status_code, reply.json()["field"]) == (400, field)


def test_only_administrators_make_teachers(world: World):
    assert [make_staff(world, who=who).status_code for who in ("FAC001", USN)] == [403, 403]


def test_no_personal_code_reaches_the_log(world: World, json_log: Path):
    codes = [make_staff(world).json()["code"], world("POST", f"/{USN}/code", "FAC001").json()["code"]]
    text = json_log.read_text(encoding="utf-8")
    assert "code_made" in text and "FAC010" in text and not [code for code in codes if code in text]
