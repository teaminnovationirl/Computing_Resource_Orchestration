"""Accounts changed by two people at once (E4-10, docs/plans/E4-10.md section 7), on real PostgreSQL: threads with
connections of their own. Each race ends with the invariants."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, cast

import bcrypt
import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.errors import ApiError
from app.common.types import SubmitRequest
from app.e2_scheduling.service import insert_job
from app.e4_monitoring.accounts import NO_CODE, TAKEN, WAITING_FULL, WAITING_MAX, By, SignedUp, lock_accounts, sign_up, use_code
from app.e4_monitoring.auth import Auth, Login
from app.e4_monitoring.classes import add_members
from app.e4_monitoring.classlist import Listed
from tests.e4.support import CHEAP_DUMMY, Hashes, make_person, open_code, open_signup
from tests.helpers import TempDb, assert_invariants

PASSWORD = "a long password"  # noqa: S105 (a test account's)
TIMES = 100
TEACHER = By("FAC001", "10.0.0.1")


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(2) as made:
        yield made


def together(pool: ThreadPoolExecutor, *calls: Callable[[], Any]) -> list[Any]:
    """What each call returned or raised, all let go by one Barrier."""
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> Any:
        barrier.wait(30)
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 (the test judges it)
            return exc

    return [future.result(60) for future in [pool.submit(run, call) for call in calls]]


def make_class(faculty_id: str, name: str = "5A") -> int:
    with tx("E4") as t:
        row = t.execute("INSERT INTO classes (faculty_id, name) VALUES (%s, %s) RETURNING class_id", (faculty_id, name)).fetchone()
    assert row is not None
    return row[0]


def submit_beside(db: TempDb, user_id: str) -> int:
    """A job of user_id inserted as E2 does inside its own lock, on a connection of its own that waits at most 1 s for
    any lock: LockNotAvailable when the job would have to wait for a change to the account."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL lock_timeout = '1s'")
        conn.execute("SET LOCAL ROLE e2_role")
        job_id, _ = insert_job(cast(Tx, conn), user_id, SubmitRequest("cpu_bound", 100, 64, 0, 5), 3,
                               "payloads/" + "a" * 32, "c")  # it only executes statements
    return job_id


@pytest.fixture
def workload(db: TempDb) -> None:
    with tx("E2") as t:
        t.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                  "VALUES ('cpu_bound', 3, 600)")


def test_a_locked_account_holds_up_no_job(db, workload):
    """R3: catches FOR UPDATE. E2 inserts a job while it holds its own lock, so one Submit that waited for a locked
    account would hold up every other Submit too."""
    user_id = make_person("01FE24BCS034", password=PASSWORD)
    with tx("E4") as t:
        [account] = lock_accounts(t, ["01fe24bcs034"])
        t.execute("UPDATE users SET name = 'Asha', role = role WHERE user_id = %s", (account.user_id,))
        assert submit_beside(db, user_id) > 0
    assert_invariants()


def test_accounts_are_locked_in_one_order_and_found_in_any_spelling(db):
    """Catches two changes that lock the same accounts in opposite order, and one that misses an older spelling."""
    for stored in ("01fe24bcs036", "01FE24BCS035", "01FE24BCS034"):
        make_person(stored, name="N", status="waiting", password=PASSWORD)
    with tx("E4") as t:
        found = lock_accounts(t, ["01FE24BCS036", "01fe24bcs034", " 01FE24BCS035", "01FE24BCS099"])
    assert [(a.user_id, a.role, a.name, a.status) for a in found] == [
        (user_id, "student", "N", "waiting") for user_id in ("01FE24BCS034", "01FE24BCS035", "01fe24bcs036")]


