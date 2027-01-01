"""Slice E2-8, step 5 (docs/plans/E2-8.md sections 2, 3 and 7): what a teacher does to an evaluation, on real PostgreSQL. Each
control against each state of an exam, what it changes, whom it tells, and that a request sent twice applies once.

Nothing here waits for an exam's end: time_passes() moves its rows into the past. Power cuts are test_power_cut.py's.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.errors import ApiError
from app.common.types import Extended, Sitting, User
from app.e2_scheduling import E2Service, controls
from app.e2_scheduling.evaluations import NewEvaluation, create
from tests.helpers import (TempDb, assert_invariants, crowd, later, logged, login_of, lose_commit_ack, make_evaluation,
                           make_problem, make_user, sit, time_passes, wait_until_waiting)

TEACHER, PRACTICE = "FAC001", 8  # db/demo.sql's
PC = "10.0.0.5"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
DRAFT = (409, "it is still a draft: publish it first")
CANCELLED = (409, "it was cancelled, and a cancelled evaluation never opens again")
CASES_OUT = (409, "its hidden cases are out, so nobody can write in it again")
ENDED_NOW = (409, "it was ended with End now: undo that first")
IS_OVER = (409, "it is over")
SAT = (409, "somebody has sat it, so it neither moves nor is cancelled: End now ends it")
SAT_PRACTICE = (409, "somebody has sat it, so it neither moves nor is cancelled")  # it has no End now
OTHER_REQUEST = (409, "was used for another control")


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def refused(call: Callable[[], object]) -> tuple[int, str]:
    with pytest.raises(ApiError) as caught:
        call()
    return caught.value.status, caught.value.error


def near(moment: datetime, other: datetime) -> bool:
    return abs(moment - other) < timedelta(seconds=20)


def end_of(evaluation: int) -> datetime:
    return rows("SELECT closes_at FROM lab_sessions WHERE lab_session_id = %s", evaluation)[0][0]


def of(sitting_id: int) -> tuple[datetime, str | None]:
    return rows("SELECT deadline, end_reason FROM sittings WHERE sitting_id = %s", sitting_id)[0]


def history(evaluation: int, one: int | None = None) -> list[tuple[str, str | None, dict[str, Any]]]:
    """The events of the whole evaluation or of one sitting."""
    return [(kind, actor, detail) for kind, actor, detail in rows(
        "SELECT kind, actor_id, detail FROM evaluation_events WHERE lab_session_id = %s AND sitting_id IS NOT DISTINCT FROM %s "
        "ORDER BY event_id", evaluation, one)]


def written(evaluation: int) -> list[Any]:
    """All that the database holds of an evaluation, for a refusal that must change nothing."""
    return [rows(f"SELECT * FROM {table} WHERE lab_session_id = %s ORDER BY 1", evaluation)  # noqa: S608 (constants)
            for table in ("lab_sessions", "sittings", "evaluation_events")]


@dataclass(frozen=True)
class Exam:
    """An exam in some state: writer is or was writing until its end, done ended by themselves. Both 0 and empty before
    anybody could join."""
    number: int
    writer: str = ""
    writing: int = 0
    done: int = 0


STATES: Final = ("draft", "before", "open", "over", "ended now", "cases out", "cancelled")


def exam(e2: E2Service, db: TempDb, state: str = "open") -> Exam:
    """A new one of 2 hours in this state; the open one has an hour left, and the one that is over ended 5 minutes ago."""
    if state == "draft":
        problem_id = make_problem(1)
        [(owner,)] = rows("SELECT created_by FROM problems WHERE problem_id = %s", problem_id)
        now = datetime.now(UTC)
        return Exam(create(owner, NewEvaluation("exam", "Draft", now, now + HOUR, ((problem_id, 1),), ("c",),
                                                open_to_all=True)))
    if state in ("before", "cancelled"):
        number = make_evaluation(opens_s=3600, closes_s=10800)
        if state == "cancelled":
            e2.cancel_evaluation(number, TEACHER, uuid4())
        return Exam(number)
    number = make_evaluation(opens_s=-3600, closes_s=3600)
    writer, other = make_user("student"), make_user("student")
    made = Exam(number, writer, sit(number, writer), sit(number, other))
    e2.end_sitting(made.done, other)
    if state in ("over", "cases out"):
        later(db, number, 3900)
    if state == "ended now":
        e2.end_now(number, TEACHER, uuid4())
    if state == "cases out":
        e2.release_evaluation(number, None, True, TEACHER, uuid4())
    return made


Press = Callable[[E2Service, Exam, UUID], Any]
TOMORROW = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
CONTROLS: Final[dict[str, Press]] = {
    "extend": lambda e2, it, id_: e2.extend(it.number, 600, TEACHER, id_),
    "extend one": lambda e2, it, id_: e2.extend(it.number, 600, TEACHER, id_, it.writer),
    "shorten": lambda e2, it, id_: e2.extend(it.number, -60, TEACHER, id_),
    "give_time_back": lambda e2, it, id_: e2.give_time_back(it.number, TEACHER, id_),
    "end_now": lambda e2, it, id_: e2.end_now(it.number, TEACHER, id_),
    "undo_end_now": lambda e2, it, id_: e2.undo_end_now(it.number, TEACHER, id_),
    "reschedule": lambda e2, it, id_: e2.reschedule(it.number, TOMORROW, TOMORROW + HOUR, TEACHER, id_),
    "cancel": lambda e2, it, id_: e2.cancel_evaluation(it.number, TEACHER, id_),
    "lock": lambda e2, it, id_: e2.lock_sitting(it.writing, TEACHER, id_),
    "unlock": lambda e2, it, id_: e2.unlock_sitting(it.writing, TEACHER, id_),
    "move": lambda e2, it, id_: e2.move(it.writing, TEACHER, id_),
    "reopen": lambda e2, it, id_: e2.reopen(it.done, TEACHER, id_, 3600),
    "announce": lambda e2, it, id_: e2.announce(it.number, "Use long long.", TEACHER, id_),
    "hold results": lambda e2, it, id_: e2.release_evaluation(it.number, False, False, TEACHER, id_),
    "release cases": lambda e2, it, id_: e2.release_evaluation(it.number, None, True, TEACHER, id_),
    "record_publication": lambda e2, it, _: e2.record_publication(it.number, TEACHER)}
OF_ONE: Final = {"extend one", "lock", "unlock", "move", "reopen"}  # they name a student or a sitting
MAY: Final[dict[str, set[str]]] = {
    "draft": {"cancel"},
    "before": {"extend", "shorten", "reschedule", "cancel", "announce", "hold results"},
    "open": {"extend", "extend one", "shorten", "end_now", "lock", "unlock", "move", "reopen", "announce", "hold results"},
    "over": {"extend", "extend one", "reopen", "announce", "hold results", "release cases"},
    "ended now": {"undo_end_now", "reopen", "announce", "hold results", "release cases"},
    "cases out": {"announce", "hold results", "record_publication"},
    "cancelled": set()}
# A state in which each control may be pressed
WHERE: Final = {name: next(state for state in ("open", "before", "ended now", "over", "cases out") if name in MAY[state])
                for name in CONTROLS if name != "give_time_back"}


@pytest.mark.parametrize("state", STATES)
def test_what_a_teacher_may_do_in_each_state_of_an_exam(e2: E2Service, seeded: TempDb, state: str):
    """Section 3's table. Catches a control that runs where it has no meaning (End now before the start, an extension once the
    students can read the cases), and a refusal that leaves something behind or answers as a 500."""
    did = set()
    for name, press in CONTROLS.items():
        if name in OF_ONE and state in ("draft", "before", "cancelled"):
            continue
        it = exam(e2, seeded, state)
        before, pushed = written(it.number), len(seeded.stubs.hub.events)
        try:
            press(e2, it, uuid4())
        except ApiError as refusal:
            assert refusal.status == 409 and refusal.error, name
            assert written(it.number) == before and len(seeded.stubs.hub.events) == pushed, name
        else:
            did.add(name)
    assert did == MAY[state]
    assert_invariants()


def test_a_refusal_says_why(e2: E2Service, seeded: TempDb):
    """In the teacher's words, and the first thing that is in the way."""
    def says(state: str, name: str) -> tuple[int, str]:
        it = exam(e2, seeded, state)
        return refused(partial(CONTROLS[name], e2, it, uuid4()))

    assert says("draft", "extend") == says("draft", "announce") == says("draft", "release cases") == DRAFT
    assert says("cancelled", "extend") == says("cancelled", "cancel") == says("cancelled", "reschedule") == CANCELLED
    assert says("cases out", "extend") == says("cases out", "reopen") == says("cases out", "undo_end_now") == CASES_OUT
    assert says("ended now", "extend") == says("ended now", "extend one") == ENDED_NOW
    assert says("over", "end_now") == says("ended now", "end_now") == IS_OVER
    assert says("before", "end_now") == (409, "it has not opened yet: cancel it")
    assert says("open", "undo_end_now") == (409, "End now was not pressed, so there is nothing to undo")
    assert says("open", "cancel") == says("over", "reschedule") == SAT
    assert says("open", "release cases") == (409, "a student is still writing: its hidden cases stay hidden")
    assert says("before", "release cases") == (409, "it has not opened yet")
    assert says("over", "lock") == (409, "this sitting has ended")
    assert says("over", "record_publication") == (409, "its hidden cases are not out yet")


