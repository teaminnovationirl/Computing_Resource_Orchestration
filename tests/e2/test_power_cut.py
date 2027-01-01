"""Slice E2-8, step 5 (docs/plans/E2-8.md section 2, question 1): an exam while the server is gone. settle() notes for how
long, and give_time_back() gives the whole class what it lost, on real PostgreSQL.

Every exam runs from 10:00 to 12:00 of a day that the tests tell: time_passes() moves its rows, so that the database's now is
the moment told. The server looks every 30 s while it is up, so the answers are right to within 30 s.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import Extended, User
from app.e2_scheduling import E2Service
from app.e2_scheduling.controls import settle
from tests.helpers import TempDb, assert_invariants, logged, login_of, make_evaluation, make_user, sit, time_passes

TEACHER, PRACTICE = "FAC001", 8  # db/demo.sql's
NO_OUTAGE = (409, "no outage waits for its time back: one of 90 seconds of the exam or less, or after everybody who had joined "
                  "had ended, is not counted. Extend the class to give it more time")
ENDED_NOW = (409, "it was ended with End now: undo that first")


def minutes(told: str) -> float:
    hours, rest = told.split(":")
    return int(hours) * 60.0 + float(rest)


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def refused(call: Callable[[], object]) -> tuple[int, str]:
    with pytest.raises(ApiError) as caught:
        call()
    return caught.value.status, caught.value.error


class Day:
    """An exam from 10:00 to 12:00, its clock and its server."""

    def __init__(self, db: TempDb, e2: E2Service) -> None:
        self.db, self.e2 = db, e2
        self.exam = make_evaluation(opens_s=-60, closes_s=7140, owner=TEACHER)
        [(self.ten,)] = rows("SELECT opens_at FROM lab_sessions WHERE lab_session_id = %s", self.exam)

    def told(self, moment: datetime | None) -> str | None:
        """A moment of the database as the day tells it, to the minute; 24:00 and later is the next day."""
        if moment is None:
            return None
        passed = round(minutes("10:00") + (moment - self.ten).total_seconds() / 60)
        return f"{passed // 60}:{passed % 60:02d}"

    def at(self, when: str) -> None:
        """It is then, and nobody has looked since the last time."""
        [(now,)] = rows("SELECT clock_timestamp()")
        seconds = (minutes(when) - minutes("10:00")) * 60 - (now - self.ten).total_seconds()
        time_passes(self.db, self.exam, seconds)
        self.ten -= timedelta(seconds=seconds)

    def up_until(self, when: str) -> None:
        """The server looked every 30 s until then."""
        self.at(when)
        with psycopg.connect(self.db.owner_url) as conn:
            conn.execute("UPDATE lab_sessions SET served_until = clock_timestamp() WHERE lab_session_id = %s", (self.exam,))

    def look(self) -> None:
        """What SittingSweep does at the server's start and then every 30 s."""
        with tx("E2") as t:
            settle(t, self.exam)

    def cut(self, gone: str, back: str) -> None:
        self.up_until(gone)
        self.at(back)
        self.look()

    def give(self) -> Extended:
        return self.e2.give_time_back(self.exam, TEACHER, uuid4())

    def student(self) -> tuple[str, int]:
        user_id = make_user("student")
        return user_id, sit(self.exam, user_id)

    def ends(self) -> str | None:
        return self.told(rows("SELECT closes_at FROM lab_sessions WHERE lab_session_id = %s", self.exam)[0][0])

    def of(self, sitting_id: int) -> tuple[str | None, str | None]:
        """Until when the sitting goes, and why it has ended."""
        [(deadline, reason)] = rows("SELECT deadline, end_reason FROM sittings WHERE sitting_id = %s", sitting_id)
        return self.told(deadline), reason

    def outage(self) -> tuple[str | None, str | None]:
        """What waits for an answer."""
        [(since, until)] = rows("SELECT down_from, down_to FROM lab_sessions WHERE lab_session_id = %s", self.exam)
        return self.told(since), self.told(until)

    def alerts(self) -> list[str]:
        return [event["kind"] for event in self.db.stubs.hub.events if event["type"] == "alert"]


