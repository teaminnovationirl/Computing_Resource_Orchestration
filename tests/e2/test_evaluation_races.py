"""Slice E2-8, step 9 (docs/plans/E2-8.md, section 2, question 6): two at once. Each row of its table is a race here, on real
PostgreSQL, with real threads on connections of their own, let go by a barrier, TIMES times with a new evaluation each time.

Over the turns each side starts some round trips behind the other, then level with it, then ahead (tests/helpers.py, Start), so
both orders happen and the steps of the two meet in many ways. In each turn exactly one order's outcome must hold, whole. And
no turn may run into a deadlock that the retry would hide: a tx_retry line is a wrong order of the locks.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple
from uuid import uuid4

import psycopg
import pytest

from app.common.db import retrying, tx
from app.common.errors import ApiError
from app.common.types import Extended, Sitting, SubmitRequest, SubmitResult, User
from app.e2_scheduling import E2Service, rejudge, sweep
from tests.helpers import (PASSWORD_HASH, Start, TempDb, assert_invariants, assert_queue_is_the_queued_rows, judged, logged,
                           login_of, make_user, sit, time_passes, together)

TEACHER, ADMINISTRATOR = "FAC001", "ADM001"  # db/demo.sql's
TIMES = 100
HOUR: Final = 3600
SUBMIT = b"int main(void) { return 0; }\n"
OVER, CASES_OUT = "this evaluation is over", "its hidden cases are out, so nobody can write in it again"
HAS_ENDED: Final = "has ended"  # a Submit's words
TO_A_SUBMITS_LOCK: Final = 40  # round trips: a Submit reads, judges and writes its payload before its first lock
Spool = Callable[[bytes], Path]
AtOnce = Callable[[Callable[[], Any], Callable[[], Any]], list[Any]]


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


class Exam(NamedTuple):
    evaluation: int
    problem_id: int
    student: User
    sitting_id: int  # 0 while the student has not come


def exams(db: TempDb, passed: float = 0.0, came: bool = True, served: float = HOUR) -> list[Exam]:
    """TIMES published exams, each with a problem and a student of its own, who came an hour before its end and passed seconds
    ago. The server is known to have been up until served seconds from now: ahead, so that on a slow computer the turns
    before this one are no outage. All at once, since a race is its turns and not its set-up."""
    with psycopg.connect(db.owner_url) as conn:
        students = conn.execute("INSERT INTO users (user_id, role, password_hash) SELECT 'racer_' || n, 'student', %s "
                                "FROM generate_series(1, %s) n RETURNING user_id", (PASSWORD_HASH, TIMES)).fetchall()
        problems = conn.execute("INSERT INTO problems (created_by, title, time_limit_ms) SELECT %s, 'P', 1000 "
                                "FROM generate_series(1, %s) RETURNING problem_id", (TEACHER, TIMES)).fetchall()
        made = conn.execute(
            "INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) SELECT %s, 'exam', 'Race', "
            "clock_timestamp() - interval '1 hour', now() + make_interval(secs => %s) FROM generate_series(1, %s) "
            "RETURNING lab_session_id", (TEACHER, HOUR, TIMES)).fetchall()
        ids, sittings = [row[0] for row in made], [0] * TIMES
        conn.execute("INSERT INTO evaluation_problems (lab_session_id, problem_id, position, points) "
                     "SELECT e, p, 1, 100 FROM unnest(%s::bigint[], %s::bigint[]) v (e, p)", (ids, [row[0] for row in problems]))
        conn.execute("INSERT INTO evaluation_languages (lab_session_id, language) SELECT e, l "
                     "FROM unnest(%s::bigint[]) e, (VALUES ('c'), ('py')) v (l)", (ids,))
        conn.execute("UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = ANY(%s)", (ids,))
        if came:
            sat = dict(conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id) SELECT e, 'exam', u "
                                    "FROM unnest(%s::bigint[], %s::text[]) v (e, u) RETURNING lab_session_id, sitting_id",
                                    (ids, [row[0] for row in students])).fetchall())
            sittings = [sat[number] for number in ids]
    if passed:
        time_passes(db, ids, passed)
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("UPDATE lab_sessions SET served_until = clock_timestamp() + make_interval(secs => %s) "
                     "WHERE lab_session_id = ANY(%s)", (served, ids))
    return [Exam(number, problem[0], User(student[0], "student"), sitting_id)
            for number, problem, student, sitting_id in zip(ids, problems, students, sittings, strict=True)]


def race(db: TempDb, json_log: Path, made: list[Exam], turn: Callable[[AtOnce, Exam], bool], late_most: int = 12) -> None:
    """One turn for each exam. turn hands the two sides to what it is given, which returns what each got, judges the outcome,
    and says whether the first side came first. late_most: as many round trips as the slower side needs to its first lock."""
    start, first = Start(db, late_most), 0
    with ThreadPoolExecutor(2) as pool:
        for start.turn, exam in enumerate(made):
            try:
                first += turn(lambda one, other: together(pool, partial(start.first, one), partial(start.other, other)), exam)
            except AssertionError as exc:
                exc.add_note(f"in turn {start.turn}")
                raise
    start.close()
    print(f"\nthe first side came first in {first} of {TIMES} turns")
    assert 0 < first < TIMES, "one of the two orders never happened"
    assert logged(json_log, "tx_retry") == []
    assert_invariants()


def refused(got: object, *says: str) -> bool:
    """Whether got is a 409 that says one of these, or, for none, any."""
    return isinstance(got, ApiError) and got.status == 409 and (not says or got.error in says)


def state(evaluation: int) -> tuple[int, bool]:
    """How many of its sittings are open, and whether its cases are out."""
    return rows("SELECT (SELECT count(*) FROM sittings WHERE lab_session_id = s.lab_session_id AND ended_at IS NULL), "
                "cases_released_at IS NOT NULL FROM lab_sessions s WHERE lab_session_id = %s", evaluation)[0]


def events(evaluation: int, *kinds: str) -> list[tuple[Any, ...]]:
    """(kind, actor, at) of its events of these kinds, in their order."""
    return rows("SELECT kind, actor_id, at FROM evaluation_events WHERE lab_session_id = %s AND kind = ANY(%s) "
                "ORDER BY event_id", evaluation, list(kinds))


def a_submit(e2: E2Service, spool: Spool, exam: Exam, seconds_ago: float = 0.0) -> Callable[[], SubmitResult]:
    """The student's Submit, which reached the server seconds_ago."""
    arrived = e2._clock.monotonic() - seconds_ago  # noqa: SLF001
    request = SubmitRequest("code_eval", problem_id=exam.problem_id, source_name="a.c", sitting_id=exam.sitting_id,
                            arrived=arrived if seconds_ago else None)
    return partial(e2.submit, exam.student, request, spool(SUBMIT))