def test_an_unknown_id_is_404_and_a_practice_evaluation_has_no_such_control(e2: E2Service, seeded: TempDb):
    """Catches a NULL row as a 500, and an exam's control that runs on an evaluation where each student has a clock of their
    own."""
    unknown = Exam(999999, "nobody", 999999, 999999)
    for name, press in CONTROLS.items():
        assert refused(partial(press, e2, unknown, uuid4()))[0] == 404, name
    student = make_user("student")
    sitting = e2.start(User(student, "student"), PRACTICE)
    practice = Exam(PRACTICE, student, sitting.sitting_id, sitting.sitting_id)
    before = written(PRACTICE)
    for name, press in CONTROLS.items():
        says = SAT_PRACTICE if name in ("reschedule", "cancel") else (409, "this is for a lab evaluation only")
        assert refused(partial(press, e2, practice, uuid4())) == says, name
    assert written(PRACTICE) == before


# ---- more time --------------------------------------------------------------------------------------------------------

def test_an_extension_moves_the_end_and_everybody_who_writes(e2: E2Service, seeded: TempDb, json_log: Path):
    """Section 13. Catches the end moved without the sittings, a student with more time who loses it, one who had ended moved
    or let in again, an extension without its event, and an alert for every five minutes."""
    it = exam(e2, seeded)
    longer = make_user("student")
    own = sit(it.number, longer)
    end = end_of(it.number)
    e2.extend(it.number, 900, TEACHER, uuid4(), longer)
    seeded.stubs.hub.events.clear()
    assert e2.extend(it.number, 600, TEACHER, uuid4()) == Extended(end + 10 * MINUTE, 2, 0, 0)
    assert end_of(it.number) == end + 10 * MINUTE
    assert of(it.writing) == (end + 10 * MINUTE, None) and of(own) == (end + 25 * MINUTE, None)
    assert of(it.done) == (end, "student")
    assert history(it.number)[-1] == ("extend", TEACHER, {"seconds": 600, "answer": {
        "closes_at": (end + 10 * MINUTE).isoformat(), "extended": 2, "reopened": 0, "skipped": 0}})
    assert [(e["type"], e.get("kind"), e.get("lab_session_id")) for e in seeded.stubs.hub.events] == [
        ("evaluation", "extend", it.number)]
    [*_, line] = logged(json_log, "evaluation_control")
    assert (line["kind"], line["lab_session_id"], line["user_id"], line["extended"]) == ("extend", it.number, TEACHER, 2)
    e2.extend(it.number, 1800, TEACHER, uuid4())
    assert not [e for e in seeded.stubs.hub.events if e["type"] == "alert"]
    e2.extend(it.number, 1801, TEACHER, uuid4())
    [alert] = [e for e in seeded.stubs.hub.events if e["type"] == "alert"]
    assert alert["kind"] == "evaluation_extended" and str(it.number) in alert["detail"] and TEACHER in alert["detail"]


