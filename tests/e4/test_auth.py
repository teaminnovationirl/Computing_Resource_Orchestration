"""Login, sessions and access (plan 10.1, PRODUCT_SPEC section 19; slice E4-2)."""
from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Annotated

import bcrypt
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.common.errors import ApiError
from app.common.types import User
from app.e2_scheduling import E2Service
from app.e4_monitoring import auth as auth_module
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import (ANYONE, BCRYPT_COST, BUSY, LAB_IN_PROGRESS, LOGIN_FAILED, LOGIN_REQUIRED, PUBLIC,
                                    ROLE_REFUSED, SESSIONS_MAX, STAFF, Access, Auth, Caller, RouteClass, Scope,
                                    access, check_class, new_password, token_hash)
from tests.e4.support import CHEAP_COST, CHEAP_DUMMY, Checks, Hashes, bearer, drive, make_account, make_person
from tests.helpers import TempDb, make_evaluation, time_passes, wait_until_waiting

SESSIONS = "SELECT token_hash, user_id, expires_at FROM login_sessions WHERE user_id = %s ORDER BY expires_at"


def _login(client: TestClient, user_id: str, password: str) -> str:
    reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
    assert reply.status_code == 200, reply.text
    return reply.json()["token"]


def _owner(db: TempDb) -> psycopg.Connection:
    return psycopg.connect(db.owner_url, autocommit=True)


def test_login_returns_a_token_and_me_names_the_user(client, db):
    """Catches a login that answers without a usable token, or a me that does not name its caller."""
    user_id, password = make_account("faculty")
    reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
    assert reply.status_code == 200
    body = reply.json()
    assert set(body) == {"token", "role", "user_id"} and body["role"] == "faculty" and body["user_id"] == user_id
    me = client.get("/api/me", headers=bearer(body["token"]))
    assert me.status_code == 200
    seen = me.json()
    assert seen["user_id"] == user_id and seen["role"] == "faculty" and seen["sitting"] is None
    with _owner(db) as conn:
        row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    assert abs((datetime.fromisoformat(seen["server_now"]) - row[0]).total_seconds()) < 60


def test_only_the_sha256_of_the_token_is_stored_and_neither_secret_is_logged(client, db, json_log: Path):
    """Catches a stored token (a leaked table would log everyone in), a hash of anything else, and a token or a
    password written to the log."""
    user_id, password = make_account()
    token = _login(client, user_id, password)
    assert client.get("/api/me", headers=bearer(token)).status_code == 200
    with _owner(db) as conn:
        rows = conn.execute("SELECT token_hash, user_id, expires_at::text FROM login_sessions").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(hashlib.sha256(token.encode()).hexdigest(), user_id)]
    assert all(token not in str(value) for row in rows for value in row)
    logged = json_log.read_text(encoding="utf-8")
    assert '"event": "login"' in logged
    assert token not in logged and password not in logged


def test_an_unknown_user_and_a_wrong_password_answer_alike_after_one_check_each(client, checks: Checks):
    """Catches an unknown user answered without a bcrypt check (its timing tells which user_ids exist) and any
    difference between the two answers."""
    user_id, _ = make_account()
    wrong = client.post("/api/auth/login", json={"user_id": user_id, "password": "not-it"})
    assert checks.calls == 1
    unknown = client.post("/api/auth/login", json={"user_id": "nobody_here", "password": "not-it"})
    assert checks.calls == 2
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"error": LOGIN_FAILED}


def test_an_expired_token_is_refused(client, db):
    """Catches a token check that forgets expires_at."""
    user_id, password = make_account()
    token = _login(client, user_id, password)
    with _owner(db) as conn:
        conn.execute("UPDATE login_sessions SET expires_at = clock_timestamp() - interval '1 second' "
                     "WHERE user_id = %s", (user_id,))
    reply = client.get("/api/me", headers=bearer(token))
    assert reply.status_code == 401 and reply.json() == {"error": LOGIN_REQUIRED}
    assert reply.headers["WWW-Authenticate"] == "Bearer"


def test_a_logged_out_token_is_refused_and_only_its_session_ends(client, db):
    """Catches a logout that deletes nothing, or every session of the user."""
    user_id, password = make_account()
    first, second = _login(client, user_id, password), _login(client, user_id, password)
    assert client.post("/api/auth/logout", headers=bearer(first)).status_code == 204
    assert client.get("/api/me", headers=bearer(first)).status_code == 401
    assert client.post("/api/auth/logout", headers=bearer(first)).status_code == 401
    assert client.get("/api/me", headers=bearer(second)).status_code == 200
    with _owner(db) as conn:
        assert [r[0] for r in conn.execute(SESSIONS, (user_id,)).fetchall()] == [
            hashlib.sha256(second.encode()).hexdigest()]


