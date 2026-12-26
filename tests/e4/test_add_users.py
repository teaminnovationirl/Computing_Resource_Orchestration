"""scripts/add_users.py (plan 10.1; slice E4-2), on orch_test like the capacity.py tests: every row checked first,
one tx("E4") or nothing, bcrypt at cost 12, and neither a password nor DATABASE_URL ever printed."""
from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path

import bcrypt
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.common.clock import FakeClock
from app.common.db import close_pool, init_pool
from app.config import Config
from app.e4_monitoring.auth import Auth
from scripts import add_users
from tests.e4.support import CHEAP_COST, CHEAP_DUMMY

PASSWORD_A = "correct horse 1"  # noqa: S105 (a test account's)
PASSWORD_B = "battery, staple 2"  # noqa: S105 (a test account's; a comma, quoted in the file)


@pytest.fixture
def made(urls) -> Iterator[list[str]]:
    """user_ids a test creates on orch_test, deleted afterwards (their sessions go with them, and their events, which
    only the owner without triggers can delete)."""
    ids: list[str] = []
    yield ids
    with psycopg.connect(urls.owner, autocommit=True) as conn, conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        for table in ("account_events", "personal_codes", "login_sessions", "users"):
            conn.execute(sql.SQL("DELETE FROM {} WHERE user_id = ANY(%s)").format(sql.Identifier(table)), (ids,))


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(3).upper()}"


def _file(tmp_path: Path, text: str | bytes) -> Path:
    path = tmp_path / f"users_{secrets.token_hex(3)}.csv"
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return path


def _users(urls, ids: list[str]) -> list[tuple[str, str, str]]:
    with psycopg.connect(urls.owner) as conn:
        return conn.execute("SELECT user_id, role, password_hash FROM users WHERE user_id = ANY(%s) "
                            "ORDER BY user_id", (ids,)).fetchall()


def test_writes_every_account_through_e4_and_never_prints_a_password(urls, made, tmp_path, capsys):
    """Catches a missing SET LOCAL ROLE e4_role (orch_app alone cannot write users), a password stored or printed,
    and a CSV quote read as part of a password."""
    ids = [_new_id("STU"), _new_id("FAC"), _new_id("ADM")]
    made.extend(ids)
    path = _file(tmp_path, f'user_id,role,password\n{ids[0]},student,{PASSWORD_A}\n{ids[1]},faculty,"{PASSWORD_B}"\n'
                           f"\n{ids[2]},administrator,{PASSWORD_A}\n")
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    out = capsys.readouterr()
    assert "Wrote 3 accounts" in out.out and "orch_test" in out.out
    assert PASSWORD_A not in out.out + out.err and PASSWORD_B not in out.out + out.err
    rows = {row[0]: row for row in _users(urls, ids)}
    assert {uid: rows[uid][1] for uid in ids} == {ids[0]: "student", ids[1]: "faculty", ids[2]: "administrator"}
    for uid, password in zip(ids, (PASSWORD_A, PASSWORD_B, PASSWORD_A), strict=True):
        assert rows[uid][2].startswith(f"$2b$0{CHEAP_COST}$")
        assert bcrypt.checkpw(password.encode(), rows[uid][2].encode())


def test_the_default_cost_is_12():
    """Catches a cheap default cost, which makes a stolen hash quick to break."""
    [(_, _, hashed)] = add_users.hash_accounts([add_users.Account("stu_cost", "student", "x")])
    assert hashed.startswith("$2b$12$")


def test_a_written_account_can_log_in(urls, made, tmp_path):
    """Catches a hash login cannot check, such as one of a different encoding of the password."""
    user_id = _new_id("STU")
    made.append(user_id)
    path = _file(tmp_path, f"user_id,role,password\n{user_id},student,päss €\n")
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    init_pool(urls.app, min_size=1, max_size=1)
    try:
        done = Auth(Config(), FakeClock(), dummy_hash=CHEAP_DUMMY).login(user_id, "päss €", "127.0.0.1")
    finally:
        close_pool()
    assert done.user_id == user_id and done.role == "student"