def test_an_extension_after_the_end_lets_who_ran_out_of_time_write_again(e2: E2Service, seeded: TempDb):
    """Section 13 and choice B, closed by the sweep or not. Catches students left out because nobody had closed their sitting
    yet or because somebody had, one who ended let in again, a minute that is over before they see it, and students whose
    pages are not told."""
    it = exam(e2, seeded, "over")
    closed = make_user("student")
    with psycopg.connect(seeded.owner_url) as conn:  # as the sweep leaves it
        conn.execute("SET LOCAL session_replication_role = replica")
        row = conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id, started_at, deadline, ended_at, end_reason) "
                           "SELECT lab_session_id, kind, %s, started_at, deadline, deadline, 'deadline' FROM sittings "
                           "WHERE sitting_id = %s RETURNING sitting_id", (closed, it.writing)).fetchone()
    assert row is not None
    end = end_of(it.number)
    status, error = refused(partial(e2.extend, it.number, 300, TEACHER, uuid4()))
    assert status == 409 and error.startswith("this would leave less than a minute: it takes at least 3")
    assert refused(partial(e2.extend, it.number, 300, TEACHER, uuid4(), closed))[1].startswith("this would leave less")
    seeded.stubs.hub.events.clear()
    assert e2.extend(it.number, 600, TEACHER, uuid4()) == Extended(end + 10 * MINUTE, 0, 2, 0)
    assert of(it.writing) == of(row[0]) == (end + 10 * MINUTE, None) and of(it.done) == (end, "student")
    assert {(e["user_id"], e["kind"]) for e in seeded.stubs.hub.events if e["type"] == "sitting"} == {
        (it.writer, "end"), (it.writer, "extend"), (closed, "extend")}
    assert_invariants()


def test_a_shorter_exam_leaves_everybody_a_minute(e2: E2Service, seeded: TempDb):
    """Sections 13 and 20: a mistake is taken back. Catches an exam that ends at once because of a wrong sign, a student with
    less time who is cut off, or given more."""
    it = exam(e2, seeded)
    shorter = make_user("student")
    own = sit(it.number, shorter)
    e2.extend(it.number, -3000, TEACHER, uuid4(), shorter)
    end = end_of(it.number)
    assert of(own) == (end - 50 * MINUTE, None)
    status, error = refused(partial(e2.extend, it.number, -3600, TEACHER, uuid4()))
    assert status == 409 and error.startswith("this would leave less than a minute: at most 35")
    assert refused(partial(e2.extend, it.number, -600, TEACHER, uuid4(), shorter))[0] == 409
    answer = e2.extend(it.number, -1800, TEACHER, uuid4())
    assert (answer.closes_at, answer.extended, answer.reopened) == (end - 30 * MINUTE, 2, 0)
    assert of(it.writing) == (end - 30 * MINUTE, None)
    [(left,)] = rows("SELECT extract(epoch FROM deadline - clock_timestamp())::float8 FROM sittings WHERE sitting_id = %s", own)
    assert 50 < left <= 60
    later(seeded, it.number, 30)
    deadline, _ = of(own)
    e2.extend(it.number, -60, TEACHER, uuid4())
    assert of(own) == (deadline, None)  # a shorter exam never gives more time
    early = exam(e2, seeded, "before")
    with psycopg.connect(seeded.owner_url) as conn:
        conn.execute("UPDATE lab_sessions SET closes_at = opens_at + interval '30 minutes' WHERE lab_session_id = %s",
                     (early.number,))
    assert refused(partial(e2.extend, early.number, -1800, TEACHER, uuid4()))[1].startswith("this would leave less")


