"""Slice E2-8, step 3 (docs/plans/E2-8.md sections 2, 3 and 7): a sitting's life on real PostgreSQL: join() and start(), who
may and from where, the login it is bound to, its end, and the flags of its page.

Exam 7 (problem 12, open to all) and practice evaluation 8 (problem 13, one hour) are db/demo.sql's. Nothing here waits for a
deadline: time_passes() moves an evaluation's rows into the past.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.errors import ApiError
from app.common.types import Sitting, SubmitRequest, User
from app.e2_scheduling import E2Service
from app.e2_scheduling.evaluations import NewEvaluation, create, publish
from app.e4_monitoring.accounts import By, block, make_code, unblock
from tests.helpers import (TempDb, advance, assert_invariants, job_state, logged, login_of, make_evaluation, make_user,
                           school_class, time_passes, wait_until_waiting)

Spool = Callable[[bytes], Path]
TEACHER, ADMINISTRATOR = "FAC001", User("ADM001", "administrator")  # db/demo.sql's
EXAM, PRACTICE = 7, 8
PC = "10.0.0.5"
NO_FLAGS = {"tab": 0, "blur": 0, "paste": 0}
NOT_FOUND = (404, "not found")
NOT_YET = (409, "this evaluation has not opened yet")
IS_OVER = (409, "this evaluation is over")
OTHER_DEVICE = (409, "this sitting is open on another device: ask your teacher to move it")
NOT_YOUR_CLASS = (403, "this evaluation is for other classes: ask your teacher to add you")
NOT_FROM_HERE = (403, "this evaluation can only be taken from the computers of its lab")
OTHER_EXAM = (409, "you are in another lab evaluation")
HAS_ENDED = (409, "your sitting of this evaluation has ended")


@pytest.fixture(autouse=True)
def _exam_7_is_published(seeded: TempDb) -> None:
    publish(EXAM, TEACHER)


def student() -> User:
    return User(make_user("student"), "student")


def joined(e2: E2Service, evaluation: int = EXAM) -> tuple[User, Sitting, str]:
    """A new student, the sitting they joined, and the hash of the login it is bound to."""
    user = student()
    login = login_of(user.user_id)
    return user, e2.join(user, evaluation, login, PC), login


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def history(sitting_id: int) -> list[tuple[str, str | None, dict[str, Any]]]:
    return [(kind, actor, detail) for kind, actor, detail in rows(
        "SELECT kind, actor_id, detail FROM evaluation_events WHERE sitting_id = %s ORDER BY event_id", sitting_id)]


def refused(call: Callable[[], object]) -> tuple[int, str]:
    with pytest.raises(ApiError) as caught:
        call()
    return caught.value.status, caught.value.error


def same(one: Sitting, other: Sitting) -> bool:
    """The same answer, given at another moment."""
    return replace(one, server_now=other.server_now) == other


def pushed(db: TempDb) -> list[tuple[str, int, str]]:
    """What the pages were told of sittings: whom, which sitting, what."""
    return [(event["user_id"], event["sitting_id"], event["kind"]) for event in db.stubs.hub.events
            if event["type"] == "sitting"]


def sockets_closed(db: TempDb) -> list[Any]:
    return [args[0] for name, args in db.stubs.e4.calls if name == "sittings_ended"]


# ---- join() and start() -------------------------------------------------------------------------------------------------

def test_a_join_gives_a_sitting_until_the_exam_ends_and_a_repeat_gives_the_same(e2: E2Service, seeded: TempDb,
                                                                                json_log: Path):
    """Sections 11 and 19. Catches a deadline of its own, a login or an address that is not kept, a join without its event or
    its push, and a page that is reloaded and gets a 409, a second event or a second push for it."""
    user, sitting, login = joined(e2)
    [(closes_at,)] = rows("SELECT closes_at FROM lab_sessions WHERE lab_session_id = %s", EXAM)
    assert (sitting.lab_session_id, sitting.kind, sitting.deadline, sitting.ended_at) == (EXAM, "exam", closes_at, None)
    assert abs((sitting.server_now - datetime.now(UTC)).total_seconds()) < 60
    assert rows("SELECT user_id, kind, bound_token_hash, host(client_ip), ended_at FROM sittings WHERE sitting_id = %s",
                sitting.sitting_id) == [(user.user_id, "exam", login, PC, None)]
    assert same(e2.join(user, EXAM, login, PC), sitting)
    assert history(sitting.sitting_id) == [("join", user.user_id, {})]
    assert pushed(seeded) == [(user.user_id, sitting.sitting_id, "join")]
    [line] = logged(json_log, "sitting_joined")
    assert (line["user_id"], line["lab_session_id"], line["sitting_id"]) == (user.user_id, EXAM, sitting.sitting_id)
    assert login not in json_log.read_text(encoding="utf-8")
    assert_invariants()


def test_a_practice_sitting_lasts_its_duration_and_another_one_may_follow(e2: E2Service, seeded: TempDb):
    """Section 14: as often as the student likes, one at a time, also past the window's end. Catches a deadline at the
    window's end, a second sitting beside an open one, and a practice sitting bound to a login or an address."""
    user = student()
    first = e2.start(user, PRACTICE)
    assert same(e2.start(user, PRACTICE), first)
    assert rows("SELECT deadline - started_at, bound_token_hash, client_ip FROM sittings") == [
        (timedelta(hours=1), None, None)]
    e2.end_sitting(first.sitting_id, user.user_id)
    second = e2.start(user, PRACTICE)
    assert second.sitting_id > first.sitting_id and second.kind == "practice" and second.ended_at is None
    assert history(first.sitting_id) == [("start", user.user_id, {}), ("end", user.user_id, {"reason": "student"})]
    assert [kind for _, _, kind in pushed(seeded)] == ["start", "end", "start"]
    closing = make_evaluation("practice", closes_s=60, duration_s=3600)
    late = e2.start(student(), closing)
    assert late.deadline > late.server_now + timedelta(minutes=59)
    assert_invariants()