@pytest.mark.parametrize("header", [None, "Basic dXNlcjpwYXNz", "Bearer short", "Bearer " + "a" * 200,
                                    "Bearer abc*def+ghi/jkl=mnopqrstuvwxyz", "Bearer", "Bearer " + "é" * 30],
                         ids=["none", "basic", "short", "long", "not url-safe", "empty", "not ascii"])
def test_a_missing_or_malformed_token_is_401_without_a_query(app, monkeypatch, header):
    """Catches a malformed Authorization header reaching the query, or failing as a 500 (a non-ASCII token in
    encode("ascii")); code review of E4-2."""
    queries: list[str] = []
    real = auth_module._read_caller

    def counting(hashed: str):
        queries.append(hashed)
        return real(hashed)

    monkeypatch.setattr(auth_module, "_read_caller", counting)
    reply = drive(app, "GET", "/api/me", headers=[] if header is None else [("authorization", header)])
    assert reply.status == 401 and reply.json() == {"error": LOGIN_REQUIRED}
    assert queries == []


def test_a_login_never_deletes_the_session_it_returns(client, db):
    """Catches the session cap ranking the new session by expires_at (code review of E4-2): after TOKEN_TTL_S is
    cut, ten older sessions expire later than the new one, and the login answered 200 with a token it had deleted."""
    user_id, password = make_account()
    with _owner(db) as conn:
        for n in range(SESSIONS_MAX):
            conn.execute("INSERT INTO login_sessions VALUES (%s, %s, clock_timestamp() + interval '30 days')",
                         (f"{n:064x}", user_id))
    token = _login(client, user_id, password)
    assert client.get("/api/me", headers=bearer(token)).status_code == 200
    with _owner(db) as conn:
        assert len(conn.execute(SESSIONS, (user_id,)).fetchall()) == SESSIONS_MAX


def test_the_dummy_hash_has_the_users_cost(config, clock, monkeypatch):
    """Catches a cheap dummy: an unknown user_id would answer about 0.35 s sooner than a real one, so user_ids could
    be listed by timing (code review of E4-2)."""
    rounds: list[int] = []
    real = bcrypt.gensalt

    def recording(rounds_: int = 12, prefix: bytes = b"2b") -> bytes:
        rounds.append(rounds_)
        return real(CHEAP_COST, prefix)

    monkeypatch.setattr(auth_module.bcrypt, "gensalt", recording)
    Auth(config, clock)
    assert rounds == [BCRYPT_COST] == [12]


def test_a_user_id_that_names_no_account_is_never_logged(client, json_log: Path):
    """Catches a password typed into the user_id box written to server.log (code review of E4-2): only an account
    that exists is named in a log line."""
    typed = "MyPassw0rd_2026"
    known, _ = make_account()
    client.post("/api/auth/login", json={"user_id": typed, "password": "x"})
    client.post("/api/auth/login", json={"user_id": known, "password": "wrong"})
    logged = json_log.read_text(encoding="utf-8")
    assert typed not in logged
    failed = [json.loads(line) for line in logged.splitlines() if '"login_failed"' in line]
    assert [(line.get("user_id"), line["known"]) for line in failed] == [(None, False), (known, True)]


def test_a_password_over_72_bytes_is_400_before_any_check(client, checks: Checks):
    """Catches a long password reaching bcrypt 5.0, which raises ValueError (a 500), or a check spent on it."""
    user_id, _ = make_account()
    for password in ("a" * 73, "€" * 25):  # 73 bytes; 25 euro signs are 75 bytes in UTF-8
        reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
        assert reply.status_code == 400 and reply.json()["field"] == "password"
    assert checks.calls == 0
    edge = client.post("/api/auth/login", json={"user_id": user_id, "password": "a" * 72})
    assert edge.status_code == 401 and checks.calls == 1


@pytest.mark.parametrize(("body", "field"), [
    ({"user_id": "stu_x1"}, "password"),
    ({"password": "x"}, "user_id"),
    ({"user_id": "stu_x1", "password": 12}, "password"),
    ({"user_id": "stu_x1", "password": "x", "role": "administrator"}, "role"),
    ({"user_id": "ab", "password": "x"}, "user_id"),
    ({"user_id": "has space", "password": "x"}, "user_id"),
], ids=["no password", "no user_id", "a number", "an extra field", "too short", "a space"])
def test_a_malformed_login_is_400_naming_its_field(client, checks: Checks, body, field):
    """Catches FastAPI's 422, a 500, or a check spent on a request that names no possible account."""
    reply = client.post("/api/auth/login", json=body)
    assert reply.status_code == 400, reply.text
    assert reply.json()["field"] == field and set(reply.json()) == {"field", "error"}
    assert checks.calls == 0