def test_one_student_gets_more_time(e2: E2Service, seeded: TempDb):
    """Section 13. Catches the whole class extended with them, an event that does not name the sitting, and a student who
    ended by themselves reopened by the wrong button."""
    it = exam(e2, seeded)
    end, other = end_of(it.number), make_user("student")
    sit(it.number, other)
    seeded.stubs.hub.events.clear()
    assert e2.extend(it.number, 600, TEACHER, uuid4(), it.writer) == Extended(end, 1, 0, 0)
    assert of(it.writing) == (end + 10 * MINUTE, None) and end_of(it.number) == end
    assert rows("SELECT count(*) FROM sittings WHERE deadline = %s AND ended_at IS NULL", end) == [(1,)]
    assert history(it.number, it.writing)[-1][:2] == ("extend", TEACHER) and history(it.number) == []
    assert [(e["type"], e["user_id"], e["kind"]) for e in seeded.stubs.hub.events] == [("sitting", it.writer, "extend")]
    [(done,)] = rows("SELECT user_id FROM sittings WHERE sitting_id = %s", it.done)
    assert refused(partial(e2.extend, it.number, 600, TEACHER, uuid4(), done)) == (
        409, "this student's sitting has ended: reopen it")
    assert refused(partial(e2.extend, it.number, 600, TEACHER, uuid4(), make_user("student"))) == (
        404, "has no sitting of this evaluation")


def test_an_extension_ends_a_practice_sitting_and_leaves_another_exam_alone(e2: E2Service, seeded: TempDb):
    """Section 3: one open sitting a student. Catches the unique key as a 500 that keeps the time from everybody, a student
    torn out of another exam, one whose other exam is over and not closed yet left out, and a skipped one who is not
    counted."""
    it = exam(e2, seeded, "over")
    busy, tired = make_user("student"), make_user("student")
    with psycopg.connect(seeded.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id, started_at, deadline, ended_at, end_reason) "
                     "SELECT lab_session_id, kind, unnest(%s::text[]), started_at, deadline, deadline, 'deadline' FROM sittings "
                     "WHERE sitting_id = %s", ([busy, tired], it.writing))
    other, past = make_evaluation(), make_evaluation()
    theirs, expired = sit(other, busy), sit(past, tired)
    later(seeded, past, 7200)
    e2.end_sitting(it.writing, TEACHER)  # its time was up: closed as of its deadline
    practice = e2.start(User(it.writer, "student"), PRACTICE)
    assert refused(partial(e2.extend, it.number, 600, TEACHER, uuid4(), busy)) == (
        409, "this student is in another lab evaluation now")
    assert e2.extend(it.number, 600, TEACHER, uuid4()) == Extended(end_of(it.number), 0, 2, 1)
    assert of(practice.sitting_id)[1] == "replaced" and of(expired)[1] == "deadline" and of(theirs)[1] is None
    assert history(PRACTICE, practice.sitting_id)[-1] == ("end", TEACHER, {"reason": "replaced"})
    assert history(past, expired)[-1] == ("end", None, {"reason": "deadline"})
    assert set(rows("SELECT user_id FROM sittings WHERE lab_session_id = %s AND ended_at IS NULL", it.number)) == {
        (it.writer,), (tired,)}
    assert_invariants()


def test_a_student_who_starts_to_practise_meanwhile_stops_no_extension(e2: E2Service, seeded: TempDb, json_log: Path):
    """Section 3: a 23505 runs again. The practice sitting is written and not committed when the extension reopens the
    student's exam. Catches the unique key as a 500 that the teacher gets for the whole class."""
    it = exam(e2, seeded, "over")
    with ThreadPoolExecutor(1) as pool, psycopg.connect(seeded.owner_url) as conn:
        conn.execute("UPDATE sittings SET ended_at = deadline, end_reason = 'deadline' WHERE sitting_id = %s", (it.writing,))
        conn.commit()
        conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (%s, 'practice', %s)", (PRACTICE, it.writer))
        future = pool.submit(e2.extend, it.number, 600, TEACHER, uuid4())
        wait_until_waiting(seeded, 1, [future])
        conn.commit()
        assert future.result(30).reopened == 1
    assert rows("SELECT kind FROM sittings WHERE user_id = %s AND ended_at IS NULL", it.writer) == [("exam",)]
    assert logged(json_log, "tx_retry") == []


# ---- End now and its undo ----------------------------------------------------------------------------------------------