def test_who_may_not_join_hears_why_and_nothing_is_written(e2: E2Service, seeded: TempDb):
    """Sections 11, 17 and 19. Catches a draft told apart from an exam that has not opened yet, a practice evaluation joined
    as an exam or the other way round, a teacher in a sitting, and a refusal that leaves a sitting, an event or a push."""
    now = datetime.now(UTC)
    draft = create(TEACHER, NewEvaluation("exam", "Draft", now, now + timedelta(hours=1), ((12, 1),), ("c",),
                                          open_to_all=True))
    cancelled = make_evaluation(opens_s=-60)
    with tx("E2") as t:
        t.execute("UPDATE lab_sessions SET status = 'cancelled' WHERE lab_session_id = %s", (cancelled,))
    mine = student()
    login = login_of(mine.user_id)

    def joins(evaluation: int, user: User = mine) -> tuple[int, str]:
        return refused(partial(e2.join, user, evaluation, login, PC))

    def starts(evaluation: int, user: User = mine) -> tuple[int, str]:
        return refused(partial(e2.start, user, evaluation))

    only_students = (403, "only students take an evaluation")
    assert joins(999999) == joins(PRACTICE) == starts(999999) == starts(EXAM) == NOT_FOUND
    assert joins(EXAM, User(TEACHER, "faculty")) == starts(PRACTICE, ADMINISTRATOR) == only_students
    assert joins(draft) == joins(make_evaluation(opens_s=3600, closes_s=7200)) == NOT_YET
    assert starts(make_evaluation("practice", opens_s=3600, closes_s=7200, duration_s=300)) == NOT_YET
    assert joins(make_evaluation(opens_s=-7200, closes_s=-1)) == IS_OVER
    assert starts(make_evaluation("practice", opens_s=-7200, closes_s=-1, duration_s=300)) == IS_OVER
    assert joins(cancelled) == (409, "this evaluation was cancelled")
    assert rows("SELECT count(*) FROM sittings") == [(0,)]
    assert rows("SELECT count(*) FROM evaluation_events WHERE sitting_id IS NOT NULL") == [(0,)]
    assert pushed(seeded) == []