def test_an_existing_user_refuses_the_whole_file(urls, made, tmp_path, capsys):
    """Catches a partial write, or a silent overwrite of an existing account's role and password."""
    existing, new = _new_id("STU"), _new_id("STU")
    made.extend([existing, new])
    with psycopg.connect(urls.owner, autocommit=True) as conn:
        conn.execute("INSERT INTO users VALUES (%s, 'student', %s)", (existing, "$2b$12$" + "." * 53))
    path = _file(tmp_path, f"user_id,role,password\n{new},student,a\n{existing},administrator,b\n")
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 1
    err = capsys.readouterr().err
    assert f"user {existing} already exists" in err and "Nothing was written" in err and err.count("\n") == 1
    assert _users(urls, [existing, new]) == [(existing, "student", "$2b$12$" + "." * 53)]


BAD_FILES = {
    "no header": ("stu_x01,student,a\n", "line 1 must be the header"),
    "another header": ("user,role,password\nstu_x01,student,a\n", "line 1 must be the header"),
    "a bad user_id": ("user_id,role,password\nstu x01,student,a\n", "line 2: user_id"),
    "a user_id twice": ("user_id,role,password\nstu_x01,student,a\nstu_x01,faculty,b\n", "line 3: user stu_x01"),
    "a bad role": ("user_id,role,password\nstu_x01,teacher,a\n", "line 2: role"),
    "an empty password": ("user_id,role,password\nstu_x01,student,\n", "line 2: the password"),
    "a password over 72 bytes": ("user_id,role,password\nstu_x01,student," + "€" * 25 + "\n",
                                 "line 2: the password"),
    "a NUL in the password": ("user_id,role,password\nstu_x01,student,a\x00b\n", "line 2: the password"),
    "four fields": ("user_id,role,password\nstu_x01,student,a,b\n", "line 2: expected 3 fields"),
    "no account": ("user_id,role,password\n\n", "the file holds no account"),
    "not UTF-8": (b"user_id,role,password\nstu_x01,student,\xff\xfe\n", "is not UTF-8 text"),
    "over 1 MiB": ("user_id,role,password\n" + "x" * add_users.FILE_MAX_BYTES, "is larger than"),
    "over 2,000 rows": ("user_id,role,password\n" + "".join(f"stu_{n:05d},student,a\n"
                                                           for n in range(add_users.ROWS_MAX + 1)),
                        f"more than {add_users.ROWS_MAX} accounts"),
    "a field over csv's limit": ("user_id,role,password\nstu_x01,student," + "p" * 200_000 + "\n",
                                 "line 2: cannot be read as CSV"),  # csv's 131,072 characters (code review of E4-2)
    "the password is the user_id": ("user_id,role,password\nstu_x01,student,stu_x01\n",
                                    "line 2: the password must not be the user_id"),  # security review of E4-2
}


@pytest.mark.parametrize("name", list(BAD_FILES))
def test_a_bad_file_is_refused_in_one_line_before_anything_is_hashed(urls, tmp_path, capsys, monkeypatch, name):
    """Catches a traceback, a refusal that names no line, a hash spent before the whole file is checked, or a
    password quoted in the message."""
    text, said = BAD_FILES[name]
    hashed: list[int] = []
    monkeypatch.setattr(add_users, "hash_accounts", lambda accounts, cost: hashed.append(1) or [])
    path = _file(tmp_path, text)
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}) == 2
    err = capsys.readouterr().err
    assert said in err and err.count("\n") == 1, err
    assert hashed == []
    assert "€" not in err and "a\x00b" not in err and len(err) < 300