def test_end_now_ends_every_sitting_and_undo_gives_everybody_what_they_had_left(e2: E2Service, seeded: TempDb):
    """Sections 13 and 20. Catches a student who goes on writing, one with more time who keeps it after an undo that counts
    from the class's end, the minutes between the two presses lost, and who had ended let in again."""
    it = exam(e2, seeded)
    longer = make_user("student")
    own = sit(it.number, longer)
    e2.extend(it.number, 900, TEACHER, uuid4(), longer)
    end = end_of(it.number)
    seeded.stubs.hub.events.clear()
    seeded.stubs.e4.calls.clear()
    assert e2.end_now(it.number, TEACHER, uuid4()) == 2
    assert of(it.writing) == (end, "evaluation_ended") and of(own)[1] == "evaluation_ended" and of(it.done)[1] == "student"
    assert near(end_of(it.number), datetime.now(UTC))
    assert rows("SELECT count(*) FROM sittings WHERE ended_at > clock_timestamp()") == [(0,)]
    assert [args[0] for name, args in seeded.stubs.e4.calls if name == "sittings_ended"] == [[it.writer, longer]]
    assert [(e["type"], e["kind"]) for e in seeded.stubs.hub.events] == [
        ("evaluation", "end_now"), ("alert", "evaluation_ended_now")]
    later(seeded, it.number, 1200)
    answer = e2.undo_end_now(it.number, TEACHER, uuid4())
    assert (answer.extended, answer.reopened, answer.skipped) == (0, 2, 0)
    assert near(answer.closes_at, end) and answer.closes_at == end_of(it.number)  # its rows moved back by the 20 minutes
    assert of(it.writing) == (answer.closes_at, None) and near(of(own)[0], end + 15 * MINUTE)
    assert of(it.done)[1] == "student"
    assert refused(partial(e2.undo_end_now, it.number, TEACHER, uuid4()))[0] == 409
    assert e2.end_now(it.number, TEACHER, uuid4()) == 2  # and it may be ended again
    assert_invariants()


def test_end_now_ends_the_one_who_still_writes_after_the_bell(e2: E2Service, seeded: TempDb):
    """A student with more time writes alone. Catches a 409 because closes_at has passed, closes_at moved later by End now,
    and an undo that opens the exam for the whole class again."""
    it = exam(e2, seeded)
    e2.extend(it.number, 3600, TEACHER, uuid4(), it.writer)
    later(seeded, it.number, 5400)
    end = end_of(it.number)
    assert e2.end_now(it.number, TEACHER, uuid4()) == 1
    assert end_of(it.number) == end
    assert e2.undo_end_now(it.number, TEACHER, uuid4()) == Extended(end, 0, 1, 0)
    assert end_of(it.number) == end and of(it.writing)[1] is None