def test_nobody_joins_once_the_cases_are_out_whatever_the_clock_says(e2: E2Service, seeded: TempDb):
    """The PC's clock goes back behind the end of an exam whose hidden cases are out. Catches a student who writes beside
    cases that everybody can read, in a sitting that nothing closes any more, and an answer that it has not opened yet."""
    exam = make_evaluation(owner=TEACHER)
    user, sitting, _ = joined(e2, exam)
    e2.end_sitting(sitting.sitting_id, user.user_id)
    time_passes(seeded, exam, 3900)
    e2.release_evaluation(exam, None, True, TEACHER, uuid4())
    time_passes(seeded, exam, -1800)
    assert rows("SELECT clock_timestamp() BETWEEN opens_at AND closes_at FROM lab_sessions WHERE lab_session_id = %s",
                exam) == [(True,)]
    late = student()
    assert refused(partial(e2.join, late, exam, login_of(late.user_id), PC)) == IS_OVER
    assert rows("SELECT count(*) FROM sittings WHERE lab_session_id = %s", exam) == [(1,)]
    assert_invariants()


def test_who_is_in_the_class_at_that_moment_may_join(e2: E2Service, seeded: TempDb):
    """Question 3: nobody is copied. Catches EV004 without class_members (the planted bug) and a list made when the exam was
    published: who was added or accepted after it is in, who was taken out is not, who is in two of its classes sits once, and
    who is taken out while writing goes on writing."""
    early, added, taken_out, in_both, practising, outsider = (student() for _ in range(6))
    first = school_class(TEACHER, early.user_id, taken_out.user_id, in_both.user_id, practising.user_id)
    second = school_class(TEACHER, in_both.user_id)
    exam = make_evaluation(owner=TEACHER, classes=(first, second))

    def leaves(user: User) -> None:
        with tx("E4") as t:
            t.execute("DELETE FROM class_members WHERE user_id = %s", (user.user_id,))

    def enters(user: User) -> Sitting:
        return e2.join(user, exam, login_of(user.user_id), PC)

    with tx("E4") as t:
        t.execute("INSERT INTO class_members (class_id, user_id) VALUES (%s, %s)", (second, added.user_id))
    leaves(taken_out)
    sitting = enters(early)
    assert enters(added).lab_session_id == enters(in_both).lab_session_id == exam
    assert refused(partial(enters, taken_out)) == refused(partial(enters, outsider)) == NOT_YOUR_CLASS
    assert rows("SELECT count(*) FROM sittings WHERE user_id = %s", in_both.user_id) == [(1,)]
    leaves(early)
    [(login,)] = rows("SELECT bound_token_hash FROM sittings WHERE sitting_id = %s", sitting.sitting_id)
    assert same(e2.join(early, exam, login, PC), sitting)
    practice = make_evaluation("practice", owner=TEACHER, classes=(first,), duration_s=300)
    assert e2.start(practising, practice).lab_session_id == practice
    assert refused(partial(e2.start, outsider, practice)) == NOT_YOUR_CLASS


