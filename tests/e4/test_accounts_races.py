"""Accounts changed by two people at once (E4-10, docs/plans/E4-10.md section 7), on real PostgreSQL: threads with
connections of their own. Each race ends with the invariants."""
from __future__ import annotations

from typing import cast

import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.types import SubmitRequest
from app.e2_scheduling.service import insert_job
from app.e4_monitoring.accounts import lock_accounts
from tests.e4.support import make_person
from tests.helpers import TempDb, assert_invariants

PASSWORD = "a long password"  # noqa: S105 (a test account's)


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