def test_an_undo_in_the_last_second_still_gives_a_minute(e2: E2Service, seeded: TempDb):
    """End now came five seconds before the end. Catches a sitting that opens for five seconds, or with no time left at all,
    which EV004 refuses for the whole class."""
    it = exam(e2, seeded)
    with psycopg.connect(seeded.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("UPDATE lab_sessions SET closes_at = clock_timestamp() + interval '5 seconds' WHERE lab_session_id = %s",
                     (it.number,))
        conn.execute("UPDATE sittings SET deadline = clock_timestamp() + interval '5 seconds' WHERE sitting_id = %s",
                     (it.writing,))
    assert e2.end_now(it.number, TEACHER, uuid4()) == 1
    answer = e2.undo_end_now(it.number, TEACHER, uuid4())
    assert near(answer.closes_at, datetime.now(UTC) + MINUTE) and of(it.writing) == (answer.closes_at, None)


# ---- another day, or cancelled -------------------------------------------------------------------------------------------

def test_an_exam_that_nobody_has_sat_moves_or_is_cancelled(e2: E2Service, seeded: TempDb):
    """Question 2. Catches the window moved in part, a move that keeps End now's mark (so the new day could not be extended),
    and a cancelled exam that keeps its problem from the bank."""
    it = exam(e2, seeded, "before")
    e2.reschedule(it.number, TOMORROW, TOMORROW + HOUR, TEACHER, uuid4())
    assert rows("SELECT opens_at, closes_at FROM lab_sessions WHERE lab_session_id = %s", it.number) == [
        (TOMORROW, TOMORROW + HOUR)]
    assert history(it.number)[-1] == ("reschedule", TEACHER, {
        "opens_at": TOMORROW.isoformat(), "closes_at": (TOMORROW + HOUR).isoformat(), "answer": {}})
    unused = make_evaluation(opens_s=-60)
    e2.end_now(unused, TEACHER, uuid4())
    now = datetime.now(UTC)
    e2.reschedule(unused, now - MINUTE, now + HOUR, TEACHER, uuid4())
    assert e2.extend(unused, 600, TEACHER, uuid4()).closes_at == now + HOUR + 10 * MINUTE
    e2.cancel_evaluation(unused, TEACHER, uuid4())
    assert rows("SELECT status, cases_hidden((SELECT problem_id FROM evaluation_problems p WHERE p.lab_session_id = "
                "s.lab_session_id)) FROM lab_sessions s WHERE lab_session_id = %s", unused) == [("cancelled", False)]
    practice = make_evaluation("practice")
    e2.reschedule(practice, now, now + timedelta(days=300), TEACHER, uuid4())  # no 6 hours for a practice one
    e2.cancel_evaluation(practice, TEACHER, uuid4())


@pytest.mark.parametrize(("opens", "closes", "field"), [
    (TOMORROW.replace(tzinfo=None), TOMORROW + HOUR, "opens_at"), (TOMORROW, TOMORROW, "closes_at"),
    (TOMORROW, TOMORROW + 6 * HOUR + timedelta(seconds=1), "closes_at"),
    (TOMORROW - timedelta(days=3), TOMORROW - timedelta(days=3) + HOUR, "closes_at")],
    ids=["no offset", "no length", "over 6 h", "in the past"])
def test_a_window_that_nobody_could_sit_is_a_400(e2: E2Service, seeded: TempDb, opens: datetime, closes: datetime,
                                                 field: str):
    it = exam(e2, seeded, "before")
    with pytest.raises(ApiError) as caught:
        e2.reschedule(it.number, opens, closes, TEACHER, uuid4())
    assert (caught.value.status, caught.value.field) == (400, field)


# ---- one sitting -------------------------------------------------------------------------------------------------------

def test_a_lock_a_move_and_their_end(e2: E2Service, seeded: TempDb):
    """Sections 13 and 19. Catches a lock that stops the timer, a second lock that an unlock does not lift, a move that
    leaves the old login in place, and a student who is not told."""
    it = exam(e2, seeded)
    login = login_of(it.writer)
    e2.bind(it.writing, login)
    deadline, _ = of(it.writing)
    seeded.stubs.hub.events.clear()
    for _ in range(2):
        e2.lock_sitting(it.writing, TEACHER, uuid4())
    assert rows("SELECT locked_at IS NOT NULL, deadline FROM sittings WHERE sitting_id = %s", it.writing) == [(True, deadline)]
    e2.unlock_sitting(it.writing, TEACHER, uuid4())
    e2.move(it.writing, TEACHER, uuid4())
    assert rows("SELECT locked_at, bound_token_hash FROM sittings WHERE sitting_id = %s", it.writing) == [(None, None)]
    assert e2.bind(it.writing, login_of(it.writer))
    assert [kind for kind, _, _ in history(it.number, it.writing)][-4:] == ["lock", "unlock", "move", "bind"]
    assert [(e["type"], e["user_id"], e["kind"]) for e in seeded.stubs.hub.events] == [
        ("sitting", it.writer, kind) for kind in ("lock", "lock", "unlock", "move")]


def test_a_sitting_ended_by_mistake_opens_again(e2: E2Service, seeded: TempDb):
    """Section 13. Catches a second sitting in place of the same one, a login that keeps the student out, the class's
    extension missing for who had ended before it, and a sitting that opens with no time."""
    it = exam(e2, seeded)
    [(user_id,)] = rows("SELECT user_id FROM sittings WHERE sitting_id = %s", it.done)
    login = login_of(user_id)
    with tx("E2") as t:
        t.execute("UPDATE sittings SET bound_token_hash = %s WHERE sitting_id = %s", (login, it.done))
    end = e2.extend(it.number, 600, TEACHER, uuid4()).closes_at
    seeded.stubs.hub.events.clear()
    again = e2.reopen(it.done, TEACHER, uuid4())
    assert (again.sitting_id, again.lab_session_id, again.kind, again.deadline, again.ended_at) == (
        it.done, it.number, "exam", end, None)
    assert abs((again.server_now - datetime.now(UTC)).total_seconds()) < 60
    assert rows("SELECT deadline, ended_at, end_reason, bound_token_hash FROM sittings WHERE sitting_id = %s", it.done) == [
        (end, None, None, None)]
    assert [(e["type"], e["user_id"], e["kind"]) for e in seeded.stubs.hub.events] == [("sitting", user_id, "reopen")]
    assert refused(partial(e2.reopen, it.done, TEACHER, uuid4())) == (409, "this sitting is open already")
    e2.end_sitting(it.done, user_id)
    assert e2.reopen(it.done, TEACHER, uuid4(), 300).deadline == end + 5 * MINUTE
    late = exam(e2, seeded, "over")
    assert refused(partial(e2.reopen, late.done, TEACHER, uuid4(), 300))[1].startswith(
        "this would leave less than a minute: it takes at least 3")
    assert_invariants()


@pytest.mark.parametrize("elsewhere", ["another exam", "a practice evaluation", "one that is over"])
def test_a_sitting_opens_again_only_when_the_student_has_no_other(e2: E2Service, seeded: TempDb, elsewhere: str):
    """Section 13. Catches the unique key as a 500, and a student kept out by a sitting that is over and not closed yet."""
    it = exam(e2, seeded)
    [(user_id,)] = rows("SELECT user_id FROM sittings WHERE sitting_id = %s", it.done)
    other = PRACTICE if elsewhere == "a practice evaluation" else make_evaluation()
    theirs = sit(other, user_id)
    if elsewhere == "one that is over":
        later(seeded, other, 7200)
        assert e2.reopen(it.done, TEACHER, uuid4()).ended_at is None and of(theirs)[1] == "deadline"
    else:
        assert refused(partial(e2.reopen, it.done, TEACHER, uuid4())) == (
            409, "this student has another sitting open: it has to end first")
        assert of(it.done)[1] == "student" and of(theirs)[1] is None


# ---- announcements, results, cases and the bank ----------------------------------------------------------------------------

def test_an_announcement_is_kept_whole_and_20_are_the_most(e2: E2Service, seeded: TempDb):
    """Sections 13 and 21. Catches a text cut or changed, one that PostgreSQL's jsonb refuses as a 500, and a 21st."""
    it = exam(e2, seeded)
    seeded.stubs.hub.events.clear()
    longest = "\u0cb9\u0cc6" * 499 + "\n\U0001f600"
    e2.announce(it.number, longest, TEACHER, uuid4())
    assert history(it.number)[-1] == ("announce", TEACHER, {"text": longest, "answer": {}})
    assert [(e["type"], e["kind"], "text" in e) for e in seeded.stubs.hub.events] == [("evaluation", "announce", False)]
    for _ in range(19):
        e2.announce(it.number, "Use long long.", TEACHER, uuid4())
    assert refused(partial(e2.announce, it.number, "One more", TEACHER, uuid4())) == (
        409, "has 20 announcements already, the most there can be")


@pytest.mark.parametrize("text", ["", " \n ", "x" * 1001, "a\0b", "a\x1b[2Jb", "\ud800"])
def test_an_announcement_that_is_no_text_is_a_400_before_any_lock(e2: E2Service, monkeypatch: pytest.MonkeyPatch, text: str):
    monkeypatch.setattr(controls, "tx", no_tx)
    assert refused(partial(e2.announce, 7, text, TEACHER, uuid4()))[0] == 400


def no_tx(*_args: object) -> Any:
    raise AssertionError("a transaction was opened")


@pytest.mark.parametrize("seconds", [0, 10801, -10801, 1.5, True, "600"])
def test_seconds_out_of_range_are_a_400_before_any_lock(e2: E2Service, monkeypatch: pytest.MonkeyPatch, seconds: Any):
    """The hostile input budget (D-156)."""
    monkeypatch.setattr(controls, "tx", no_tx)
    assert refused(partial(e2.extend, 7, seconds, TEACHER, uuid4()))[0] == 400
    if seconds != 0:
        assert refused(partial(e2.reopen, 7, TEACHER, uuid4(), seconds))[0] == 400


def test_results_are_held_and_released_and_the_cases_once(e2: E2Service, seeded: TempDb):
    """Sections 13 and 16, choice E. Catches the cases shown with the window still open, a second release, one call that does
    half of what was asked, and the results that can no longer be held once the cases are out."""
    it = exam(e2, seeded)
    e2.release_evaluation(it.number, False, False, TEACHER, uuid4())
    held = partial(rows, "SELECT results_held, cases_released_at IS NOT NULL, closes_at <= clock_timestamp() "
                         "FROM lab_sessions WHERE lab_session_id = %s", it.number)
    assert held() == [(True, False, False)]
    e2.end_sitting(it.writing, it.writer)
    seeded.stubs.hub.events.clear()
    e2.release_evaluation(it.number, True, True, TEACHER, uuid4())  # nobody writes, the window is still open: it ends
    assert held() == [(False, True, True)]
    assert [kind for kind, _, _ in history(it.number)] == ["results_held", "results_released", "cases_released"]
    assert [(e["type"], e["kind"]) for e in seeded.stubs.hub.events] == [("evaluation", "release")]
    assert refused(partial(e2.release_evaluation, it.number, None, True, TEACHER, uuid4())) == (409, "its hidden cases are out already")
    assert refused(partial(e2.join, User(make_user("student"), "student"), it.number, "a" * 64, PC)) == (
        409, "this evaluation is over")
    e2.release_evaluation(it.number, False, False, TEACHER, uuid4())
    assert held() == [(True, True, True)]
    with pytest.raises(ApiError) as caught:
        e2.release_evaluation(it.number, None, False, TEACHER, uuid4())
    assert caught.value.status == 400
    assert_invariants()


def test_a_release_closes_who_ran_out_of_time_first(e2: E2Service, seeded: TempDb):
    """Catches cases that stay hidden because nobody has closed a sitting whose time is up, and an open sitting beside the
    cases."""
    it = exam(e2, seeded, "over")
    e2.release_evaluation(it.number, None, True, TEACHER, uuid4())
    assert of(it.writing)[1] == "deadline"
    assert_invariants()


def test_the_publication_is_recorded_once_and_names_its_problems(e2: E2Service, seeded: TempDb):
    """Section 17. Catches a second event for a second press, and ids in another order for E1."""
    it = exam(e2, seeded, "cases out")
    ids = [row[0] for row in rows("SELECT problem_id FROM evaluation_problems WHERE lab_session_id = %s ORDER BY 1", it.number)]
    assert e2.record_publication(it.number, TEACHER) == ids == e2.record_publication(it.number, TEACHER)
    assert [event for event in history(it.number) if event[0] == "published_to_bank"] == [
        ("published_to_bank", TEACHER, {"problems": ids})]


def test_a_problem_that_another_exam_still_hides_is_not_said_to_be_published(e2: E2Service, seeded: TempDb):
    """Two classes sit the same problem at different hours, and the first one's cases are out. Catches a history that says
    for good that the problems went into the bank, where the database refuses them until the second exam is over too."""
    first = exam(e2, seeded, "cases out")
    [(owner, shared)] = rows("SELECT faculty_id, problem_id FROM lab_sessions JOIN evaluation_problems USING (lab_session_id) "
                             "WHERE lab_session_id = %s", first.number)
    second = make_evaluation(owner=owner, problems=((shared, 100),))
    before = written(first.number)
    assert refused(partial(e2.record_publication, first.number, TEACHER)) == (
        409, f"problem {shared} is also in another lab evaluation, whose hidden cases are not out yet")
    assert written(first.number) == before
    e2.cancel_evaluation(second, TEACHER, uuid4())
    assert e2.record_publication(first.number, TEACHER) == [shared]


# ---- one request twice ---------------------------------------------------------------------------------------------------

def settled(evaluation: int) -> list[Any]:
    """written() without the one column that every look at the exam writes."""
    return [rows("SELECT status, opens_at, closes_at, results_held, cases_released_at, down_from FROM lab_sessions "
                 "WHERE lab_session_id = %s", evaluation), *written(evaluation)[1:]]


def plain(answer: Any) -> Any:
    """An answer without the moment it was given."""
    return replace(answer, server_now=answer.deadline) if isinstance(answer, Sitting) else answer


@pytest.mark.parametrize("name", WHERE)
def test_a_control_whose_answer_was_lost_applies_once(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch,
                                                      name: str):
    """Question 6: COMMIT happened, its answer did not come, and the page sends the same request again. Catches a control
    that writes its event in a second transaction (the planted bug): the repeat would apply again."""
    it, request_id = exam(e2, seeded, WHERE[name]), uuid4()
    twin = exam(e2, seeded, WHERE[name])
    before = settled(it.number)
    lose_commit_ack(monkeypatch, controls, psycopg.OperationalError("server closed the connection unexpectedly"))
    with pytest.raises(psycopg.OperationalError):
        CONTROLS[name](e2, it, request_id)
    applied = settled(it.number)
    assert applied != before
    answer = CONTROLS[name](e2, it, request_id)
    assert plain(CONTROLS[name](e2, it, request_id)) == plain(answer)
    assert settled(it.number) == applied
    if name != "record_publication":
        assert rows("SELECT count(*) FROM evaluation_events WHERE request_id = %s", request_id) == [(1,)]
    like = CONTROLS[name](e2, twin, uuid4())
    assert type(like) is type(answer)
    if isinstance(answer, Extended) and isinstance(like, Extended):
        assert near(answer.closes_at, like.closes_at) and replace(answer, closes_at=like.closes_at) == like


def test_an_id_that_named_another_control_is_refused(e2: E2Service, seeded: TempDb):
    """Question 6. Catches a page's mistake answered with what another button did: a teacher would believe that the exam was
    extended, and it was announced."""
    it, id_ = exam(e2, seeded), uuid4()
    first = e2.extend(it.number, 600, TEACHER, id_)
    for press in (partial(e2.extend, it.number, 900, TEACHER, id_), partial(e2.extend, it.number, 600, TEACHER, id_, it.writer),
                  partial(e2.end_now, it.number, TEACHER, id_), partial(e2.lock_sitting, it.writing, TEACHER, id_)):
        before = written(it.number)[1:]
        assert refused(press) == OTHER_REQUEST
        assert written(it.number)[1:] == before
    assert e2.extend(it.number, 600, TEACHER, id_) == first
    other = exam(e2, seeded)
    assert e2.extend(other.number, 600, TEACHER, id_).extended == 1  # an id counts within its evaluation


def test_a_late_repeat_does_not_lock_again(e2: E2Service, seeded: TempDb):
    """Lock, unlock, and then the first lock arrives once more: a network that delivers late. Catches a repeat that is
    judged by the sitting's state in place of its id."""
    it, first = exam(e2, seeded), uuid4()
    e2.lock_sitting(it.writing, TEACHER, first)
    e2.unlock_sitting(it.writing, TEACHER, uuid4())
    e2.lock_sitting(it.writing, TEACHER, first)
    assert rows("SELECT locked_at FROM sittings WHERE sitting_id = %s", it.writing) == [(None,)]


# ---- cost ----------------------------------------------------------------------------------------------------------------

def test_500_sittings_cost_as_many_statements_as_one(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget (D-156): one transaction holds the evaluation's row, so its length must not grow by a round
    trip a student. Counts the statements of every control that touches a whole class, and the sockets' one call."""
    asked: list[str] = []
    real = Tx.execute

    def counted(t: Tx, query: Any, params: Any = None) -> Any:
        asked.append(str(query))
        return real(t, query, params)

    def cost(call: Callable[[], Any]) -> tuple[int, Any]:
        asked.clear()
        with monkeypatch.context() as patch:
            patch.setattr(Tx, "execute", counted)
            answer = call()
        return len(asked), answer

    costs = []
    for count in (1, 500):
        evaluation = crowd(seeded, count)
        seeded.stubs.e4.calls.clear()
        extended, answer = cost(partial(e2.extend, evaluation, 600, TEACHER, uuid4()))
        assert answer.extended == count
        ended, answer = cost(partial(e2.end_now, evaluation, TEACHER, uuid4()))
        assert answer == count
        undone, answer = cost(partial(e2.undo_end_now, evaluation, TEACHER, uuid4()))
        assert answer.reopened == count
        time_passes(seeded, evaluation, 7200)
        given, answer = cost(partial(e2.give_time_back, evaluation, TEACHER, uuid4()))  # the server was gone for two hours
        assert answer.reopened == count
        assert sum(name == "sittings_ended" for name, _ in seeded.stubs.e4.calls) == 2  # End now, and those out of time
        costs.append((extended, ended, undone, given))
    assert costs[0] == costs[1] and max(costs[0]) <= 20


def test_nothing_of_a_control_runs_inside_a_transaction(e2: E2Service, seeded: TempDb):
    """Invariant 3: each control is one transaction of its own and pushes after its COMMIT."""
    it = exam(e2, seeded)
    for name, press in CONTROLS.items():
        with pytest.raises(RuntimeError, match="open transaction"), tx("E2"):
            press(e2, it, uuid4())
        assert name