def test_reset_gives_existing_accounts_new_passwords_and_ends_their_sessions(urls, made, tmp_path, capsys):
    """Catches a runbook that cannot replace the demo's passwords (plan 16.1, security review of E4-2): --reset
    changes only the passwords of the accounts named, and their sessions end."""
    ids = [_new_id("STU"), _new_id("FAC")]
    made.extend(ids)
    first = _file(tmp_path, f"user_id,role,password\n{ids[0]},student,old-one\n{ids[1]},faculty,old-two\n")
    assert add_users.main([str(first)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    with psycopg.connect(urls.owner, autocommit=True) as conn:
        conn.execute("INSERT INTO login_sessions VALUES (%s, %s, clock_timestamp() + interval '1 hour')",
                     ("a" * 64, ids[0]))
    again = _file(tmp_path, f"user_id,role,password\n{ids[0]},student,new-one\n{ids[1]},faculty,new-two\n")
    assert add_users.main(["--reset", str(again)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    assert "Reset 2 accounts" in capsys.readouterr().out
    rows = {row[0]: row for row in _users(urls, ids)}
    assert [rows[uid][1] for uid in ids] == ["student", "faculty"]
    for uid, password in zip(ids, ("new-one", "new-two"), strict=True):
        assert bcrypt.checkpw(password.encode(), rows[uid][2].encode())
    with psycopg.connect(urls.owner) as conn:
        assert conn.execute("SELECT count(*) FROM login_sessions WHERE user_id = ANY(%s)", (ids,)).fetchone() == (0,)


@pytest.mark.parametrize("case", ["unknown", "another role"])
def test_reset_refuses_an_unknown_account_or_another_role_and_changes_nothing(urls, made, tmp_path, capsys, case):
    """Catches --reset creating an account, or changing a role (FA002 guards faculty, and a role is not this tool's)."""
    user_id = _new_id("STU")
    made.append(user_id)
    first = _file(tmp_path, f"user_id,role,password\n{user_id},student,old-one\n")
    assert add_users.main([str(first)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    before = _users(urls, [user_id])
    other = _new_id("STU")
    made.append(other)
    lines = (f"{user_id},student,new-one\n{other},student,new-two\n" if case == "unknown"
             else f"{user_id},administrator,new-one\n")
    again = _file(tmp_path, f"user_id,role,password\n{lines}")
    assert add_users.main(["--reset", str(again)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 1
    err = capsys.readouterr().err
    assert ("does not exist" if case == "unknown" else "changes no role") in err and err.count("\n") == 1
    assert _users(urls, [user_id]) == before and _users(urls, [other]) == []


def test_shared_passwords_are_named_in_a_warning_without_the_password(urls, made, tmp_path, capsys):
    """Catches a shared default password nobody notices: a guess at a fresh account is never held (D-226)."""
    ids = [_new_id("STU") for _ in range(3)]
    made.extend(ids)
    path = _file(tmp_path, f"user_id,role,password\n{ids[0]},student,lab-2026\n{ids[1]},student,own-one\n"
                           f"{ids[2]},student,lab-2026\n")
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 0
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "2 accounts share one password" in err
    assert ids[0] in err and ids[2] in err and ids[1] not in err and "lab-2026" not in err
    assert "cannot change" not in err  # everybody can since E4-10


def test_an_unexpected_database_error_is_one_line(urls, tmp_path, capsys, monkeypatch):
    """Catches a traceback for a database refusal other than a lost connection (orch_app without e4_role, say)."""
    def refused(*_args, **_kwargs):
        raise psycopg.errors.InsufficientPrivilege("permission denied for table users")

    monkeypatch.setattr(add_users, "write", refused)
    path = _file(tmp_path, "user_id,role,password\nstu_x01,student,a\n")
    assert add_users.main([str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST) == 1
    err = capsys.readouterr().err
    assert "orch_test" in err and "Nothing was written" in err and err.count("\n") == 1, err


def test_a_missing_file_is_refused(urls, tmp_path, capsys):
    """Catches a traceback for a mistyped path."""
    assert add_users.main([str(tmp_path / "missing.csv")], env={"DATABASE_URL": urls.app}) == 2
    err = capsys.readouterr().err
    assert "cannot read" in err and err.count("\n") == 1


def test_a_malformed_database_url_is_a_bad_setting_and_never_printed(tmp_path, capsys):
    """Catches psycopg quoting DATABASE_URL, password and all (D-137)."""
    path = _file(tmp_path, "user_id,role,password\nstu_x01,student,a\n")
    url = "postgresql://orch_app:s3cret@[::1:5432/orch"
    assert add_users.main([str(path)], env={"DATABASE_URL": url}, cost=CHEAP_COST) == 2
    err = capsys.readouterr().err
    assert "s3cret" not in err and "DATABASE_URL" in err and err.count("\n") == 1


def test_a_refused_connection_is_one_line(urls, tmp_path, capsys):
    """Catches a psycopg traceback when the database refuses the connection."""
    path = _file(tmp_path, "user_id,role,password\nstu_x01,student,a\n")
    refused = make_conninfo(urls.app, password="wrong")  # noqa: S106 (wrong on purpose)
    assert add_users.main([str(path)], env={"DATABASE_URL": refused}, cost=CHEAP_COST) == 1
    err = capsys.readouterr().err
    assert "database orch_test" in err and err.count("\n") == 1, err


# --- E4-10: one spelling, states and events -------------------------------------------------------------------------

def _run(urls, tmp_path: Path, lines: str, *flags: str) -> int:
    path = _file(tmp_path, "user_id,role,password\n" + lines)
    return add_users.main([*flags, str(path)], env={"DATABASE_URL": urls.app}, cost=CHEAP_COST)


def _events(urls, user_id: str) -> list[tuple[str, str | None, str]]:
    with psycopg.connect(urls.owner) as conn:
        return conn.execute("SELECT kind, actor_id, address FROM account_events WHERE user_id = %s ORDER BY event_id",
                            (user_id,)).fetchall()


def test_an_id_typed_in_small_letters_is_stored_in_capitals_and_leaves_an_event(urls, made, tmp_path):
    """Catches a script that makes the account 01fe24bcs034, which the class list would then make again."""
    user_id = _new_id("STU")
    made.append(user_id)
    assert _run(urls, tmp_path, f"{user_id.lower()},student,{PASSWORD_A}\n") == 0
    assert [row[:2] for row in _users(urls, [user_id, user_id.lower()])] == [(user_id, "student")]
    assert _events(urls, user_id) == [("created", None, "server")]


def test_another_spelling_of_an_existing_account_refuses_the_file(urls, made, tmp_path, capsys):
    user_id = _new_id("STU")
    made.extend([user_id, user_id.lower()])
    with psycopg.connect(urls.owner, autocommit=True) as conn:  # an account of before E4-10
        conn.execute("INSERT INTO users (user_id, role, password_hash) VALUES (%s, 'student', %s)",
                     (user_id.lower(), "$2b$12$" + "." * 53))
    assert _run(urls, tmp_path, f"{user_id},student,{PASSWORD_A}\n") == 1
    assert f"user {user_id.lower()} already exists" in capsys.readouterr().err
    assert [row[0] for row in _users(urls, [user_id, user_id.lower()])] == [user_id.lower()]


def test_two_spellings_in_one_file_are_one_account_twice(urls, tmp_path, capsys):
    assert _run(urls, tmp_path, "stu_x01,student,aaaaaaaa\nSTU_X01,student,bbbbbbbb\n") == 2
    assert "line 3: user STU_X01 appears twice" in capsys.readouterr().err


def test_a_password_that_is_the_user_id_in_another_spelling_is_refused(urls, tmp_path, capsys):
    assert _run(urls, tmp_path, "STU_X01,student,stu_x01\n") == 2
    assert "line 2: the password must not be the user_id" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "after"), [("new", "active"), ("waiting", "active"), ("active", "active"),
                                               ("blocked", "blocked")])
def test_reset_opens_an_account_unless_it_is_blocked(urls, made, tmp_path, capsys, status, after):
    """The one way back in for a server whose only administrator forgot the password (docs/plans/E4-10.md section 3). It
    ends a personal code too, which would let its holder replace the new password; a block is an administrator's."""
    user_id = _new_id("ADM")
    made.append(user_id)
    with psycopg.connect(urls.owner, autocommit=True) as conn:
        conn.execute("INSERT INTO users (user_id, role, password_hash, status) VALUES (%s, 'administrator', %s, %s)",
                     (user_id, None if status == "new" else "$2b$12$" + "." * 53, status))
        conn.execute("INSERT INTO personal_codes VALUES (%s, %s, clock_timestamp() + interval '1 day')",
                     (user_id, "ab" * 32))
    assert _run(urls, tmp_path, f"{user_id.lower()},administrator,{PASSWORD_A}\n", "--reset") == 0
    [(_, _, hashed)] = _users(urls, [user_id])
    assert bcrypt.checkpw(PASSWORD_A.encode(), hashed.encode())
    with psycopg.connect(urls.owner) as conn:
        assert conn.execute("SELECT status FROM users WHERE user_id = %s", (user_id,)).fetchone() == (after,)
        assert conn.execute("SELECT count(*) FROM personal_codes WHERE user_id = %s", (user_id,)).fetchone() == (0,)
    assert _events(urls, user_id) == [("password_reset", None, "server")]
    warned = f"add_users.py: warning: still blocked, so the new password does not open it yet: {user_id}\n"
    assert capsys.readouterr().err == (warned if status == "blocked" else "")