def swept(evaluation: int) -> Callable[[], None]:
    """What a tick of SittingSweep does for one exam."""
    return partial(retrying, partial(sweep._settle, evaluation))  # noqa: SLF001


# ---- an end, and who still comes or writes ---------------------------------------------------------------------------------

def test_a_join_beside_end_now(e2: E2Service, seeded: TempDb, json_log: Path):
    """Catches a student who sits on alone after End now: the join read the evaluation before it and wrote after it."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, student = exam.evaluation, exam.student
        joined, ended = at_once(partial(e2.join, student, evaluation, login_of(student.user_id), "10.0.0.1"),
                                partial(e2.end_now, evaluation, TEACHER, uuid4()))
        assert state(evaluation) == (0, False)
        if isinstance(joined, Sitting):
            assert ended == 1
            assert rows("SELECT end_reason FROM sittings WHERE lab_session_id = %s", evaluation) == [("evaluation_ended",)]
            return True
        assert refused(joined, OVER) and ended == 0, (joined, ended)
        return False

    race(seeded, json_log, exams(seeded, came=False), turn)


def test_an_extension_beside_a_submit_in_time(e2: E2Service, seeded: TempDb, spool: Spool, json_log: Path):
    """The Submit came before the old deadline, which has passed: it counts in either order. Catches the planted bug: the
    Submit holds its sitting and needs the evaluation's row for its foreign key, while a control that took that row FOR UPDATE
    waits for the sitting (40P01)."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation = exam.evaluation
        extended, sent = at_once(partial(e2.extend, evaluation, 600, TEACHER, uuid4()),
                                 a_submit(e2, spool, exam, seconds_ago=300))
        assert isinstance(extended, Extended) and isinstance(sent, SubmitResult), (extended, sent)
        assert state(evaluation) == (1, False)
        [(submitted_at,)] = rows("SELECT submitted_at FROM jobs WHERE job_id = %s", sent.job_id)
        [(_, _, at)] = events(evaluation, "extend")
        return at < submitted_at

    race(seeded, json_log, exams(seeded, passed=HOUR + 5), turn, late_most=TO_A_SUBMITS_LOCK)
    assert_queue_is_the_queued_rows(e2.queue)