def test_an_exam_ends_an_open_practice_sitting_and_nothing_ends_an_exam(e2: E2Service, seeded: TempDb):
    """Section 11: one open sitting a student. Catches a practice sitting that keeps a student out of the exam, one that
    starts beside the exam, and the end of an exam because the student pressed Join at another one."""
    user = student()
    login = login_of(user.user_id)
    practice = e2.start(user, PRACTICE)
    assert refused(partial(e2.start, user, make_evaluation("practice", duration_s=300))) == (
        409, "end your other practice evaluation first")
    exam = e2.join(user, EXAM, login, PC)
    assert rows("SELECT end_reason, ended_at <= clock_timestamp() FROM sittings WHERE sitting_id = %s",
                practice.sitting_id) == [("replaced", True)]
    assert history(practice.sitting_id)[1:] == [("end", user.user_id, {"reason": "replaced"})]
    assert pushed(seeded)[1:] == [(user.user_id, practice.sitting_id, "end"), (user.user_id, exam.sitting_id, "join")]
    assert sockets_closed(seeded) == []  # a practice sitting has no lockdown to end
    assert refused(partial(e2.start, user, PRACTICE)) == OTHER_EXAM
    assert refused(partial(e2.join, user, make_evaluation(), login, PC)) == OTHER_EXAM
    assert rows("SELECT sitting_id FROM sittings WHERE ended_at IS NULL") == [(exam.sitting_id,)]
    assert_invariants()


def test_a_sitting_whose_time_is_up_keeps_nobody_out_of_the_next_one(e2: E2Service, seeded: TempDb):
    """Section 11: whoever needs the student's open sitting closes one that is past its deadline, as of that deadline.
    Catches a student who cannot enter the 11 o'clock exam because nobody has closed the 9 o'clock one yet."""
    user, first, login = joined(e2)
    time_passes(seeded, EXAM, 6 * 3600)
    assert refused(partial(e2.join, user, EXAM, login, PC)) == HAS_ENDED
    seeded.stubs.hub.events.clear()
    second = e2.join(user, make_evaluation(), login, PC)
    assert rows("SELECT end_reason, ended_at = deadline FROM sittings WHERE sitting_id = %s", first.sitting_id) == [
        ("deadline", True)]
    assert history(first.sitting_id)[1:] == [("end", None, {"reason": "deadline"})]
    assert pushed(seeded) == [(user.user_id, first.sitting_id, "end"), (user.user_id, second.sitting_id, "join")]
    assert sockets_closed(seeded) == [[user.user_id]]
    e2.end_sitting(second.sitting_id, user.user_id)
    practice = e2.start(user, PRACTICE)
    time_passes(seeded, PRACTICE, 3601)
    assert e2.start(user, PRACTICE).sitting_id > practice.sitting_id
    assert_invariants()


def test_who_has_ended_an_exam_does_not_come_back_by_joining(e2: E2Service, seeded: TempDb):
    """Section 11: only the teacher reopens it. Catches the unique key of an exam's sittings as a 500."""
    user, sitting, login = joined(e2)
    e2.end_sitting(sitting.sitting_id, user.user_id)
    assert refused(partial(e2.join, user, EXAM, login, PC)) == HAS_ENDED


@pytest.mark.parametrize(("address", "stored", "inside"), [
    ("10.1.2.3", "10.1.2.3", True), ("::ffff:10.1.2.3", "10.1.2.3", True), ("::ffff:10.1.2.3%eth0", "10.1.2.3", True),
    ("10.2.0.1", "10.2.0.1", False), ("::ffff:10.2.0.1", "10.2.0.1", False), ("fe80::1%12", "fe80::1", False),
    ("unknown", None, False), ("", None, False)])
def test_an_exam_with_a_range_is_joined_from_inside_it_only(e2: E2Service, seeded: TempDb, address: str, stored: str | None,
                                                            inside: bool):
    """Section 19. Catches an address with its zone or an IPv4 address inside an IPv6 one that is taken for another network
    or fails as a 500, and one that is no address let in. Without a range everybody gets in, and the address is kept."""
    user = student()
    login = login_of(user.user_id)
    ranged = make_evaluation(ip_range="10.1.0.0/16")
    if inside:
        sitting = e2.join(user, ranged, login, address)
        assert rows("SELECT host(client_ip) FROM sittings") == [(stored,)]
        assert refused(partial(e2.join, user, ranged, login, "10.2.0.1")) == NOT_FROM_HERE  # each request is asked
        e2.end_sitting(sitting.sitting_id, user.user_id)
    else:
        assert refused(partial(e2.join, user, ranged, login, address)) == NOT_FROM_HERE
    free = e2.join(user, EXAM, login, address)
    assert rows("SELECT host(client_ip) FROM sittings WHERE sitting_id = %s", free.sitting_id) == [(stored,)]