def test_a_lone_surrogate_in_the_password_is_400(client, checks: Checks):
    """Catches a password that JSON may carry but UTF-8 cannot, failing in encode() as a 500."""
    user_id, _ = make_account()
    reply = client.post("/api/auth/login", content='{"user_id": "%s", "password": "\\ud800"}' % user_id,
                        headers={"Content-Type": "application/json"})
    assert reply.status_code == 400 and reply.json()["field"] == "password"
    assert checks.calls == 0


def test_a_login_keeps_at_most_ten_sessions_a_user(client, db):
    """Catches unbounded login_sessions rows: a script that logs in again and again fills the table."""
    user_id, password = make_account()
    tokens = [_login(client, user_id, password) for _ in range(SESSIONS_MAX + 2)]
    with _owner(db) as conn:
        assert len(conn.execute(SESSIONS, (user_id,)).fetchall()) == SESSIONS_MAX
    assert [client.get("/api/me", headers=bearer(t)).status_code for t in tokens] == [401, 401] + [200] * SESSIONS_MAX


def test_ten_logins_elsewhere_never_free_the_login_of_an_open_lab_sitting(client, db, config):
    """R1 (D-390): E4-8 lets the bound login end 2 minutes after the deadline, so by expires_at it would be the first that
    the cap drops, and bind() would then take any other PC: a student would pass the sitting on without the teacher. Once
    the sitting has ended, or its time is up, the cap drops that login like any other."""
    e2, exam = E2Service(config), make_evaluation()
    for over in ("ended", "time is up"):
        user_id, password = make_account()
        token = _login(client, user_id, password)
        sitting = e2.join(User(user_id, "student"), exam, token_hash(token), "10.0.0.5")
        with _owner(db) as conn:
            conn.execute("UPDATE login_sessions SET expires_at = %s + interval '2 minutes' WHERE token_hash = %s",
                         (sitting.deadline, token_hash(token)))
        others = [_login(client, user_id, password) for _ in range(SESSIONS_MAX)]
        assert client.get("/api/me", headers=bearer(token)).status_code == 200
        assert not any(e2.bind(sitting.sitting_id, token_hash(other)) for other in others)
        with _owner(db) as conn:
            kept = [row[0] for row in conn.execute(SESSIONS, (user_id,)).fetchall()]
        assert len(kept) == SESSIONS_MAX and token_hash(others[-1]) in kept and token_hash(others[0]) not in kept
        if over == "ended":
            e2.end_sitting(sitting.sitting_id, user_id)
        else:
            time_passes(db, exam, 3601)
        _login(client, user_id, password)
        assert client.get("/api/me", headers=bearer(token)).status_code == 401


def test_a_login_deletes_the_users_expired_sessions(client, db):
    """Catches expired rows kept for ever."""
    user_id, password = make_account()
    stale = "f" * 64
    with _owner(db) as conn:
        conn.execute("INSERT INTO login_sessions VALUES (%s, %s, clock_timestamp() - interval '1 minute')",
                     (stale, user_id))
    _login(client, user_id, password)
    with _owner(db) as conn:
        assert stale not in [r[0] for r in conn.execute(SESSIONS, (user_id,)).fetchall()]


def test_access_refuses_a_role_it_does_not_admit(db, config, clock, checks):
    """Catches a role check that lets a student reach a staff route."""
    made = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install(made, config, clock, auth=Auth(config, clock, dummy_hash=b"", check=checks))

    @made.get("/api/staff_only")
    def staff_only(caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, str]:
        return {"role": "" if caller.user is None else caller.user.role}

    with TestClient(made, raise_server_exceptions=False) as client:
        student, faculty = make_account("student"), make_account("faculty")
        tokens = [_login(client, *who) for who in (student, faculty)]
        refused = client.get("/api/staff_only", headers=bearer(tokens[0]))
        assert refused.status_code == 403 and refused.json() == {"error": ROLE_REFUSED}
        assert client.get("/api/staff_only", headers=bearer(tokens[1])).json() == {"role": "faculty"}