def test_an_extension_beside_a_late_submit(e2: E2Service, seeded: TempDb, spool: Spool, json_log: Path):
    """The Submit comes after the old deadline: it counts only once the extension stands."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation = exam.evaluation
        extended, sent = at_once(partial(e2.extend, evaluation, 600, TEACHER, uuid4()), a_submit(e2, spool, exam))
        assert isinstance(extended, Extended) and state(evaluation) == (1, False)
        jobs = rows("SELECT submitted_at FROM jobs WHERE sitting_id = %s", exam.sitting_id)
        if isinstance(sent, SubmitResult):
            [(_, _, at)] = events(evaluation, "extend")
            assert len(jobs) == 1 and at < jobs[0][0]
            return True
        assert refused(sent, HAS_ENDED) and jobs == [], sent
        return False

    race(seeded, json_log, exams(seeded, passed=HOUR + 5), turn, late_most=TO_A_SUBMITS_LOCK)
    assert_queue_is_the_queued_rows(e2.queue)


def test_an_extension_beside_the_sweep(e2: E2Service, seeded: TempDb, json_log: Path):
    """The time is up and the sitting still open: the sweep closes it, or the extension does and opens it again. Catches a
    sweep that closes it by the deadline that it read before the extension."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation = exam.evaluation
        extended, looked = at_once(partial(e2.extend, evaluation, 600, TEACHER, uuid4()), swept(evaluation))
        assert isinstance(extended, Extended) and looked is None, (extended, looked)
        assert (extended.extended, extended.reopened) == (0, 1) and state(evaluation) == (1, False)
        assert rows("SELECT deadline FROM sittings WHERE sitting_id = %s", exam.sitting_id) == [(extended.closes_at,)]
        # Whose transaction wrote that its time was up
        written = rows("SELECT xmin::text FROM evaluation_events WHERE lab_session_id = %s AND kind IN ('end', 'extend')",
                       evaluation)
        assert len(written) == 2
        return len(set(written)) == 1

    race(seeded, json_log, exams(seeded, passed=HOUR + 5), turn)


@pytest.mark.parametrize("who", ["the sweep", "End now"])
def test_an_end_beside_a_submit_that_arrived_before(e2: E2Service, seeded: TempDb, spool: Spool, json_log: Path, who: str):
    """Always the Submit. Catches one that is judged by the sitting as it stands once it is stored."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation = exam.evaluation
        end = swept(evaluation) if who == "the sweep" else partial(e2.end_now, evaluation, TEACHER, uuid4())
        ended, sent = at_once(end, a_submit(e2, spool, exam, seconds_ago=300))
        assert not isinstance(ended, Exception) and isinstance(sent, SubmitResult), (ended, sent)
        assert state(evaluation) == (0, False)
        [(submitted_at,)] = rows("SELECT submitted_at FROM jobs WHERE job_id = %s", sent.job_id)
        [(_, _, at)] = events(evaluation, "end", "end_now")
        return at < submitted_at

    race(seeded, json_log, exams(seeded, passed=HOUR + 5 if who == "the sweep" else 0.0), turn, late_most=TO_A_SUBMITS_LOCK)
    assert_queue_is_the_queued_rows(e2.queue)


# ---- more time, or the cases ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("releaser", ["the teacher", "the sweep"])
@pytest.mark.parametrize("what", ["undo", "reopen", "extend"])
def test_more_time_beside_the_release_of_the_cases(e2: E2Service, seeded: TempDb, json_log: Path, what: str, releaser: str):
    """The first wins, whole. Catches a student who writes while the cases are out."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, _, student, sitting_id = exam
        if what == "undo":
            e2.end_now(evaluation, TEACHER, uuid4())
            give: Callable[[], Any] = partial(e2.undo_end_now, evaluation, TEACHER, uuid4())
        else:
            if what == "reopen":
                e2.end_sitting(sitting_id, student.user_id)
            give = (partial(e2.reopen, sitting_id, TEACHER, uuid4(), 600) if what == "reopen"
                    else partial(e2.extend, evaluation, 600, TEACHER, uuid4()))
        release = (partial(e2.release_evaluation, evaluation, None, True, TEACHER, uuid4()) if releaser == "the teacher"
                   else partial(retrying, partial(sweep._release, evaluation)))  # noqa: SLF001
        given, released = at_once(give, release)
        if isinstance(given, Exception):
            assert refused(given, CASES_OUT) and released is None, (given, released)
            assert state(evaluation) == (0, True)
            return False
        assert state(evaluation) == (1, False)
        assert released is None if releaser == "the sweep" else refused(released), released
        return True

    race(seeded, json_log, exams(seeded, passed=0.0 if what == "undo" else HOUR + 5), turn)


