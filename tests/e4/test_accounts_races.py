"""Accounts changed by two people at once (E4-10, docs/plans/E4-10.md section 7), on real PostgreSQL: threads with
connections of their own. Each race ends with the invariants."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.types import SubmitRequest
from app.e2_scheduling.service import insert_job
from app.e4_monitoring.accounts import By, lock_accounts
from app.e4_monitoring.classes import add_members
from app.e4_monitoring.classlist import Listed
from tests.e4.support import CHEAP_DUMMY, make_person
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