@pytest.fixture
def day(seeded: TempDb, e2: E2Service) -> Day:
    return Day(seeded, e2)


@pytest.mark.parametrize(("cuts", "pressed", "ends"), [
    ([("11:50", "12:40")], "12:45", "12:55"), ([("11:50", "12:40")], "36:00", "36:10"),
    ([("11:30", "11:50")], "11:55", "12:20"), ([("11:30", "11:50")], "12:05", "12:25"),
    ([("11:30", "11:35"), ("11:50", "12:40")], "12:45", "13:00")],
    ids=["over the end", "the next morning", "before the end", "before the end, pressed after it", "twice"])
def test_the_class_gets_the_time_it_lost_from_when_the_button_is_pressed(
        day: Day, cuts: list[tuple[str, str]], pressed: str, ends: str, json_log: Path):
    """Question 1. Catches the length of the outage added to the old end (the planted bug: ten minutes of it lay after the
    bell, or the new end has passed already), a second outage that hides the first, a student who ran out of time shut out,
    one who had ended let in again, and the time given twice."""
    (_, writing), (ended_by, ended) = day.student(), day.student()
    day.up_until("11:00")
    day.e2.end_sitting(ended, ended_by)
    for gone, back in cuts:
        day.cut(gone, back)
    assert day.outage() == (cuts[0][0], min(cuts[-1][1], "12:00"))
    day.up_until(pressed)
    open_still = minutes(pressed) < minutes("12:00")
    answer = day.give()
    assert (day.told(answer.closes_at), answer.extended, answer.reopened, answer.skipped) == (
        ends, int(open_still), int(not open_still), 0)
    assert day.ends() == ends
    assert day.of(writing) == (ends, None) and day.of(ended) == ("12:00", "student")
    assert day.outage() == (None, None) and day.alerts() == ["evaluation_downtime"] * len(cuts)
    assert refused(day.give) == NO_OUTAGE
    day.look()  # the time until the button was pressed is no outage of its own
    assert day.outage() == (None, None)
    assert [(kind, actor) for kind, actor in rows(
        "SELECT kind, actor_id FROM evaluation_events WHERE lab_session_id = %s AND sitting_id IS NULL ORDER BY event_id",
        day.exam)] == [("server_down", None)] * len(cuts) + [("give_time_back", TEACHER)]
    assert [line["lab_session_id"] for line in logged(json_log, "evaluation_downtime")] == [day.exam] * len(cuts)
    assert_invariants()


def test_the_button_works_before_anybody_has_looked(day: Day):
    """The teacher is faster than the sweep's first look: each control looks by itself. Catches a 409 that says there was no
    outage in the first second after the restart."""
    _, writing = day.student()
    day.up_until("11:30")
    day.at("11:50")
    assert day.told(day.give().closes_at) == "12:20"
    assert day.of(writing) == ("12:20", None) and day.alerts() == ["evaluation_downtime"]


def test_who_has_an_end_of_their_own_gets_what_they_lost_before_it(day: Day):
    """Question 1: a student extended to 12:20. Catches one length for everybody, by which that student would lose 20 of
    their 30 minutes."""
    (_, writing), (longer, own_end) = day.student(), day.student()
    day.up_until("11:40")
    day.e2.extend(day.exam, 1200, TEACHER, uuid4(), longer)
    day.cut("11:50", "12:40")
    day.up_until("12:45")
    assert day.told(day.give().closes_at) == "12:55"
    assert day.of(writing) == ("12:55", None) and day.of(own_end) == ("13:15", None)


