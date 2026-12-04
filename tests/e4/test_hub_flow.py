"""The hub with the engines' real publishers (slice E4-4): a submit under E2's lock never waits for the hub, and an
event leaves only after its transaction commits, with the allow-listed fields only (the owner's focus 1 and 5 of
2026-12-03). E2's and transition()'s events reach the hub through the stub E4 port, as C-1's real port will send them."""
from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from typing import Any

import pytest

from app.common.db import tx
from app.common.types import SubmitRequest, User
from app.e4_monitoring.state import transition
from tests.e4.conftest import RealE2
from tests.e4.sockets import Driver, Page
from tests.e4.support import session_for
from tests.helpers import TempDb, make_job, spooled

STUDENT_JOB = {"topic", "seq", "sent_at", "type", "job_id", "state", "verdict", "sitting_id", "rejudge_of", "at"}


class Abort(Exception):
    pass


def owner_of(job_id: int) -> str:
    with tx("E4") as t:
        row = t.execute("SELECT user_id FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None
    return row[0]


def watching(driver: Driver, db: TempDb, user_id: str) -> Page:
    """A page of user_id, the hub put behind E4's port so the engines' events reach it."""
    db.stubs.e4.hub = driver.hub
    page = driver.connect()
    page.auth(session_for(user_id))
    return page


def test_a_submit_under_e2s_lock_returns_while_the_loop_and_the_socket_are_held(
        live: Callable[..., Driver], db: TempDb, seeded_e2: RealE2):
    """Focus 1. Catches a publish() that waits for the event loop or a socket: E2 publishes its submit event under its
    lock, so a held loop would hold every submit. The submit, on a thread of its own, must end within 5 s while the
    loop is held and the page is not reading (the code review's T1: the loop's hold ends by itself after 60 s), and
    the event arrives once both are free."""
    driver = live()
    student = User("01FE24BCS901", "student")
    page = watching(driver, db, student.user_id)
    spool = spooled(seeded_e2.config.data_dir, b"print(1)\n")
    results: list[Any] = []
    submit = threading.Thread(target=lambda: results.append(seeded_e2.service.submit(
        student, SubmitRequest("code_run", source_name="main.py"), spool)), name="submit")
    page.hold()
    release = driver.hold_loop()
    try:
        submit.start()
        submit.join(5)
        waited = submit.is_alive()
    finally:
        release.set()
        page.release()
        submit.join(30)
    assert not waited, "the submit waited for the held loop or socket"
    event = page.receive()
    assert event is not None and event.keys() == STUDENT_JOB
    assert (event["job_id"], event["state"], event["seq"]) == (results[0].job_id, "queued", 1)


def test_an_event_leaves_only_after_commit(live: Callable[..., Driver], db: TempDb):
    """Focus 5. Catches an event pushed for a move that was rolled back, by the whole transaction or by its savepoint,
    or pushed before COMMIT: nothing arrives before the marker published after them, and the committed move arrives
    once committed."""
    driver = live()
    job = make_job("queued")
    user_id = owner_of(job)
    page = watching(driver, db, user_id)
    with pytest.raises(Abort):
        with tx("E2") as t:
            transition(t, job, "admitted", "E2", "admitted, then rolled back")
            raise Abort
    with tx("E2") as t:
        with contextlib.suppress(Abort), t.savepoint():
            transition(t, job, "admitted", "E2", "admitted in a savepoint rolled back")
            raise Abort
    driver.hub.publish({"type": "job_state", "job_id": 0, "user_id": user_id, "state": "marker", "at": None})
    marker = page.receive()
    assert marker is not None and (marker["job_id"], marker["seq"]) == (0, 1)
    with tx("E2") as t:
        transition(t, job, "admitted", "E2", "admitted and committed")
        driver.settle()
        assert page.waiting() == []
    event = page.receive()
    assert event is not None and (event["job_id"], event["state"], event["seq"]) == (job, "admitted", 2)
    driver.settle()
    assert page.waiting() == []


def test_publish_inside_a_transaction_raises(live: Callable[..., Driver]):
    """Invariant 3. Catches a hub that takes an event inside an open transaction, which a rollback would leave
    pushed."""
    driver = live()
    with tx("E4"):
        with pytest.raises(RuntimeError, match="inside an open transaction"):
            driver.hub.publish({"type": "alert", "kind": "test", "job_id": 1})


def test_the_verdict_reaches_the_page_and_the_reason_and_user_id_do_not(live: Callable[..., Driver], db: TempDb):
    """Focus 5 and owner decision h. Catches the end event's verdict lost on its way to the page, and the move's
    reason (which may name a case) or the user_id reaching a student."""
    driver = live()
    job = make_job("running")
    page = watching(driver, db, owner_of(job))
    with tx("E1") as t:
        transition(t, job, "completed", "E1", "Wrong Answer on case 3: expected 7", {"verdict": "Wrong Answer 3/10"})
    event = page.receive()
    assert event is not None and event.keys() == STUDENT_JOB
    assert (event["state"], event["verdict"]) == ("completed", "Wrong Answer 3/10")
