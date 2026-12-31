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
from app.common.errors import ApiError, NotFound
from app.e2_scheduling.service import insert_job
from app.common.types import SubmitRequest, User
from app.e4_monitoring.accounts import (CODE_OPEN, CLASS_MAX, LAST_ADMINISTRATOR, NO_CODE, STAFF_ID, TAKEN, WAITING_FULL, WAITING_MAX, Account,
                                        By, Given, SignedUp, accept, block, code_hash, lock_accounts, make_code, make_staff, rename, sign_up,
                                        use_code)
from app.e4_monitoring.auth import LOGIN_FAILED, LOGIN_REQUIRED, Auth, Login
from app.e4_monitoring.classes import Added, _open_signup as open_the_signup, add_members
from app.e4_monitoring.classlist import Listed
from app.e4_monitoring.setup import DONE, Setup
from tests.e4.support import CHEAP_DUMMY, Checks, Hashes, make_person, open_code, open_signup
from tests.helpers import TempDb, assert_invariants, wait_until_waiting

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


LATE_MOST = 6


class Start:
    """Where one side, whose password has been checked or hashed (Checks.then), and the other start to write together. Over
    the turns one of them is late by LATE_MOST to 0 round trips to the database, and then the other, so that each comes
    first in some turns and the steps of the two meet in many ways."""

    def __init__(self, db: TempDb, checks: Checks) -> None:
        self._barrier = threading.Barrier(2)
        self._conn = psycopg.connect(db.owner_url, autocommit=True)
        self.turn = 0
        checks.then = partial(self._go, 1)

    def _go(self, side: int) -> None:
        self._barrier.wait(30)
        for _ in range(side * (self.turn % (2 * LATE_MOST + 1) - LATE_MOST)):  # below 0: the other side is late
            self._conn.execute("SELECT 1")

    def other(self, call: Callable[[], Any]) -> Any:
        self._go(-1)
        return call()

    def first(self, call: Callable[[], Any]) -> Any:
        """The side of a call without a password, which other() meets as it meets a check or a hash."""
        self._go(1)
        return call()

    def close(self) -> None:
        self._conn.close()


@pytest.fixture
def start(db: TempDb, hashes: Hashes, checks: Checks) -> Iterator[Start]:
    """The start of a race with a sign up or a login: conftest's auth checks with checks and hashes with hashes."""
    made = Start(db, hashes)
    checks.then = hashes.then
    yield made
    made.close()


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


def added(class_id: int, user_id: str) -> Added:
    with tx("E4") as t:
        return add_members(t, class_id, [Listed(1, user_id, "Asha Rao")], TEACHER)


@pytest.mark.parametrize("way", ["added", "accepted"])
def test_two_students_for_the_last_place_of_a_class(db, pool, two_classes, way):
    """Catches a count of the class's students that two requests of its teacher read before either has written (code
    review of part 1): the class's row is what makes them take turns."""
    class_id, teacher = two_classes[0], User("FAC001", "faculty")
    ids = [f"01FE24FULL{n:03d}" for n in range(CLASS_MAX - 1)]
    with tx("E4") as t:
        t.execute("INSERT INTO users (user_id, role, status) SELECT u, 'student', 'new' FROM unnest(%s::text[]) u", (ids,))
        t.execute("INSERT INTO class_members SELECT %s, u FROM unnest(%s::text[]) u", (class_id, ids))
    for turn in range(TIMES):
        users = [f"01FE24BCS{turn:03d}{letter}" for letter in "AB"]
        if way == "accepted":
            for user_id in users:
                make_person(user_id, status="waiting", password=PASSWORD)
            with tx("E4") as t:
                t.execute("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT u, u, 'signed_up', %s, "
                          "'10.0.0.9' FROM unnest(%s::text[]) u", (class_id, users))
        done = together(pool, *(partial(added, class_id, user_id) if way == "added"
                                else partial(accept, teacher, TEACHER, user_id, "Asha Rao") for user_id in users))
        won = one_of(done, Added if way == "added" else Account, (409, "a class has at most 500 students, and this would make 501"))
        with tx("E4") as t:
            last = t.execute("DELETE FROM class_members WHERE class_id = %s AND NOT user_id = ANY(%s) RETURNING user_id",
                             (class_id, ids)).fetchall()
        assert last == [(users[won],)], turn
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


def test_a_sign_up_beside_the_import_that_names_it(db, auth: Auth, start: Start, pool, two_classes):
    """Race 9 (R1): catches a student who is on the list and signed up, and yet waits for a teacher who has nothing to
    accept any more. Both write once the password is hashed, so each comes first in some of the turns."""
    accepted = 0

    def load(usn: str) -> int:
        with tx("E4") as t:
            done = add_members(t, two_classes[0], [Listed(2, usn, "Asha Rao")], TEACHER)
        nonlocal accepted
        accepted += len(done.accepted)
        return done.added

    for turn in range(TIMES):
        usn = f"01FE24BCS{turn:03d}"
        start.turn = turn
        done = together(pool, partial(sign_up, auth, usn, CODES[0], PASSWORD, "10.0.0.1"), partial(start.other, partial(load, usn)))
        assert isinstance(done[0], SignedUp) and done[1] == 1, (turn, done)
        status, _, hashed, _, classes = account_of(usn)
        assert (status, classes) == ("active", 1) and opens(PASSWORD, hashed), turn
    print(f"\nthe sign up came first in {accepted} of {TIMES} turns")
    assert 0 < accepted < TIMES
    assert_invariants()