def test_an_outage_after_the_bell_is_only_for_who_still_wrote(day: Day):
    """Cut at 12:05, when one student with more time still writes. Catches the whole class called back to an exam that it had
    finished, and an outage that is missed because closes_at has passed."""
    (_, done), (longer, own_end) = day.student(), day.student()
    day.up_until("11:40")
    day.e2.extend(day.exam, 1200, TEACHER, uuid4(), longer)
    day.cut("12:05", "12:40")
    day.up_until("12:45")
    answer = day.give()
    assert (day.told(answer.closes_at), answer.extended, answer.reopened) == ("12:00", 0, 1)
    assert day.ends() == "12:00" and day.of(done) == ("12:00", "deadline") and day.of(own_end) == ("13:00", None)


def test_an_outage_of_the_whole_class_stands_beside_a_later_one_of_a_single_student(day: Day):
    """Two outages, no answer between them, and the second hits only the student with more time. Catches the two kept as one
    length behind the second start: the class would get nothing of the 5 minutes that it lost."""
    (_, writing), (longer, own_end) = day.student(), day.student()
    day.up_until("11:20")
    day.e2.extend(day.exam, 1200, TEACHER, uuid4(), longer)
    day.cut("11:30", "11:35")
    day.cut("12:05", "12:10")
    day.up_until("12:12")
    assert day.told(day.give().closes_at) == "12:17"
    assert day.of(writing) == ("12:17", None) and day.of(own_end) == ("12:30", None)


def test_a_student_extended_after_the_outage_is_not_given_the_time_after_the_bell(day: Day):
    """The server was gone until 12:40, and only ten minutes of it were exam time. Catches the outage kept with its real end:
    a student whom the teacher had already let in again until 12:50 would get 50 minutes on top."""
    (late, writing), _ = day.student(), day.student()
    day.cut("11:50", "12:40")
    day.up_until("12:42")
    day.e2.extend(day.exam, 3000, TEACHER, uuid4(), late)
    day.up_until("12:45")
    assert day.told(day.give().closes_at) == "12:55"
    assert day.of(writing) == ("13:00", None)


@pytest.mark.parametrize("case", ["a restart within a minute", "everybody had ended", "after the end", "before the start"])
def test_what_is_no_outage_is_not_counted(day: Day, case: str):
    """Question 1. Catches an exam whose cases wait for a teacher, and an alert, after a restart that cost nobody anything."""
    user_id, sitting_id = day.student()
    if case == "a restart within a minute":
        day.up_until("11:30")
        day.at("11:31")
    elif case == "everybody had ended":
        day.up_until("11:20")
        day.e2.end_sitting(sitting_id, user_id)
        day.up_until("11:30")
        day.at("11:50")
    elif case == "after the end":
        day.up_until("12:01")
        day.at("18:00")
    else:
        with psycopg.connect(day.db.owner_url) as conn:
            conn.execute("DELETE FROM sittings")
        day.up_until("8:00")
        day.at("9:30")
    day.look()
    assert day.outage() == (None, None) and day.alerts() == []
    assert refused(day.give) == NO_OUTAGE
    assert rows("SELECT count(*) FROM evaluation_events WHERE kind = 'server_down'") == [(0,)]


def test_a_clock_set_back_between_two_outages_keeps_both(day: Day):
    """The first is not answered when the PC's clock goes back an hour and the server is gone again. Catches an end before
    its start, which the database refuses: every look at the exam would fail from then on, and nobody's sitting end."""
    _, writing = day.student()
    day.cut("11:30", "11:35")
    day.at("10:30")
    day.look()
    day.cut("10:35", "10:50")
    assert day.outage() == ("10:35", "11:35")
    assert day.told(day.give().closes_at) == "12:20" and day.of(writing) == ("12:20", None)
    assert_invariants()


def test_an_exam_that_nobody_could_join_gets_its_time_too(day: Day):
    """The server was gone when the exam began. Catches an outage counted from before the start, and one that is not counted
    because nobody was writing yet."""
    day.cut("9:30", "10:20")
    _, came_later = day.student()
    assert day.outage() == ("10:00", "10:20")
    day.up_until("10:25")
    assert day.told(day.give().closes_at) == "12:20" and day.of(came_later) == ("12:20", None)