def test_an_import_of_500_holds_up_no_job(db, workload):
    """R3 at its largest: a list that names and joins 500 accounts, before its COMMIT."""
    make_person("FAC001", "faculty", password=PASSWORD)
    class_id, students = make_class("FAC001"), [f"01FE24BCS{n:03d}" for n in range(500)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, password_hash) SELECT u, 'student', %s FROM unnest(%s::text[]) u",
                  (CHEAP_DUMMY.decode(), students))
    with tx("E4") as t:
        done = add_members(t, class_id, [Listed(n, user_id, f"Student {n}") for n, user_id in enumerate(students, 2)], TEACHER)
        assert done.added == 500
        for user_id in (students[0], students[250], students[499]):
            assert submit_beside(db, user_id) > 0
    assert_invariants()


def test_two_lists_with_the_same_new_students_both_succeed(db, pool):
    """Race 8: catches the accounts inserted in the file's order, where two lists wait for each other (40P01), and one
    that fails on an account the other has just made (23505). Without retrying(), which would hide a deadlock."""
    for faculty_id in ("FAC001", "FAC002"):
        make_person(faculty_id, "faculty", password=PASSWORD)
    first, second = make_class("FAC001"), make_class("FAC002")

    def load(class_id: int, rows: list[Listed]) -> int:
        with tx("E4") as t:
            return add_members(t, class_id, rows, TEACHER).new_accounts

    for turn in range(TIMES):
        rows = [Listed(n, f"01FE{turn:02d}BCS{n:03d}", f"Student {n}") for n in range(50)]
        with tx("E4") as t:
            t.execute("DELETE FROM class_members")
        made = together(pool, lambda rows=rows: load(first, rows), lambda rows=rows: load(second, rows[::-1]))
        assert all(isinstance(count, int) for count in made) and sum(made) == 50, (turn, made)
        with tx("E4") as t:
            counts = t.execute("SELECT count(*), count(DISTINCT user_id) FROM class_members").fetchone()
        assert counts == (100, 50), turn
    assert_invariants()


# --- sign up and personal codes -------------------------------------------------------------------------------------

def one_of(results: list[Any], won: type, refused: tuple[int, str]) -> int:
    """The place of the one result that won; the other is an ApiError with refused's status and text."""
    winners = [n for n, result in enumerate(results) if isinstance(result, won)]
    losers = [result for result in results if isinstance(result, ApiError)]
    assert len(winners) == 1 and [(lost.status, lost.error) for lost in losers] == [refused], results
    return winners[0]


def account_of(user_id: str) -> tuple[str, str, str | None, int, int]:
    """(status, role, password_hash, its login sessions, its classes)."""
    with tx("E4") as t:
        row = t.execute("SELECT status, role, password_hash, (SELECT count(*) FROM login_sessions s WHERE s.user_id = u.user_id), "
                        "(SELECT count(*) FROM class_members m WHERE m.user_id = u.user_id) FROM users u WHERE user_id = %s",
                        (user_id,)).fetchone()
    assert row is not None
    return cast(Any, row)


def opens(password: str, hashed: str | None) -> bool:
    return hashed is not None and bcrypt.checkpw(password.encode(), hashed.encode())


CODES = ("ABCD2345", "WXYZ6789")


@pytest.fixture
def two_classes(db: TempDb) -> tuple[int, int]:
    """Two teachers' classes with their sign ups open, by CODES."""
    for faculty_id in ("FAC001", "FAC002"):
        make_person(faculty_id, "faculty", password=PASSWORD)
    return open_signup("FAC001", CODES[0]), open_signup("FAC002", CODES[1])