def test_a_blocked_route_is_refused_while_a_lab_sitting_is_open():
    """Catches the class check of section 19 letting a blocked route through a lab sitting (E4-8 fills the scope)."""
    lab = Scope(sitting_id=5, lab_session_id=7, lab=True)
    with pytest.raises(ApiError) as refused:
        check_class(RouteClass.BLOCKED, lab)
    assert refused.value.status == 403 and refused.value.error == LAB_IN_PROGRESS
    for open_class in (RouteClass.ALWAYS, RouteClass.EVALUATION):
        check_class(open_class, lab)
    check_class(RouteClass.BLOCKED, Scope())


def test_access_takes_only_known_roles():
    """Catches a typo in a route's roles that would refuse everyone, or admit a role that does not exist."""
    with pytest.raises(ValueError, match="guest"):
        Access(RouteClass.ALWAYS, frozenset({"guest"}))
    with pytest.raises(ValueError, match="PUBLIC"):  # an empty set is a typo, never public (security review of E4-2)
        Access(RouteClass.BLOCKED, frozenset())
    with pytest.raises(ValueError, match="PUBLIC"):
        Access(RouteClass.BLOCKED, PUBLIC | STAFF)
    assert Access(RouteClass.BLOCKED, ANYONE).roles == ANYONE and Access(RouteClass.ALWAYS, PUBLIC).roles == PUBLIC


def test_a_database_error_during_login_is_a_500_and_counts_no_failure(client, auth: Auth, monkeypatch):
    """Catches a login that counts the server's fault against the student, or answers it with its text."""
    user_id, password = make_account()

    def down(_user_id: str) -> None:
        raise psycopg.OperationalError("the server closed the connection: secret detail")

    with monkeypatch.context() as patch:
        patch.setattr(auth_module, "_read_user", down)
        replies = [client.post("/api/auth/login", json={"user_id": user_id, "password": password})
                   for _ in range(6)]
    assert [r.status_code for r in replies] == [500] * 6
    assert all("secret" not in r.text for r in replies)
    assert auth.throttle.refusal(user_id, "10.0.0.1") is None
    assert client.post("/api/auth/login", json={"user_id": user_id, "password": password}).status_code == 200


# --- E4-10: accounts in four states, and passwords people choose ----------------------------------------------------

RIGHT = "a long password"
STATES = {"waiting": auth_module.WAITING, "blocked": auth_module.BLOCKED}


def _try(client: TestClient, user_id: str, password: str) -> tuple[int, dict[str, object], dict[str, str]]:
    reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
    return reply.status_code, reply.json(), {k: v for k, v in reply.headers.items() if k != "date"}


@pytest.mark.parametrize("status", STATES)
def test_the_right_password_of_an_account_that_may_not_log_in_is_told_why(client, db, status):
    """Catches a login that works while an account waits or is blocked, one that says only "login failed" to its owner,
    and one that tells a stranger with a wrong password that the account exists."""
    user_id = make_person("01FE24BCS034", status=status, password=RIGHT)
    assert _try(client, user_id, RIGHT)[:2] == (403, {"error": STATES[status]})
    assert _try(client, user_id, "wrong")[:2] == (401, {"error": LOGIN_FAILED})
    with _owner(db) as conn:
        assert conn.execute(SESSIONS, (user_id,)).fetchall() == []


def test_an_account_without_a_password_answers_as_an_unknown_user_does(client, checks: Checks, db):
    """R5: catches a 500 or another text for a USN that a class list named and nobody opened yet, and an answer without a
    bcrypt check, whose timing would say which USNs are free to take."""
    make_person("01FE24BCS034", status="new")
    make_person("01FE24BCS035", status="blocked")
    answers = [_try(client, user_id, RIGHT) for user_id in ("01FE24BCS034", "01FE24BCS035", "01FE24BCS099")]
    assert answers[0] == answers[1] == answers[2]
    assert answers[0][:2] == (401, {"error": LOGIN_FAILED})
    assert checks.against == [CHEAP_DUMMY] * 3


def test_even_the_dummys_own_password_opens_no_account(client, db):
    """Catches a login that takes the dummy's check for the account's own."""
    make_person("01FE24BCS034", status="new")
    assert _try(client, "01FE24BCS034", "the dummy matches no password")[0] == 401