# ---- one request, sent twice ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["extend", "give_time_back", "end_now", "undo_end_now"])
def test_one_control_twice_with_one_request_id(e2: E2Service, seeded: TempDb, json_log: Path, kind: str):
    """A page that sends again while its first request still runs. Catches a control that applies twice, and a second answer
    that is not the first one's."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, request_id = exam.evaluation, uuid4()
        if kind == "undo_end_now":
            e2.end_now(evaluation, TEACHER, uuid4())
        control = getattr(e2, kind)
        send = partial(control, evaluation, 600) if kind == "extend" else partial(control, evaluation)
        one, other = at_once(partial(send, TEACHER, request_id), partial(send, ADMINISTRATOR, request_id))
        assert one == other and not isinstance(one, Exception), (one, other)
        [(_, actor, _)] = events(evaluation, kind)
        if kind == "end_now":
            assert one == 1 and state(evaluation) == (0, False)
        else:
            assert rows("SELECT closes_at, deadline FROM lab_sessions JOIN sittings USING (lab_session_id) "
                        "WHERE lab_session_id = %s", evaluation) == [(one.closes_at, one.closes_at)]
        return actor == TEACHER

    # To give time back, the server was gone for most of the last ten minutes
    race(seeded, json_log, exams(seeded, passed=600, served=-500) if kind == "give_time_back" else exams(seeded), turn)


@pytest.mark.parametrize("differs", ["value", "control", "target"])
def test_one_request_id_for_two_things(e2: E2Service, seeded: TempDb, json_log: Path, differs: str):
    """One is done, the other is told. Catches a teacher who sees the answer to something else."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, request_id = exam.evaluation, uuid4()
        sittings = [exam.sitting_id, *([sit(evaluation, make_user("student"))] if differs == "target" else [])]
        one: Callable[[], Any] = partial(e2.extend, evaluation, 600, TEACHER, request_id)
        other: Callable[[], Any] = partial(e2.extend, evaluation, 900, TEACHER, request_id)
        if differs == "control":
            other = partial(e2.announce, evaluation, "Ten minutes more.", TEACHER, request_id)
        elif differs == "target":
            one, other = (partial(e2.lock_sitting, sitting_id, TEACHER, request_id) for sitting_id in sittings)
        got = at_once(one, other)
        told = [refused(answer, "was used for another control") for answer in got]
        assert sorted(told) == [False, True] and not isinstance(got[told.index(False)], Exception), got
        assert len(events(evaluation, "extend", "announce", "lock")) == 1
        if differs == "target":
            assert rows("SELECT sitting_id FROM sittings WHERE locked_at IS NOT NULL AND lab_session_id = %s",
                        evaluation) == [(sittings[told.index(False)],)]
        return told[1]

    race(seeded, json_log, exams(seeded), turn)


# ---- one student, two places ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("logins", [1, 2])
def test_two_joins_of_one_student(e2: E2Service, seeded: TempDb, json_log: Path, logins: int):
    """A double click, or two PCs: one sitting. Catches a 500 for the second, two sittings, and two PCs that both write."""
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, student = exam.evaluation, exam.student
        hashes = [login_of(student.user_id) for _ in range(logins)]
        got = at_once(partial(e2.join, student, evaluation, hashes[0], "10.0.0.1"),
                      partial(e2.join, student, evaluation, hashes[-1], "10.0.0.2"))
        [(sitting_id, bound, address)] = rows("SELECT sitting_id, bound_token_hash, host(client_ip) FROM sittings "
                                              "WHERE lab_session_id = %s", evaluation)
        first = address == "10.0.0.1"
        assert bound == hashes[0 if first else -1] and len(events(evaluation, "join")) == 1
        winner, loser = got if first else reversed(got)
        assert isinstance(winner, Sitting) and winner.sitting_id == sitting_id, got
        if logins == 1:
            assert isinstance(loser, Sitting) and loser.sitting_id == sitting_id, got
        else:
            assert refused(loser, "this sitting is open on another device: ask your teacher to move it"), got
        return first

    race(seeded, json_log, exams(seeded, came=False), turn)


