"""Personal codes and one's own password (E4-10, docs/plans/E4-10.md sections 2 and 3, step 5)."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.common.db import tx
from app.e4_monitoring.accounts import NO_CODE, OLD_WRONG
from app.e4_monitoring.auth import FAILURES_PER_KEY, LOGIN_REQUIRED, THROTTLED, Throttle, token_hash
from tests.e4.support import Hashes, bearer, make_person, open_code, session_for, until
from tests.helpers import TempDb, logged

PASSWORD, OTHER, WRONG = "a long password", "another password", "WRNGWRNG2222"
USN = "01FE24BCS034"


def use(client: TestClient, code: str, user_id: str = USN, password: str = PASSWORD, **more):
    return client.post("/api/auth/code", json={"user_id": user_id, "code": code, "password": password, **more})


def login(client: TestClient, user_id: str = USN, password: str = PASSWORD) -> int:
    return client.post("/api/auth/login", json={"user_id": user_id, "password": password}).status_code


def events(db: TempDb) -> list[tuple]:
    with psycopg.connect(db.owner_url) as conn:
        return conn.execute("SELECT user_id, kind, actor_id, address FROM account_events ORDER BY event_id").fetchall()


@pytest.fixture
def code(db: TempDb) -> str:
    """The open personal code of USN, whose account has no password."""
    return open_code(make_person(USN, status="new", name="Asha Rao"))


# --- a personal code ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["student", "faculty", "administrator"])
def test_a_code_sets_the_password_and_logs_in_once(client, db, role):
    code = open_code(make_person(USN, role, status="new"))
    reply = use(client, code)
    said = reply.json()
    assert (reply.status_code, said["user_id"], said["role"]) == (200, USN, role)
    assert client.get("/api/me", headers=bearer(said["token"])).status_code == 200
    assert login(client) == 200 and events(db) == [(USN, "code_used", USN, "10.0.0.1")]
    again = use(client, code, password=OTHER)
    assert (again.status_code, again.json()) == (401, {"error": NO_CODE})
    assert login(client) == 200 and login(client, password=OTHER) == 401


@pytest.mark.parametrize(("typed", "user_id"), [
    ("abcdefgh2345", USN), ("ABCD-EFGH-2345", USN.lower()), (" abcd efgh 2345 ", f" {USN} ")])
def test_a_code_counts_without_dashes_spaces_and_capitals(client, code, typed, user_id):
    assert use(client, typed, user_id).status_code == 200


def test_wrong_used_expired_and_unknown_get_one_answer_and_no_hash(client, db, hashes: Hashes, code):
    """Catches an answer that tells a stranger which user IDs exist or have a code, and bcrypt spent on a guess."""
    expired = open_code(make_person("01FE24BCS035", status="new"), "MNPQRSTU2345", seconds=-1)
    make_person("01FE24BCS036", password=OTHER)
    replies = [use(client, *pair) for pair in ((WRONG, USN), (expired, "01FE24BCS035"), (code, "01FE24BCS036"),
                                               (code, "01FE24BCS099"), (code, "01FE24BCS035"))]
    assert {(reply.status_code, reply.text) for reply in replies} == {(401, replies[0].text)}
    assert replies[0].json() == {"error": NO_CODE} and hashes.calls == 0 and events(db) == []
    assert use(client, code).status_code == 200


def test_five_wrong_codes_start_a_delay_of_their_own(client, clock, code):
    """Catches codes that can be guessed as fast as the network allows. The login counts apart (D-379)."""
    for _ in range(FAILURES_PER_KEY):
        assert use(client, WRONG).status_code == 401
    refused = use(client, code)
    assert (refused.status_code, refused.json()) == (429, {"error": THROTTLED}) and int(refused.headers["retry-after"]) == 60
    assert login(client) == 401
    clock.advance(61)
    assert use(client, code).status_code == 200


def test_wrong_codes_push_no_login_out_of_its_delay(client, auth, clock):
    """Catches one table for both (security review of part 1): a wrong code costs no hash, so a phone fills the table in
    half a minute, and the delay of a password that is being guessed is forgotten with the oldest key."""
    make_person(USN, password=PASSWORD)
    auth.throttle, auth.codes = Throttle(clock, keys_max=20), Throttle(clock, keys_max=20)
    for _ in range(FAILURES_PER_KEY):
        assert login(client, password=OTHER) == 401
    for n in range(40):
        assert use(client, WRONG, f"01FE24BCS{n:03d}").status_code == 401
    assert login(client) == 429


def test_a_wrong_code_for_nobodys_id_is_no_line_of_the_log(client, code, json_log):
    """Catches a log that anybody on the network can turn over: such a request costs no login and no hash. One for an
    account is a line, at most five before its delay."""
    for n in range(100, 110):
        assert use(client, WRONG, f"01FE24BCS{n}").status_code == 401
    assert logged(json_log, "code_failed") == []
    assert use(client, WRONG).status_code == 401
    assert [line["user_id"] for line in logged(json_log, "code_failed")] == [USN]


@pytest.mark.parametrize(("body", "field"), [
    ({"code": "ABCDEFGH234"}, "code"), ({"code": "ABCD2345"}, "code"), ({"code": ""}, "code"), ({"code": "ABCDEFGH2340"}, "code"),
    ({"user_id": "x"}, "user_id"), ({"password": "short"}, "password"), ({"password": USN}, "password"),
    ({"role": "administrator"}, "role")])
def test_a_code_that_cannot_be_is_a_400_and_no_guess(client, auth, hashes: Hashes, code, body, field):
    for _ in range(FAILURES_PER_KEY + 1):
        reply = client.post("/api/auth/code", json={"user_id": USN, "code": code, "password": PASSWORD, **body})
        assert (reply.status_code, reply.json()["field"]) == (400, field), reply.text
    assert hashes.calls == 0 and use(client, code).status_code == 200


def test_a_code_replaced_during_the_hash_sets_no_password(client, db, hashes: Hashes, code):
    hashes.gate = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(use, client, code)
        until(lambda: hashes.started.is_set() or waiting.done())
        with psycopg.connect(db.owner_url) as conn:
            conn.execute("UPDATE personal_codes SET code_hash = repeat('a', 64)")
        hashes.gate.set()
        reply = waiting.result(30)
    assert (reply.status_code, reply.json()) == (401, {"error": NO_CODE}) and events(db) == []
    with psycopg.connect(db.owner_url) as conn:
        assert conn.execute("SELECT status, password_hash FROM users").fetchone() == ("new", None)


def test_no_code_reaches_the_log(client, code, json_log: Path):
    use(client, WRONG)
    use(client, code, "my own password 1")  # typed into the wrong box
    use(client, code)
    text = json_log.read_text(encoding="utf-8")
    assert "code_used" in text and "code_failed" in text
    assert not [secret for secret in (code, WRONG, PASSWORD, "my own password") if secret.lower() in text.lower()]


# --- one's own password ---------------------------------------------------------------------------------------------

def change(client: TestClient, token: str, old: str = PASSWORD, new: str = OTHER, **more):
    return client.put("/api/me/password", headers=bearer(token), json={"old_password": old, "password": new, **more})


def test_a_new_password_ends_the_other_logins_and_keeps_this_one(client, db, live):
    """Catches a changed password that leaves whoever knew the old one logged in, on a page that is open too."""
    make_person(USN, password=PASSWORD)
    make_person("01FE24BCS035", password=PASSWORD)
    mine, other, theirs = session_for(USN), session_for(USN), session_for("01FE24BCS035")
    driver = live()
    pages = {name: driver.connect() for name in ("mine", "other", "theirs")}
    for name, token in (("mine", mine), ("other", other), ("theirs", theirs)):
        pages[name].auth(token)
    assert change(client, mine).status_code == 204
    assert pages["other"].closed() == 4401
    driver.settle()
    assert [client.get("/api/me", headers=bearer(token)).status_code for token in (mine, other, theirs)] == [200, 401, 200]
    assert not pages["mine"].ended and not pages["theirs"].ended
    assert login(client) == 401 and login(client, password=OTHER) == 200


def test_a_wrong_old_password_changes_nothing_and_counts_as_a_failed_login(client, db, hashes: Hashes):
    """Catches a page left open on a lab PC from which the password can be guessed without end."""
    make_person(USN, password=PASSWORD)
    token = session_for(USN)
    for _ in range(FAILURES_PER_KEY):
        reply = change(client, token, "not this one")
        assert (reply.status_code, reply.json()) == (400, {"field": "old_password", "error": OLD_WRONG})
    assert change(client, token).status_code == 429 and login(client) == 429
    assert hashes.made == 0


@pytest.mark.parametrize(("body", "field"), [
    ({"password": "short"}, "password"), ({"password": USN.lower()}, "password"), ({"old_password": "x" * 73}, "old_password"),
    ({"old_password": "\ud800"}, "old_password"), ({"user_id": "01FE24BCS035"}, "user_id")])
def test_a_change_that_cannot_be_is_a_400_naming_its_field(client, db, checks, body, field):
    """No user_id either: a password change is for oneself."""
    make_person(USN, password=PASSWORD)
    text = json.dumps({"old_password": PASSWORD, "password": OTHER, **body})
    reply = client.put("/api/me/password", headers={**bearer(session_for(USN)), "Content-Type": "application/json"}, content=text)
    assert (reply.status_code, reply.json()["field"]) == (400, field), reply.text
    assert checks.calls == 0


def test_a_password_given_up_during_the_check_is_not_set_again(client, db, hashes: Hashes):
    """A personal code made while the new password is hashed wins: catches a change that opens the account again."""
    make_person(USN, password=PASSWORD)
    token = session_for(USN)
    hashes.gate = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(change, client, token)
        until(lambda: hashes.started.is_set() or waiting.done())
        with tx("E4") as t:
            t.execute("UPDATE users SET status = 'new', password_hash = NULL WHERE user_id = %s", (USN,))
            t.execute("DELETE FROM login_sessions")
        hashes.gate.set()
        reply = waiting.result(30)
    assert (reply.status_code, reply.json()) == (401, {"error": LOGIN_REQUIRED})
    with psycopg.connect(db.owner_url) as conn:
        assert conn.execute("SELECT status, password_hash FROM users").fetchone() == ("new", None)


def test_a_password_change_is_one_log_line_and_no_event(client, db, json_log: Path):
    """account_events has no row that a student can repeat (docs/plans/E4-10.md section 5)."""
    make_person(USN, password=PASSWORD)
    token = session_for(USN)
    assert change(client, token).status_code == 204 and events(db) == []
    text = json_log.read_text(encoding="utf-8")
    assert "password_changed" in text and not [s for s in (PASSWORD, OTHER, token_hash(token)) if s in text]