# ---- two at once: the rows that step 9 races 100 times ---------------------------------------------------------------------

@pytest.mark.parametrize("same_login", [True, False])
def test_a_second_join_waits_for_the_first_and_then_sees_it(e2: E2Service, seeded: TempDb, same_login: bool, json_log: Path):
    """Question 6: a double click, or two PCs. The first join has written its sitting and not committed yet. Catches the
    unique key (23505) as a 500, and a second login that gets the sitting of the first."""
    user = student()
    first, second = login_of(user.user_id), login_of(user.user_id)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(seeded.owner_url) as conn:
        row = conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id, bound_token_hash) "
                           "VALUES (%s, 'exam', %s, %s) RETURNING sitting_id", (EXAM, user.user_id, first)).fetchone()
        assert row is not None
        future = pool.submit(e2.join, user, EXAM, first if same_login else second, PC)
        wait_until_waiting(seeded, 1, [future])
        conn.commit()
        outcome = future.exception(30) or future.result()
    if same_login:
        assert isinstance(outcome, Sitting) and outcome.sitting_id == row[0]
    else:
        assert isinstance(outcome, ApiError) and (outcome.status, outcome.error) == OTHER_DEVICE
    assert rows("SELECT count(*) FROM sittings") == [(1,)]
    assert logged(json_log, "tx_retry") == []


@pytest.mark.parametrize(("control", "says"), [
    ("closes_at = clock_timestamp()", IS_OVER), ("status = 'cancelled'", (409, "this evaluation was cancelled")),
    ("opens_at = opens_at + interval '2 hours', closes_at = closes_at + interval '2 hours'", NOT_YET)],
    ids=["end now", "cancel", "another window"])
def test_a_control_that_comes_first_is_seen_by_the_join(e2: E2Service, seeded: TempDb, control: str, says: tuple[int, str]):
    """Question 6. Catches a join that reads the evaluation without waiting for the control that has its row: a sitting
    would be open in an exam that has ended."""
    user = student()
    login = login_of(user.user_id)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(seeded.owner_url) as conn:
        conn.execute(f"UPDATE lab_sessions SET {control} WHERE lab_session_id = %s".encode(), (EXAM,))  # noqa: S608
        future = pool.submit(e2.join, user, EXAM, login, PC)
        wait_until_waiting(seeded, 1, [future])
        conn.commit()
        outcome = future.exception(30)
    assert isinstance(outcome, ApiError) and (outcome.status, outcome.error) == says
    assert rows("SELECT count(*) FROM sittings") == [(0,)]


# ---- the end --------------------------------------------------------------------------------------------------------------