def test_two_logins_bind_one_moved_sitting(e2: E2Service, seeded: TempDb, json_log: Path):
    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, _, student, sitting_id = exam
        e2.move(sitting_id, TEACHER, uuid4())
        hashes = [login_of(student.user_id) for _ in range(2)]
        got = at_once(*(partial(e2.bind, sitting_id, login) for login in hashes))
        assert sorted(got) == [False, True]
        assert rows("SELECT bound_token_hash FROM sittings WHERE sitting_id = %s", sitting_id) == [(hashes[got.index(True)],)]
        assert len(events(evaluation, "bind")) == 1
        return got[0]

    race(seeded, json_log, exams(seeded), turn)


@pytest.mark.parametrize("what", ["reschedule", "cancel_evaluation"])
def test_the_first_join_beside_another_window_or_none(e2: E2Service, seeded: TempDb, json_log: Path, what: str):
    """Catches a student who sits an evaluation that was cancelled, or that opens tomorrow."""
    tomorrow = datetime.now(UTC) + timedelta(days=1)

    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, student = exam.evaluation, exam.student
        window = (tomorrow, tomorrow + timedelta(hours=1)) if what == "reschedule" else ()
        joined, moved = at_once(partial(e2.join, student, evaluation, login_of(student.user_id), "10.0.0.1"),
                                partial(getattr(e2, what), evaluation, *window, TEACHER, uuid4()))
        [(status, opens_at)] = rows("SELECT status, opens_at FROM lab_sessions WHERE lab_session_id = %s", evaluation)
        untouched = status == "published" and opens_at != tomorrow
        if isinstance(joined, Sitting):
            assert refused(moved) and untouched and state(evaluation)[0] == 1, moved
            return True
        says = "this evaluation has not opened yet" if what == "reschedule" else "this evaluation was cancelled"
        assert refused(joined, says) and moved is None and not untouched and state(evaluation)[0] == 0, (joined, moved)
        return False

    race(seeded, json_log, exams(seeded, came=False), turn)


# ---- the rejudge --------------------------------------------------------------------------------------------------------------

def rejudged(evaluation: int) -> tuple[int, int]:
    """How many jobs judge its Submits again, and how many of them wait."""
    return rows("SELECT count(*), count(*) FILTER (WHERE state = 'queued') FROM jobs WHERE lab_session_id = %s "
                "AND rejudge_of IS NOT NULL", evaluation)[0]


def judged_exams(db: TempDb) -> list[Exam]:
    """exams() with six judged Submits each."""
    made = exams(db)
    judged(db, [exam.evaluation for exam in made], each=6)
    return made


def test_two_rejudges_of_a_problem(e2: E2Service, seeded: TempDb, json_log: Path, monkeypatch: pytest.MonkeyPatch):
    """In batches of 2 of 6, so the second request comes before, between and after them. Catches Submits that are judged
    again twice."""
    monkeypatch.setattr(rejudge, "BATCH", 2)

    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, problem_id = exam.evaluation, exam.problem_id
        got = at_once(*(partial(e2.rejudge, evaluation, problem_id, TEACHER, uuid4()) for _ in range(2)))
        told = [refused(answer, "an earlier rejudge of this problem is not finished: wait for it, or cancel it")
                for answer in got]
        assert sorted(told) == [False, True] and len(got[told.index(False)]) == 6, got
        assert rejudged(evaluation) == (6, 6) and len(events(evaluation, "rejudge")) == 1
        return told[1]

    race(seeded, json_log, judged_exams(seeded), turn)
    assert_queue_is_the_queued_rows(e2.queue)


def test_a_rejudge_beside_its_cancel(e2: E2Service, seeded: TempDb, json_log: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches a batch that is inserted after the cancel, and a job of it that stays in the queue."""
    monkeypatch.setattr(rejudge, "BATCH", 2)
    monkeypatch.setattr(rejudge, "CANCEL_BATCH", 2)

    def turn(at_once: AtOnce, exam: Exam) -> bool:
        evaluation, problem_id = exam.evaluation, exam.problem_id
        made, cancelled = at_once(partial(e2.rejudge, evaluation, problem_id, TEACHER, uuid4()),
                                  partial(e2.cancel_rejudge, evaluation, problem_id, TEACHER, uuid4()))
        assert isinstance(made, list), made
        if isinstance(cancelled, int):
            assert cancelled == len(made) > 0 and rejudged(evaluation) == (cancelled, 0), (made, cancelled)
            return True
        assert refused(cancelled, "no rejudge of this problem is under way"), cancelled
        assert len(made) == 6 and rejudged(evaluation) == (6, 6)
        return False

    race(seeded, json_log, judged_exams(seeded), turn)
    assert_queue_is_the_queued_rows(e2.queue)
