"""The first administrator of a new server, made with the setup code in its window (E4-10, docs/plans/E4-10.md sections 2 and 3,
step 7). tests/system/test_setup_code.py runs it on a real server."""
from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.e4_monitoring.setup as first_run
from app.e4_monitoring.auth import FAILURES_PER_KEY, THROTTLED
from app.e4_monitoring.setup import DONE, ID_TAKEN, WRONG_CODE, Setup, no_administrator
from tests.e4.support import Hashes, bearer, make_person
from tests.helpers import TempDb

CODE, PASSWORD = "ABCDEFGH2345", "a long password"


@pytest.fixture
def unclaimed(app: FastAPI) -> Setup:
    """A server that started without an administrator, as app/main.py's _start() leaves it."""
    app.state.setup = Setup(CODE)
    return app.state.setup


def set_up(client: TestClient, code: str = CODE, user_id: str = "ADM001", **more):
    return client.post("/api/setup", json={"code": code, "user_id": user_id, "name": "Asha Rao", "password": PASSWORD, **more})


def needed(client: TestClient) -> bool:
    reply = client.get("/api/setup")
    assert reply.status_code == 200
    return reply.json()["needed"]


def administrators(db: TempDb) -> list[tuple]:
    with psycopg.connect(db.owner_url) as conn:
        return conn.execute("SELECT user_id, name, status FROM users WHERE role = 'administrator' ORDER BY user_id").fetchall()


@pytest.mark.parametrize("code", [CODE, "abcd-efgh-2345", " ABCD EFGH 2345 "])
def test_the_code_makes_the_first_administrator_who_is_logged_in(client, db, unclaimed, code):
    assert needed(client)
    reply = set_up(client, code, "adm001")
    said = reply.json()
    assert (reply.status_code, said["user_id"], said["role"]) == (201, "ADM001", "administrator")
    assert client.get("/api/people", headers=bearer(said["token"])).status_code == 200
    assert administrators(db) == [("ADM001", "Asha Rao", "active")] and not needed(client)
    assert client.post("/api/auth/login", json={"user_id": "ADM001", "password": PASSWORD}).status_code == 200
    with psycopg.connect(db.owner_url) as conn:
        assert conn.execute("SELECT user_id, kind, actor_id, address FROM account_events").fetchall() == [
            ("ADM001", "created", "ADM001", "10.0.0.1")]


def test_the_code_works_once(client, db, unclaimed):
    set_up(client)
    again = set_up(client, user_id="ADM002")
    assert (again.status_code, again.json()) == (409, {"error": DONE}) and len(administrators(db)) == 1


def test_a_server_that_started_with_an_administrator_has_no_code(client, db, hashes: Hashes):
    """Catches the setup left open on a server that is in use: the code would then be None, or empty."""
    assert not needed(client)
    for code in (CODE, "222222222222"):
        reply = set_up(client, code)
        assert (reply.status_code, reply.json()) == (409, {"error": DONE})
    assert administrators(db) == [] and hashes.calls == 0


def test_five_wrong_codes_start_a_delay_whatever_the_id(client, db, clock, hashes: Hashes, unclaimed):
    """Without a hash. Catches a delay counted by the ID typed, which is free to choose here: a new one each time would be
    a guess, and a line of server.log, as fast as the network allows."""
    for n in range(FAILURES_PER_KEY):
        reply = set_up(client, "222222222222", f"ADM00{n}")
        assert (reply.status_code, reply.json()) == (401, {"error": WRONG_CODE})
    refused = set_up(client)
    assert (refused.status_code, refused.json()) == (429, {"error": THROTTLED}) and hashes.calls == 0
    clock.advance(61)
    assert set_up(client).status_code == 201


def test_an_administrator_made_by_the_script_meanwhile_ends_the_setup(client, db, unclaimed):
    """Catches a code that stays good after scripts/add_users.py has made the administrator."""
    make_person("ADM001", "administrator", password=PASSWORD)
    reply = set_up(client, user_id="ADM002")
    assert (reply.status_code, reply.json()) == (409, {"error": DONE})
    assert [row[0] for row in administrators(db)] == ["ADM001"] and not needed(client)


@pytest.mark.parametrize("status", ["new", "blocked"])
def test_an_administrator_who_cannot_log_in_is_none(client, db, unclaimed, status):
    make_person("ADM001", "administrator", status=status)
    assert no_administrator() and set_up(client, user_id="ADM002").status_code == 201 and not no_administrator()


def test_an_id_that_exists_is_refused_and_the_code_stays_good(client, db, unclaimed):
    make_person("fac001", "faculty", password=PASSWORD)
    reply = set_up(client, user_id="FAC001")
    assert (reply.status_code, reply.json()) == (409, {"field": "user_id", "error": ID_TAKEN})
    assert needed(client) and set_up(client).status_code == 201


@pytest.mark.parametrize(("body", "field"), [
    ({"code": "ABCD2345"}, "code"), ({"user_id": "a b"}, "user_id"), ({"name": " "}, "name"), ({"password": "short"}, "password"),
    ({"password": "ADM001-1", "user_id": "adm001-1"}, "password"), ({"role": "administrator"}, "role")])
def test_a_setup_that_cannot_be_is_a_400_and_no_guess(client, unclaimed, body, field):
    for _ in range(FAILURES_PER_KEY + 1):
        reply = client.post("/api/setup", json={"code": CODE, "user_id": "ADM001", "name": "A", "password": PASSWORD, **body})
        assert (reply.status_code, reply.json()["field"]) == (400, field), reply.text
    assert set_up(client).status_code == 201


def test_whether_it_is_needed_costs_no_query(client, unclaimed, monkeypatch):
    """Every visitor of the login page asks (docs/plans/E4-10.md section 3)."""
    monkeypatch.setattr(first_run, "tx", lambda role: pytest.fail("a query"))
    assert needed(client)


def test_the_setup_code_is_in_no_log_line(client, unclaimed, json_log: Path):
    set_up(client, "MNPQRSTU2345")
    set_up(client)
    text = json_log.read_text(encoding="utf-8").upper()
    assert "SETUP_FAILED" in text and "SETUP_DONE" in text
    assert not [secret for secret in (CODE, "ABCD-EFGH-2345", "MNPQRSTU2345", PASSWORD.upper()) if secret in text]