def test_a_sitting_ends_once_whoever_ends_it(e2: E2Service, seeded: TempDb, json_log: Path):
    """Sections 11 and 13. Catches a second event or push for a second press, a later caller who overwrites the reason, a
    student whose page is not told, and a page that keeps its socket to an exam that is over."""
    user, sitting, _ = joined(e2)
    ended = e2.end_sitting(sitting.sitting_id, user.user_id)
    assert ended.ended_at is not None and sitting.server_now <= ended.ended_at <= ended.server_now
    assert replace(ended, ended_at=None, server_now=sitting.server_now) == sitting
    assert same(e2.end_sitting(sitting.sitting_id, user.user_id), ended)
    assert same(e2.end_sitting(sitting.sitting_id, TEACHER), ended)
    assert rows("SELECT end_reason FROM sittings") == [("student",)]
    assert history(sitting.sitting_id)[1:] == [("end", user.user_id, {"reason": "student"})]
    other, theirs, _ = joined(e2)
    e2.end_sitting(theirs.sitting_id, TEACHER)
    assert history(theirs.sitting_id)[1:] == [("end", TEACHER, {"reason": "faculty"})]
    assert [entry for entry in pushed(seeded) if entry[2] == "end"] == [
        (user.user_id, sitting.sitting_id, "end"), (other.user_id, theirs.sitting_id, "end")]
    assert sockets_closed(seeded) == [[user.user_id], [other.user_id]]
    assert [(line["sitting_id"], line["reason"], line["by"]) for line in logged(json_log, "sitting_ended")] == [
        (sitting.sitting_id, "student", user.user_id), (theirs.sitting_id, "faculty", TEACHER)]
    assert refused(partial(e2.end_sitting, 999999, TEACHER)) == NOT_FOUND
    assert_invariants()


def test_a_sitting_that_ended_by_itself_says_so(e2: E2Service, seeded: TempDb):
    """Section 16: a student who presses End after the time ran out ended nothing. Catches an end after the deadline, which
    sittings_end_ck would refuse as a 500, and the student named for it."""
    user, sitting, _ = joined(e2)
    time_passes(seeded, EXAM, 6 * 3600)
    ended = e2.end_sitting(sitting.sitting_id, user.user_id)
    assert ended.ended_at == ended.deadline
    assert history(sitting.sitting_id)[1:] == [("end", None, {"reason": "deadline"})]


def test_a_clock_that_was_set_back_does_not_keep_a_sitting_open(e2: E2Service, seeded: TempDb):
    """Section 16: ended_at never comes before started_at, which sittings_end_ck would refuse."""
    user, sitting, _ = joined(e2)
    time_passes(seeded, EXAM, -600)  # as the database sees it once its clock went back ten minutes
    e2.end_sitting(sitting.sitting_id, user.user_id)
    assert rows("SELECT ended_at = started_at FROM sittings") == [(True,)]


# ---- the login a sitting is bound to ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["block", "personal code"])
def test_a_block_or_a_personal_code_ends_the_logins_and_not_the_sitting(e2: E2Service, seeded: TempDb, spool: Spool, how: str):
    """Question 5. Catches a sitting that ends with its login, jobs that are taken away with it, and a student who cannot go
    on afterwards without a move by the teacher."""
    writing, waiting = joined(e2), joined(e2)
    jobs = [e2.submit(user, SubmitRequest(kind, problem_id=12, source_name="a.py", sitting_id=sitting.sitting_id),
                      spool(b"print(1)\n")).job_id
            for (user, sitting, _), kind in ((writing, "code_eval"), (waiting, "code_run"))]
    by = By("ADM001", "127.0.0.1")
    for user, sitting, old in (writing, waiting):
        if how == "block":
            block(ADMINISTRATOR, by, user.user_id)
            unblock(ADMINISTRATOR, by, user.user_id)
        else:
            make_code(ADMINISTRATOR, by, user.user_id)
        assert rows("SELECT count(*) FROM login_sessions WHERE token_hash = %s", old) == [(0,)]
        new = login_of(user.user_id)
        assert e2.bind(sitting.sitting_id, new)
        assert same(e2.join(user, EXAM, new, "10.0.0.9"), sitting)
        assert history(sitting.sitting_id)[1:] == [("bind", user.user_id, {})]
    assert [job_state(job_id) for job_id in jobs] == ["queued", "queued"]
    advance(jobs[0], "released")  # judged like any other
    assert_invariants(settled=True)