# --- a sign up or a login beside whoever ends it --------------------------------------------------------------------

ADMIN, ADMIN_BY = User("ADM001", "administrator"), By("ADM001", "10.0.0.5")


def refused(result: Any) -> tuple[int, str] | None:
    return (result.status, result.error) if isinstance(result, ApiError) else None


def opened_by(given: Given) -> str | None:
    """Whose open personal code given's is."""
    with tx("E4") as t:
        row = t.execute("SELECT user_id FROM personal_codes WHERE code_hash = %s AND expires_at > clock_timestamp()",
                        (code_hash(given.code),)).fetchone()
    return None if row is None else row[0]


@pytest.mark.parametrize("end", ["a personal code", "a teacher"])
def test_a_sign_up_beside_whoever_gives_the_id_away(db, auth: Auth, start: Start, pool, two_classes, end):
    """Race 4: catches a stranger's password on an account whose personal code has just been handed over, and a student
    with the ID of a teacher whom an administrator has just made (R2)."""
    make_person("ADM001", "administrator", password=PASSWORD)
    first = 0
    for turn in range(TIMES):
        usn = f"01FE24BCS{turn:03d}"
        if end == "a personal code":
            make_person(usn, status="new")
            with tx("E4") as t:
                t.execute("INSERT INTO class_members VALUES (%s, %s)", (two_classes[0], usn))
            give, role, error = partial(make_code, ADMIN, ADMIN_BY, usn), "student", CODE_OPEN
        else:
            give, role, error = partial(make_staff, ADMIN_BY, usn, "Dr. Ten", "faculty"), "faculty", STAFF_ID
        start.turn = turn
        done = together(pool, partial(sign_up, auth, usn, CODES[0], PASSWORD, "10.0.0.1"), partial(start.other, give))
        assert isinstance(done[1], Given) and refused(done[0]) in (None, (409, error)), (turn, done)
        first += isinstance(done[0], SignedUp)
        assert account_of(usn)[:4] == ("new", role, None, 0), turn
        assert opened_by(done[1]) == usn, turn
    print(f"\nthe sign up came first in {first} of {TIMES} turns")
    assert 0 < first < TIMES
    assert_invariants()


@pytest.mark.parametrize("end", ["a block", "a new code"])
def test_a_login_beside_whoever_ends_the_account(db, auth: Auth, start: Start, pool, end):
    """Race 5: catches the login that was checked before the block and written after it, live for 12 hours."""
    make_person("ADM001", "administrator", password=PASSWORD)
    first = 0
    for turn in range(TIMES):
        usn = make_person(f"01FE24BCS{turn:03d}", password=PASSWORD)
        act = partial(block if end == "a block" else make_code, ADMIN, ADMIN_BY, usn)
        start.turn = turn
        done = together(pool, partial(auth.login, usn, PASSWORD, "10.0.0.1"), partial(start.other, act))
        assert isinstance(done[1], Account | Given) and refused(done[0]) in (None, (401, LOGIN_FAILED)), (turn, done)
        first += isinstance(done[0], Login)
        assert account_of(usn)[3] == 0, f"turn {turn}: a login session is left"
    print(f"\nthe login came first in {first} of {TIMES} turns")
    assert 0 < first < TIMES
    assert_invariants()


def test_a_block_beside_the_teacher_who_opens_the_sign_up(db, start: Start, pool):
    """D-384: catches a class code that opens for two hours after its teacher was blocked, because the request to open it
    was under way, and a deadlock between the class's row and the teacher's. Without retrying(), which would hide it."""
    make_person("ADM001", "administrator", password=PASSWORD)
    teacher = User(make_person("FAC001", "faculty", password=PASSWORD), "faculty")
    classes = [make_class("FAC001", name) for name in ("5A", "5B")]
    opened = 0
    for turn in range(TIMES):
        with tx("E4") as t:
            t.execute("UPDATE users SET status = 'active' WHERE user_id = 'FAC001'")
            if turn % 2:  # the sign up is open already and gets a new code
                t.execute("UPDATE classes SET signup_code = %s, signup_ends_at = clock_timestamp() + interval '1 hour' "
                          "WHERE class_id = %s", (CODES[0], classes[1]))
        start.turn = turn
        done = together(pool, partial(start.first, partial(open_the_signup, teacher, classes[1])),
                        partial(start.other, partial(block, ADMIN, ADMIN_BY, "FAC001")))
        assert isinstance(done[1], Account) and (isinstance(done[0], tuple) or refused(done[0]) == (401, LOGIN_REQUIRED)), (turn, done)
        opened += isinstance(done[0], tuple)
        with tx("E4") as t:
            left = t.execute("SELECT count(*) FROM classes WHERE signup_code IS NOT NULL").fetchone()
        assert left == (0,), f"turn {turn}: a blocked teacher's sign up is open"
    print(f"\nthe sign up opened first in {opened} of {TIMES} turns")
    assert 0 < opened < TIMES
    assert_invariants()