@pytest.mark.parametrize("status", ["waiting", "blocked", "new"])
def test_a_token_ends_with_its_account(client, db, status):
    """Catches a block that a login session already open outlives, should its row ever be left behind: the state is read
    with the token, and the hub reads the same every 60 s."""
    user_id, password = make_account()
    token = _login(client, user_id, password)
    with _owner(db) as conn:
        conn.execute("UPDATE users SET status = %s, password_hash = CASE WHEN %s <> 'new' THEN password_hash END "
                     "WHERE user_id = %s", (status, status, user_id))
    reply = client.get("/api/me", headers=bearer(token))
    assert (reply.status_code, reply.json()) == (401, {"error": LOGIN_REQUIRED})


@pytest.mark.parametrize("name", ["Asha Rao", None])
def test_me_gives_the_name_an_account_has(client, db, name):
    user_id = make_person("01FE24BCS034", name=name, password=RIGHT)
    me = client.get("/api/me", headers=bearer(_login(client, user_id, RIGHT))).json()
    assert me["name"] == name


@pytest.mark.parametrize("change", ["UPDATE users SET status = 'blocked' WHERE user_id = %s",
                                    "UPDATE users SET password_hash = '$2b$12$' || repeat('.', 53) WHERE user_id = %s"],
                         ids=["blocked", "a new password"])
def test_a_login_waits_for_a_change_to_its_account_and_then_fails(client, db, change):
    """Catches a login that checked the password just before the account was blocked, or its password replaced, and writes
    its session just after: the block would have ended every login but this one. The session's transaction reads the
    account's row FOR SHARE, so it waits for the change and sees it."""
    user_id, password = make_account()
    with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(db.owner_url) as staff:
        staff.execute(change, (user_id,))
        staff.execute("DELETE FROM login_sessions WHERE user_id = %s", (user_id,))
        login = pool.submit(_try, client, user_id, password)
        wait_until_waiting(db, 1, [login])
        assert not login.done(), "the login did not wait for the account's row"
        staff.commit()
        assert login.result(timeout=30)[:2] == (401, {"error": LOGIN_FAILED})
        assert staff.execute(SESSIONS, (user_id,)).fetchall() == []


@pytest.mark.parametrize(("password", "error"), [
    ("1234567", "must be at least 8 characters"), ("", "must be at least 8 characters"),
    ("a" * 73, "must be at most 72 bytes"), ("€" * 25, "must be at most 72 bytes"),
    ("eight\x00characters", "must not hold a NUL character"), ("\ud800" * 8, "must be text"),
    ("01FE24BCS034", "must not be your user ID"), (" 01fe24bcs034 ", "must not be your user ID"),
])
def test_a_password_that_a_person_may_not_choose(password, error):
    with pytest.raises(ApiError) as refused:
        new_password(password, "01FE24BCS034")
    assert (refused.value.status, refused.value.field, refused.value.error) == (400, "password", error)


@pytest.mark.parametrize("password", ["12345678", "a" * 72, "ಕನ್ನಡ ಪದ", "€" * 24, "01FE24BCS034x"])
def test_a_password_that_a_person_may_choose(password):
    assert new_password(password, "01FE24BCS034") == password.encode()


def test_a_new_password_is_hashed_at_the_users_cost_and_logs_in(config, clock, monkeypatch):
    """Catches cheap hashes: a stolen table would be quick to break."""
    rounds: list[int] = []
    real = bcrypt.gensalt

    def recording(rounds_: int = 12, prefix: bytes = b"2b") -> bytes:
        rounds.append(rounds_)
        return real(CHEAP_COST, prefix)

    monkeypatch.setattr(auth_module.bcrypt, "gensalt", recording)
    auth = Auth(config, clock, dummy_hash=CHEAP_DUMMY)
    hashed = auth.hash(b"a long password", "10.0.0.1")
    assert bcrypt.checkpw(b"a long password", hashed.encode()) and rounds == [BCRYPT_COST]


def test_new_passwords_share_the_logins_places(config, clock, hashes: Hashes):
    """Catches a hash outside the four places: 300 students signing up would take every request thread and every core."""
    auth = Auth(config, clock, dummy_hash=CHEAP_DUMMY, make=hashes.make, checks_at_once=1, slot_wait_s=0.05,
                waiters_max=1)
    hashes.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(auth.hash, b"a long password", "10.0.0.1")
        assert hashes.started.wait(10)
        with pytest.raises(ApiError) as busy:
            auth.hash(b"another password", "10.0.0.1")
        assert (busy.value.status, busy.value.error, busy.value.retry_after_s) == (429, BUSY, 1)
        hashes.gate.set()
        assert first.result(timeout=10).startswith("$2b$")
    assert auth.hash(b"a third password", "10.0.0.1").startswith("$2b$")  # the place was given back