def test_only_a_login_that_is_gone_gives_its_place_to_another(e2: E2Service, seeded: TempDb, json_log: Path):
    """Section 19. Catches a second PC that takes the sitting while the first still has it, a student locked out for good once
    the bound login has expired or a move has cleared it, an event for each request of the page, and a login in the log."""
    user, sitting, first = joined(e2)
    second, third, fourth = (login_of(user.user_id) for _ in range(3))
    bound = partial(rows, "SELECT bound_token_hash FROM sittings")
    assert e2.bind(sitting.sitting_id, first) and not e2.bind(sitting.sitting_id, second)
    assert refused(partial(e2.join, user, EXAM, second, PC)) == OTHER_DEVICE
    assert bound() == [(first,)] and history(sitting.sitting_id)[1:] == []
    with tx("E4") as t:  # expired, and its row not yet deleted
        t.execute("UPDATE login_sessions SET expires_at = clock_timestamp() WHERE token_hash = %s", (first,))
    assert e2.bind(sitting.sitting_id, second) and e2.bind(sitting.sitting_id, second)
    assert bound() == [(second,)] and history(sitting.sitting_id)[1:] == [("bind", user.user_id, {})]
    with tx("E2") as t:  # as a move leaves it
        t.execute("UPDATE sittings SET bound_token_hash = NULL")
    assert same(e2.join(user, EXAM, third, "10.0.0.9"), sitting)  # the page that joins again binds it too
    assert rows("SELECT bound_token_hash, host(client_ip) FROM sittings") == [(third, "10.0.0.9")]
    assert not e2.bind(sitting.sitting_id, fourth)
    assert len(history(sitting.sitting_id)) == 3
    assert [line["sitting_id"] for line in logged(json_log, "sitting_bound")] == [sitting.sitting_id] * 2
    assert not any(login in json_log.read_text(encoding="utf-8") for login in (first, second, third, fourth))


def test_a_sitting_that_has_ended_binds_nobody_and_a_practice_sitting_needs_no_login(e2: E2Service, seeded: TempDb):
    """Catches a login bound to an exam that is over, by which the cap of ten logins would spare it, and the refusal of
    sittings_exam_only_ck as a 500."""
    user, sitting, login = joined(e2)
    time_passes(seeded, EXAM, 6 * 3600)
    assert not e2.bind(sitting.sitting_id, login)
    e2.end_sitting(sitting.sitting_id, user.user_id)
    assert not e2.bind(sitting.sitting_id, login) and not e2.bind(sitting.sitting_id, login_of(user.user_id))
    practice = e2.start(user, PRACTICE)
    assert e2.bind(practice.sitting_id, login)
    assert rows("SELECT bound_token_hash FROM sittings WHERE sitting_id = %s", practice.sitting_id) == [(None,)]
    assert refused(partial(e2.bind, 999999, login)) == NOT_FOUND


# ---- flags ----------------------------------------------------------------------------------------------------------------