@pytest.mark.parametrize("act", [make_code, partial(rename, name="Mine Now")], ids=["a personal code", "a name"])
def test_a_teacher_who_waits_for_an_account_that_is_given_away(db, pool, two_classes, act):
    """Catches a check of whose student it is that is not asked again under the account's lock (security review of part
    1): the teacher takes the student out while an administrator makes the ID an administrator's, and the request that
    waited meanwhile gets the new administrator's personal code."""
    usn = make_person("ADM002", status="new", name="Asha Rao")
    with tx("E4") as t:
        t.execute("INSERT INTO class_members VALUES (%s, %s)", (two_classes[0], usn))
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SELECT 1 FROM users WHERE user_id = %s FOR UPDATE", (usn,))
        waits = pool.submit(act, User("FAC001", "faculty"), TEACHER, usn)
        wait_until_waiting(db, 1, [waits])
        conn.execute("DELETE FROM class_members WHERE user_id = %s", (usn,))
        conn.execute("UPDATE users SET role = 'administrator', name = 'The Dean' WHERE user_id = %s", (usn,))
    with pytest.raises(NotFound):
        waits.result(30)
    with tx("E4") as t:
        assert t.execute("SELECT name, (SELECT count(*) FROM personal_codes), (SELECT count(*) FROM account_events) FROM users "
                         "WHERE user_id = %s", (usn,)).fetchone() == ("The Dean", 0, 0)
    assert_invariants()


@pytest.mark.parametrize("act", [block, make_code])
def test_an_account_that_becomes_an_administrators_meanwhile_is_left_alone(db, pool, act):
    """The administrators' lock comes before every row's, so a request that learns only under the row's lock that it ends
    an administrator's access has not got it, and starts again."""
    make_person("ADM001", "administrator", password=PASSWORD)
    usn = make_person("ADM002", status="new")
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SELECT 1 FROM users WHERE user_id = %s FOR UPDATE", (usn,))
        waits = pool.submit(act, ADMIN, ADMIN_BY, usn)
        wait_until_waiting(db, 1, [waits])
        conn.execute("UPDATE users SET role = 'administrator', status = 'active', password_hash = %s WHERE user_id = %s",
                     (CHEAP_DUMMY.decode(), usn))
    with pytest.raises(ApiError) as said:
        waits.result(30)
    assert (said.value.status, said.value.error) == (409, "this account has just changed: look at it again")
    assert account_of(usn)[:2] == ("active", "administrator")
    assert_invariants()


@pytest.mark.parametrize("act", [block, make_code])
def test_two_administrators_who_end_each_others_access(db, pool, act):
    """Race 6: catches a server without an administrator: each sees the other one as the one who is left."""
    names = ("ADM001", "ADM002")
    for turn in range(TIMES):
        with tx("E4") as t:
            t.execute("DELETE FROM personal_codes")
            t.execute("INSERT INTO users (user_id, role, password_hash) SELECT u, 'administrator', %s FROM unnest(%s::text[]) u "
                      "ON CONFLICT (user_id) DO UPDATE SET status = 'active', password_hash = EXCLUDED.password_hash",
                      (CHEAP_DUMMY.decode(), list(names)))
        done = together(pool, *(partial(act, User(who, "administrator"), By(who, "10.0.0.5"), whom)
                                for who, whom in (names, names[::-1])))
        won = one_of(done, Account if act is block else Given, (409, LAST_ADMINISTRATOR))
        assert account_of(names[won])[0] == "active", turn
    assert_invariants()


def test_two_people_with_the_setup_code(db, auth: Auth, pool):
    """Race 3: catches two administrators from one code, of whom the second is whoever read the window too."""
    for turn in range(TIMES):
        setup = Setup("ABCDEFGH2345")
        with tx("E4") as t:
            t.execute("UPDATE users SET status = 'new', password_hash = NULL")
        users = [f"ADM{turn:03d}{letter}" for letter in "AB"]
        done = together(pool, *(partial(setup.set_up, auth, "ABCDEFGH2345", user_id, "Asha Rao", PASSWORD, "10.0.0.1")
                                for user_id in users))
        won = one_of(done, Login, (409, DONE))
        with tx("E4") as t:
            rows = t.execute("SELECT user_id FROM users WHERE role = 'administrator' AND status = 'active'").fetchall()
            t.execute("DELETE FROM login_sessions")
        assert rows == [(users[won],)] and not setup.needed, turn
    assert_invariants()