@pytest.mark.parametrize("listed", [True, False], ids=["on the list", "not on the list"])
@pytest.mark.parametrize("second", [0, 1], ids=["one class", "two classes"])
def test_two_sign_ups_for_one_usn(db, auth: Auth, pool, two_classes, listed, second):
    """Race 1: catches a USN whose account two people have opened, or whose password is the loser's. With two classes'
    codes only the account's own row stands between them."""
    for turn in range(TIMES):
        usn = f"01FE24BCS{turn:03d}"
        if listed:
            make_person(usn, status="new")
            with tx("E4") as t:
                t.execute("INSERT INTO class_members SELECT c, %s FROM unnest(%s::bigint[]) c", (usn, list(two_classes)))
        done = together(pool, lambda usn=usn: sign_up(auth, usn, CODES[0], "the first one", "10.0.0.1"),
                        lambda usn=usn: sign_up(auth, usn.lower(), CODES[second], "the second one", "10.0.0.2"))
        won = one_of(done, SignedUp, (409, TAKEN))
        status, _, hashed, sessions, _ = account_of(usn)
        assert (status, sessions) == (("active", 1) if listed else ("waiting", 0)), turn
        assert [opens("the first one", hashed), opens("the second one", hashed)] == [won == 0, won == 1], turn
    assert_invariants()


def test_one_personal_code_is_used_once(db, auth: Auth, pool):
    """Race 2: catches a code that is read and then deleted, with which two people set a password."""
    for turn in range(TIMES):
        usn = make_person(f"01FE24BCS{turn:03d}", status="new")
        code = open_code(usn)
        done = together(pool, *(partial(use_code, auth, usn, code, f"password {n}", "10.0.0.1") for n in range(2)))
        won = one_of(done, Login, (401, NO_CODE))
        status, _, hashed, sessions, _ = account_of(usn)
        assert (status, sessions) == ("active", 1) and opens(f"password {won}", hashed), turn
    assert_invariants()


def test_two_sign_ups_for_the_last_waiting_place(db, auth: Auth, pool, two_classes):
    """Race 7: catches a count that two sign ups read before either has written."""
    ids = [f"01FE24WAIT{n:03d}" for n in range(WAITING_MAX - 1)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, password_hash, status) SELECT u, 'student', %s, 'waiting' "
                  "FROM unnest(%s::text[]) u", (CHEAP_DUMMY.decode(), ids))
        t.execute("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT u, u, 'signed_up', %s, "
                  "'10.0.0.9' FROM unnest(%s::text[]) u", (two_classes[0], ids))
    for turn in range(TIMES):
        users = [f"01FE24BCS{turn:03d}{letter}" for letter in "AB"]
        done = together(pool, *(lambda user_id=user_id: sign_up(auth, user_id, CODES[0], PASSWORD, "10.0.0.1") for user_id in users))
        won = one_of(done, SignedUp, (409, WAITING_FULL))
        with tx("E4") as t:
            left = t.execute("SELECT user_id FROM users WHERE user_id = ANY(%s)", (users,)).fetchall()
            t.execute("UPDATE users SET status = 'new', password_hash = NULL WHERE user_id = %s", (users[won],))
        assert left == [(users[won],)], turn
    assert_invariants()


def test_a_sign_up_beside_the_import_that_names_it(db, auth: Auth, hashes: Hashes, pool, two_classes):
    """Race 9 (R1): catches a student who is on the list and signed up, and yet waits for a teacher who has nothing to
    accept any more. Both write at the moment the password is hashed, so each comes first in some of the turns."""
    hashes.meet = threading.Barrier(2)
    accepted = 0

    def load(usn: str) -> int:
        assert hashes.meet is not None
        hashes.meet.wait(30)
        with tx("E4") as t:
            done = add_members(t, two_classes[0], [Listed(2, usn, "Asha Rao")], TEACHER)
        nonlocal accepted
        accepted += len(done.accepted)
        return done.added

    for turn in range(TIMES):
        usn = f"01FE24BCS{turn:03d}"
        done = together(pool, lambda usn=usn: sign_up(auth, usn, CODES[0], PASSWORD, "10.0.0.1"), lambda usn=usn: load(usn))
        assert isinstance(done[0], SignedUp) and done[1] == 1, (turn, done)
        status, _, hashed, _, classes = account_of(usn)
        assert (status, classes) == ("active", 1) and opens(PASSWORD, hashed), turn
    print(f"\nthe sign up came first in {accepted} of {TIMES} turns")
    assert 0 < accepted < TIMES
    assert_invariants()