def test_flags_are_kept_once_in_30_seconds_and_200_times(e2: E2Service, seeded: TempDb):
    """Sections 13 and 21. Catches flags without their rate or their cap, a page that fills the 200 with nothing, flags of a
    sitting that is over, and a clock that was set back and then refuses them for an hour."""
    _, sitting, _ = joined(e2)
    flags = partial(e2.record_flags, sitting.sitting_id)
    assert not flags(NO_FLAGS)
    assert flags({"tab": 1, "blur": 1000, "paste": 0}) and not flags({"tab": 2, "blur": 0, "paste": 0})
    time_passes(seeded, EXAM, 29)
    assert not flags({"tab": 2, "blur": 0, "paste": 0})
    time_passes(seeded, EXAM, 1)
    assert flags({"tab": 2, "blur": 0, "paste": 3})
    time_passes(seeded, EXAM, -3600)
    assert flags({"tab": 3, "blur": 0, "paste": 0})
    user = rows("SELECT user_id FROM sittings")[0][0]
    assert history(sitting.sitting_id)[1:] == [
        ("flags", user, {"tab": 1, "blur": 1000, "paste": 0}), ("flags", user, {"tab": 2, "blur": 0, "paste": 3}),
        ("flags", user, {"tab": 3, "blur": 0, "paste": 0})]
    time_passes(seeded, EXAM, 3600)
    with psycopg.connect(seeded.owner_url, autocommit=True) as conn:
        conn.execute("INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail, at) SELECT %s, %s, %s, "
                     "'flags', '{\"tab\": 1, \"blur\": 0, \"paste\": 0}', clock_timestamp() - interval '1 hour' "
                     "FROM generate_series(1, 196)", (EXAM, sitting.sitting_id, user))
    time_passes(seeded, EXAM, 31)
    assert flags({"tab": 1, "blur": 0, "paste": 0})  # the 200th
    time_passes(seeded, EXAM, 31)
    assert not flags({"tab": 1, "blur": 0, "paste": 0})
    _, theirs, _ = joined(e2)
    time_passes(seeded, EXAM, 6 * 3600)
    assert not e2.record_flags(theirs.sitting_id, {"tab": 1, "blur": 0, "paste": 0})
    assert refused(partial(e2.record_flags, 999999, {"tab": 1, "blur": 0, "paste": 0})) == NOT_FOUND
    practice = e2.start(student(), PRACTICE)
    assert not e2.record_flags(practice.sitting_id, {"tab": 1, "blur": 0, "paste": 0})


@pytest.mark.parametrize("counts", [
    {}, {"tab": 1, "blur": 1}, {"tab": 1, "blur": 1, "paste": 1, "copy": 1}, {"tab": -1, "blur": 1, "paste": 1},
    {"tab": 1001, "blur": 1, "paste": 1}, {"tab": 1.5, "blur": 1, "paste": 1}, {"tab": "1", "blur": 1, "paste": 1},
    {"tab": True, "blur": 1, "paste": 1}, {"tab": None, "blur": 1, "paste": 1}])
def test_flags_that_are_no_three_counts_are_a_400_without_a_query(e2: E2Service, monkeypatch: pytest.MonkeyPatch,
                                                                 counts: dict[str, Any]):
    """The hostile input budget (D-156): the counts are judged before any lock, not by the table's CHECK as a 500."""
    def no_tx(*_args: object) -> Any:
        raise AssertionError("a transaction was opened")

    monkeypatch.setattr("app.e2_scheduling.sittings.tx", no_tx)
    assert refused(partial(e2.record_flags, 1, counts))[0] == 400


def test_the_200th_flags_cost_as_many_statements_as_the_first(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget (D-156): every page of an exam sends flags, so one call is a fixed number of statements: the
    sitting's lock, one count of its flags, one row."""
    _, sitting, _ = joined(e2)
    asked: list[str] = []
    real = Tx.execute

    def counted(t: Tx, query: Any, params: Any = None) -> Any:
        asked.append(str(query))
        return real(t, query, params)

    monkeypatch.setattr(Tx, "execute", counted)
    costs = []
    for _ in range(3):
        asked.clear()
        assert e2.record_flags(sitting.sitting_id, {"tab": 1, "blur": 0, "paste": 0})
        costs.append(len(asked))
        time_passes(seeded, EXAM, 31)
    assert costs == [3, 3, 3]


def test_nothing_of_a_sitting_runs_inside_a_transaction(e2: E2Service, seeded: TempDb):
    """Invariant 3: each call is one transaction of its own and pushes after its COMMIT."""
    user, sitting, login = joined(e2)
    for call in (partial(e2.join, user, EXAM, login, PC), partial(e2.start, user, PRACTICE),
                 partial(e2.end_sitting, sitting.sitting_id, user.user_id), partial(e2.bind, sitting.sitting_id, login),
                 partial(e2.record_flags, sitting.sitting_id, NO_FLAGS)):
        with pytest.raises(RuntimeError, match="open transaction"), tx("E2"):
            call()