def test_an_exam_that_was_lost_as_a_whole_moves_to_another_day(day: Day):
    """Question 2: off all day. Nobody sat, so the window moves, and the outage is answered by it. Catches an exam that can
    only be written again, and the old outage added to the new day."""
    day.cut("9:00", "18:00")
    assert day.outage() == ("10:00", "12:00")
    opens = datetime.now(UTC) + timedelta(days=1)
    day.e2.reschedule(day.exam, opens, opens + timedelta(hours=2), TEACHER, uuid4())
    assert rows("SELECT opens_at, closes_at, down_from, down_to, served_until > clock_timestamp() - interval '1 minute' "
                "FROM lab_sessions WHERE lab_session_id = %s", day.exam) == [
        (opens, opens + timedelta(hours=2), None, None, True)]
    assert refused(day.give) == NO_OUTAGE


def test_only_more_time_for_everybody_answers_an_outage(day: Day):
    """Choice A: the cases wait for an answer. Catches one student's extension, or a shorter exam, taken for it."""
    (one, _), _ = day.student(), day.student()
    day.cut("11:30", "11:35")
    day.e2.extend(day.exam, 600, TEACHER, uuid4(), one)
    day.e2.extend(day.exam, -60, TEACHER, uuid4())
    assert day.outage() == ("11:30", "11:35")
    day.e2.extend(day.exam, 300, TEACHER, uuid4())
    assert day.outage() == (None, None) and refused(day.give) == NO_OUTAGE


def test_end_now_is_undone_before_the_time_is_given_back(day: Day):
    """Section 3: 409 after End now. Catches an exam that its teacher has ended and that opens again by another button, and
    the outage forgotten once End now is undone."""
    _, writing = day.student()
    day.cut("11:30", "11:35")
    day.up_until("11:40")
    day.e2.end_now(day.exam, TEACHER, uuid4())
    day.at("11:45")
    assert refused(day.give) == ENDED_NOW
    assert day.told(day.e2.undo_end_now(day.exam, TEACHER, uuid4()).closes_at) == "12:05"
    assert day.told(day.give().closes_at) == "12:10" and day.of(writing) == ("12:10", None)


def test_who_sits_another_exam_by_now_is_left_there_and_a_practice_sitting_ends(day: Day):
    """Section 11: one open sitting a student. Catches the unique key as a 500 that keeps the time from the whole class, a
    student pulled out of another exam, and one kept out by a practice sitting."""
    (in_another, missed), (practises, writing) = day.student(), day.student()
    day.cut("11:50", "12:40")
    other = make_evaluation()
    elsewhere = day.e2.join(User(in_another, "student"), other, login_of(in_another), "10.0.0.5")
    practice = day.e2.start(User(practises, "student"), PRACTICE)
    day.db.stubs.hub.events.clear()
    day.up_until("12:45")
    answer = day.give()
    assert (answer.extended, answer.reopened, answer.skipped) == (0, 1, 1)
    assert day.of(missed) == ("12:00", "deadline") and day.of(writing) == ("12:55", None)
    assert rows("SELECT ended_at FROM sittings WHERE sitting_id = %s", elsewhere.sitting_id) == [(None,)]
    assert rows("SELECT end_reason FROM sittings WHERE sitting_id = %s", practice.sitting_id) == [("replaced",)]
    assert [(e["user_id"], e["sitting_id"], e["kind"]) for e in day.db.stubs.hub.events if e["type"] == "sitting"] == [
        (practises, practice.sitting_id, "end"), (practises, writing, "give_time_back")]
    assert_invariants()


def test_a_repeat_gives_the_time_once(day: Day):
    """Question 6: a double click. Catches the ten minutes given twice."""
    day.student()
    day.cut("11:30", "11:40")
    press = partial(day.e2.give_time_back, day.exam, TEACHER, uuid4())
    first = press()
    assert press() == first and day.told(first.closes_at) == "12:10" == day.ends()
