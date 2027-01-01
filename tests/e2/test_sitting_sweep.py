"""Slice E2-8, step 6 (docs/plans/E2-8.md section 4): the thread that ends what its time has ended, on real PostgreSQL and
with its own clock in the test's hand. What settle() does with an outage is test_power_cut.py's.

Two clocks are told apart here on purpose. later() moves the database's, by which an exam ends; FakeClock is the process's
own, by which the 15 minutes until the hidden cases come out are counted.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from app.common.clock import FakeClock
from app.common.db import Tx, tx
from app.common.types import SubmitRequest, User
from app.e2_scheduling import E2Service, service, sweep
from app.e2_scheduling.service import insert_job
from app.e2_scheduling.sweep import SittingSweep
from tests.helpers import (TempDb, assert_invariants, assert_queue_is_the_queued_rows, crowd, job_history, job_state, later,
                           logged, make_evaluation, make_user, queue_entry, sit, time_passes)

TEACHER = "FAC001"  # db/demo.sql's


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@contextmanager
def sweeping(e2: E2Service, clock: FakeClock) -> Iterator[SittingSweep]:
    """A server that runs: the sweep has ticked once and waits for its next tick."""
    thread = SittingSweep(e2, clock)
    thread.start()
    try:
        clock.wait_for_waiters(1)
        yield thread
    finally:
        assert thread.stop(timeout=10), "the sweep did not stop"


def minutes_pass(clock: FakeClock, minutes: float) -> None:
    """On the process's own clock, with every tick on time."""
    for _ in range(round(minutes * 2)):
        clock.advance(30.0)
        clock.wait_for_waiters(1)


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def out(evaluation: int) -> bool:
    """Whether its hidden cases are out."""
    return rows("SELECT cases_released_at IS NOT NULL FROM lab_sessions WHERE lab_session_id = %s", evaluation)[0][0]


def reason(sitting_id: int) -> str | None:
    """Why the sitting has ended, None while it is open."""
    return rows("SELECT end_reason FROM sittings WHERE sitting_id = %s", sitting_id)[0][0]


def kinds(evaluation: int) -> list[str]:
    return [row[0] for row in rows("SELECT kind FROM evaluation_events WHERE lab_session_id = %s ORDER BY event_id", evaluation)]


def finished(db: TempDb) -> tuple[int, int]:
    """An exam whose time was up a minute ago, and its one sitting, which nobody has closed yet."""
    evaluation = make_evaluation(opens_s=-3600, closes_s=60, owner=TEACHER)
    sitting_id = sit(evaluation, make_user("student"))
    later(db, evaluation, 120)
    return evaluation, sitting_id


def job_of(e2: E2Service, sitting_id: int, kind: str = "code_run") -> int:
    """A queued job of the sitting's student, as submit() leaves it."""
    [(user_id, evaluation)] = rows("SELECT user_id, lab_session_id FROM sittings WHERE sitting_id = %s", sitting_id)
    [(problem_id,)] = rows("SELECT min(problem_id) FROM evaluation_problems WHERE lab_session_id = %s", evaluation)
    request = SubmitRequest(kind, 100, 64, 0, 5, problem_id=problem_id, sitting_id=sitting_id)
    with tx("E2") as t:
        job_id, _ = insert_job(t, user_id, request, 1, f"payloads/{uuid4().hex}", "py", evaluation)
    e2.queue.push(queue_entry(job_id))
    return job_id


# ---- the 15 minutes until the cases are out --------------------------------------------------------------------------------

def test_the_cases_come_out_once_the_server_was_up_for_15_minutes_after_the_end(
        e2: E2Service, seeded: TempDb, clock: FakeClock, json_log: Path):
    """Catches a wait that is counted on the database's clock (the planted bug): it stands still here, and the cases would
    never come. Also a sitting left open beside them, a page that is not told, and a count kept for ever (D-157)."""
    evaluation, sitting_id = finished(seeded)
    with sweeping(e2, clock) as thread:
        assert reason(sitting_id) == "deadline"
        minutes_pass(clock, 14.5)
        assert not out(evaluation)
        seeded.stubs.hub.events.clear()
        minutes_pass(clock, 0.5)
        assert out(evaluation) and thread._over == {}  # noqa: SLF001
        minutes_pass(clock, 1)
    assert rows("SELECT kind, actor_id, sitting_id, detail FROM evaluation_events WHERE lab_session_id = %s "
                "ORDER BY event_id DESC LIMIT 1", evaluation) == [("cases_released", None, None, {})]
    assert [(event["type"], event["kind"]) for event in seeded.stubs.hub.events] == [("evaluation", "release")]
    assert [line["lab_session_id"] for line in logged(json_log, "cases_released")] == [evaluation]
    assert_invariants()


def test_a_restart_begins_the_15_minutes_again(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Catches the planted bug: a teacher who waited for the server to come back gets no time to extend or to undo."""
    evaluation, _ = finished(seeded)
    with sweeping(e2, clock):
        minutes_pass(clock, 14)
    later(seeded, evaluation, 20 * 60)
    with sweeping(e2, clock):
        minutes_pass(clock, 14.5)
        assert not out(evaluation)
        minutes_pass(clock, 0.5)
        assert out(evaluation)


def test_a_process_that_stood_still_begins_them_again(e2: E2Service, seeded: TempDb, clock: FakeClock, json_log: Path):
    """A PC that slept. Catches ten minutes in which nobody was served counted as ten in which a teacher could act."""
    evaluation, _ = finished(seeded)
    with sweeping(e2, clock):
        minutes_pass(clock, 10)
        clock.advance(600.0)
        clock.wait_for_waiters(1)
        minutes_pass(clock, 14.5)
        assert not out(evaluation)
        minutes_pass(clock, 0.5)
        assert out(evaluation)
    assert [line["late_s"] for line in logged(json_log, "sitting_sweep_late")] == [570.0]


def test_more_time_for_the_class_begins_them_again(e2: E2Service, seeded: TempDb, clock: FakeClock):
    evaluation, sitting_id = finished(seeded)
    with sweeping(e2, clock):
        minutes_pass(clock, 10)
        assert e2.extend(evaluation, 600, TEACHER, uuid4()).reopened == 1
        minutes_pass(clock, 10)
        assert reason(sitting_id) is None and not out(evaluation)
        later(seeded, evaluation, 1200)
        minutes_pass(clock, 15)
        assert reason(sitting_id) == "deadline" and not out(evaluation)
        minutes_pass(clock, 0.5)
        assert out(evaluation)


def test_an_undo_that_is_ended_again_before_the_next_tick_begins_them_again(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Catches cases that come out a few minutes after the End now that counts, when its teacher may still undo it: once out,
    they stay out."""
    evaluation = make_evaluation(opens_s=-3600, closes_s=3600, owner=TEACHER)
    sit(evaluation, make_user("student"))
    with sweeping(e2, clock):
        e2.end_now(evaluation, TEACHER, uuid4())
        minutes_pass(clock, 10)
        e2.undo_end_now(evaluation, TEACHER, uuid4())
        e2.end_now(evaluation, TEACHER, uuid4())
        minutes_pass(clock, 14.5)
        assert not out(evaluation)
        minutes_pass(clock, 1.5)
        assert out(evaluation)


def test_an_outage_that_nobody_answered_holds_the_cases_back(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Choice A. Catches cases that show before the class got back the time it lost."""
    evaluation = make_evaluation(opens_s=-3600, closes_s=600, owner=TEACHER)
    sitting_id = sit(evaluation, make_user("student"))
    time_passes(seeded, evaluation, 1200)
    with sweeping(e2, clock):
        assert kinds(evaluation) == ["server_down", "end"] and reason(sitting_id) == "deadline"
        minutes_pass(clock, 60)
        assert not out(evaluation)
        assert e2.give_time_back(evaluation, TEACHER, uuid4()).reopened == 1
        minutes_pass(clock, 0.5)
        later(seeded, evaluation, 3600)
        minutes_pass(clock, 15.5)
        assert out(evaluation) and reason(sitting_id) == "deadline"


def test_an_exam_that_nobody_sat_keeps_its_cases(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Choice C. Catches an exam whose lab had no power, and which its teacher can no longer move to another day."""
    evaluation = make_evaluation(opens_s=-3600, closes_s=-60, owner=TEACHER)
    with sweeping(e2, clock):
        minutes_pass(clock, 60)
        assert not out(evaluation) and kinds(evaluation) == []
    [(opens_at, closes_at)] = rows("SELECT opens_at + interval '1 day', closes_at + interval '1 day' FROM lab_sessions "
                                   "WHERE lab_session_id = %s", evaluation)
    e2.reschedule(evaluation, opens_at, closes_at, TEACHER, uuid4())


def test_who_has_more_time_than_the_class_keeps_the_cases_hidden(e2: E2Service, seeded: TempDb, clock: FakeClock):
    evaluation = make_evaluation(opens_s=-3600, closes_s=60, owner=TEACHER)
    student = make_user("student")
    sitting_id = sit(evaluation, student)
    e2.extend(evaluation, 1800, TEACHER, uuid4(), student)
    later(seeded, evaluation, 120)
    with sweeping(e2, clock):
        minutes_pass(clock, 20)
        assert reason(sitting_id) is None and not out(evaluation)


def test_a_clock_set_back_an_hour_opens_nothing_early(e2: E2Service, seeded: TempDb, clock: FakeClock, json_log: Path):
    """By the database's clock the exam then runs again. Catches cases shown inside its window, a sitting that comes back to
    life, and ticks that fail until the hour is over."""
    evaluation, sitting_id = finished(seeded)
    with sweeping(e2, clock) as thread:
        minutes_pass(clock, 10)
        time_passes(seeded, evaluation, -3600)
        minutes_pass(clock, 30)
        assert not out(evaluation) and reason(sitting_id) == "deadline"
        later(seeded, evaluation, 3600)
        minutes_pass(clock, 15.5)
        assert out(evaluation) and thread.failing() is None
    assert "server_down" not in kinds(evaluation)
    assert logged(json_log, "sitting_sweep_failed") == []


def test_an_extension_between_the_look_and_the_release_wins(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                            monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """Question 6. The release asks again under the evaluation's lock. Catches cases that come out beside a student who was
    let in again a moment before."""
    evaluation, sitting_id = finished(seeded)
    real = sweep._needs  # noqa: SLF001

    def overtaken() -> Any:
        found = real()
        e2.extend(evaluation, 600, TEACHER, uuid4())
        return found

    with sweeping(e2, clock) as thread:
        minutes_pass(clock, 14.5)
        with monkeypatch.context() as patch:
            patch.setattr(sweep, "_needs", overtaken)
            minutes_pass(clock, 0.5)
        assert not out(evaluation) and reason(sitting_id) is None and thread.failing() is None
        minutes_pass(clock, 5)
        assert not out(evaluation)
    assert logged(json_log, "sitting_sweep_failed") == []


# ---- practice sittings and queued Runs --------------------------------------------------------------------------------------

def test_expired_practice_sittings_end_200_a_transaction(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                         monkeypatch: pytest.MonkeyPatch):
    """Catches a practice sitting that keeps its student from everything else for ever, and one transaction that holds the
    rows of a whole year."""
    evaluation = crowd(seeded, 450, "practice")
    time_passes(seeded, evaluation, 3500)
    writing = sit(evaluation, make_user("student"))
    time_passes(seeded, evaluation, 101)
    sizes: list[int] = []
    real = sweep.close_sittings

    def counted(t: Tx, ids: list[int], *rest: Any) -> None:
        sizes.append(len(ids))
        real(t, ids, *rest)

    monkeypatch.setattr(sweep, "close_sittings", counted)
    with sweeping(e2, clock):
        assert sizes == [200, 200, 50] and reason(writing) is None
        minutes_pass(clock, 1)
    assert sizes == [200, 200, 50]
    assert rows("SELECT end_reason, count(*) FROM sittings WHERE lab_session_id = %s GROUP BY 1 ORDER BY 1", evaluation) == [
        ("deadline", 450), (None, 1)]
    assert kinds(evaluation) == ["end"] * 450
    assert_invariants()


def test_the_queued_runs_of_an_ended_sitting_go_and_its_submits_stay(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Catches the planted bug: a server that fell between the end of a sitting and its tidying leaves Runs that nobody
    reads, and they take the place of others. Also a Submit that is taken away, and a Run of somebody who still writes."""
    evaluation = make_evaluation(opens_s=-3600, closes_s=3600, owner=TEACHER)
    students = [make_user("student") for _ in range(2)]
    ended, writing = (sit(evaluation, student) for student in students)
    practice = make_evaluation("practice", duration_s=300)
    practising = sit(practice, make_user("student"))
    gone = [job_of(e2, ended), job_of(e2, practising)]
    kept = [job_of(e2, ended, "code_eval"), job_of(e2, writing), job_of(e2, writing, "code_eval"),
            job_of(e2, practising, "code_eval")]
    e2.end_sitting(ended, students[0])  # while no sweep runs
    time_passes(seeded, practice, 400)
    e2.wake.clear()
    with sweeping(e2, clock):
        assert [job_state(job_id) for job_id in gone] == ["cancelled"] * 2
        assert e2.wake.is_set()  # the head of the queue may have been one of them
    assert [job_state(job_id) for job_id in kept] == ["queued"] * 4
    assert job_history(gone[0])[-1] == ("queued", "cancelled", "E2", "its sitting has ended")
    assert {entry.job_id for entry in e2.queue_view()} == set(kept)
    assert_invariants()


def test_a_whole_classs_runs_go_50_at_a_time(e2: E2Service, seeded: TempDb, clock: FakeClock, json_log: Path):
    """Catches E2's lock held, and every Submit with it, for as long as a class is large."""
    evaluation = crowd(seeded, 120)
    for (sitting_id,) in rows("SELECT sitting_id FROM sittings WHERE lab_session_id = %s", evaluation):
        job_of(e2, sitting_id)
    with sweeping(e2, clock):
        assert logged(json_log, "ended_runs_cancelled") == []
        assert e2.end_now(evaluation, TEACHER, uuid4()) == 120
        until(lambda: len(e2.queue) == 0)
        clock.wait_for_waiters(1)
    assert [line["cancelled"] for line in logged(json_log, "ended_runs_cancelled")] == [50, 50, 20]
    assert_queue_is_the_queued_rows(e2.queue)


def until(true: Callable[[], bool]) -> None:
    """For what the thread does without the clock's doing."""
    end = time.monotonic() + 10
    while not true():
        assert time.monotonic() < end, "it never came"
        time.sleep(0.005)


@pytest.mark.parametrize("how", ["the student", "End now"])
def test_the_end_of_a_sitting_wakes_the_sweep(e2: E2Service, seeded: TempDb, clock: FakeClock, how: str):
    """Catches a Run of a student who has gone that is started up to 30 s later, before those of who still writes."""
    evaluation, student = make_evaluation(opens_s=-3600, closes_s=3600, owner=TEACHER), make_user("student")
    sitting_id = sit(evaluation, student)
    job_id = job_of(e2, sitting_id)
    with sweeping(e2, clock):
        if how == "End now":
            e2.end_now(evaluation, TEACHER, uuid4())
        else:
            e2.end_sitting(sitting_id, student)
        until(lambda: job_state(job_id) == "cancelled")
        assert clock.monotonic() == 0.0
        clock.wait_for_waiters(1)
        e2.end_sitting(sitting_id, student)
        assert not e2.sitting_ended.is_set()  # a repeat ends nothing, and wakes nobody


def test_e2s_lock_held_elsewhere_holds_up_no_exam(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                  monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """Queued Runs need E2's lock, exams do not. Catches a sweep that waits for it without an end, or before the exams were
    looked at: nobody's sitting ends, and after 90 s the next look notes an outage that never was."""
    running, (_, ended) = make_evaluation(opens_s=-3600, closes_s=3600, owner=TEACHER), finished(seeded)
    student = make_user("student")
    sitting_id = sit(running, student)
    job_id = job_of(e2, sitting_id)
    e2.end_sitting(sitting_id, student)
    seen: list[str | None] = []
    real = e2.cancel_ended_runs

    def cancel_ended_runs() -> int:
        seen.append(reason(ended))
        return real()

    monkeypatch.setattr(e2, "cancel_ended_runs", cancel_ended_runs)
    monkeypatch.setattr(service, "ENDED_RUNS_WAIT_S", 0.05, raising=False)
    e2.lock.acquire()
    try:
        with sweeping(e2, clock) as thread:
            assert seen == ["deadline"] and job_state(job_id) == "queued"
            failing = thread.failing()
            assert failing is not None and failing.still
            [(served,)] = rows("SELECT served_until FROM lab_sessions WHERE lab_session_id = %s", running)
            minutes_pass(clock, 0.5)
            assert rows("SELECT served_until > %s FROM lab_sessions WHERE lab_session_id = %s", served, running) == [(True,)]
            e2.lock.release()
            try:
                minutes_pass(clock, 0.5)
            finally:
                e2.lock.acquire()
            failing = thread.failing()
            assert job_state(job_id) == "cancelled" and failing is not None and not failing.still
    finally:
        e2.lock.release()
    [failed] = logged(json_log, "sitting_sweep_failed")
    assert "lock" in failed["error"]


# ---- the thread ------------------------------------------------------------------------------------------------------------

def broken(db: TempDb, evaluation: int) -> Callable[[], None]:
    """The database refuses every change of one evaluation from now on, until the answer is called."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("CREATE FUNCTION no_change() RETURNS trigger LANGUAGE plpgsql AS "
                     "$$ BEGIN RAISE EXCEPTION 'this row is damaged'; END $$")
        conn.execute(f"CREATE TRIGGER a_no_change BEFORE UPDATE ON lab_sessions FOR EACH ROW "
                     f"WHEN (OLD.lab_session_id = {int(evaluation)}) EXECUTE FUNCTION no_change()".encode())

    def mend() -> None:
        with psycopg.connect(db.owner_url) as conn:
            conn.execute("DROP TRIGGER a_no_change ON lab_sessions")
    return mend


def test_one_exam_that_fails_holds_up_no_other_and_the_thread_goes_on(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                                     json_log: Path):
    """Catches a thread that ends with its first error, a log that fills with one error a tick, one damaged evaluation that
    keeps every other class from its cases, and a wait that goes on while nobody could look."""
    (bad, bad_sitting), (good, good_sitting) = finished(seeded), finished(seeded)
    mend = broken(seeded, bad)
    with sweeping(e2, clock) as thread:
        assert (reason(bad_sitting), reason(good_sitting)) == (None, "deadline")
        minutes_pass(clock, 1)
        failing = thread.failing()
        assert failing is not None and failing.still and thread.is_alive()
        mend()
        minutes_pass(clock, 14)
        assert (reason(bad_sitting), out(good), out(bad)) == ("deadline", True, False)
        failing = thread.failing()
        assert failing is not None and not failing.still
        minutes_pass(clock, 1)
        assert not out(bad)
        minutes_pass(clock, 0.5)
        assert out(bad)
    [failed] = logged(json_log, "sitting_sweep_failed")
    assert "this row is damaged" in failed["error"] and failed["failed_ticks"] == 1
    assert [line["failed_ticks"] for line in logged(json_log, "sitting_sweep_recovered")] == [3]


def test_a_database_that_is_gone_begins_the_15_minutes_again(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                             monkeypatch: pytest.MonkeyPatch, json_log: Path):
    evaluation, _ = finished(seeded)

    def gone() -> Any:
        raise psycopg.OperationalError("connection refused")

    with sweeping(e2, clock) as thread:
        minutes_pass(clock, 10)
        with monkeypatch.context() as patch:
            patch.setattr(sweep, "_needs", gone)
            minutes_pass(clock, 2)
        assert thread.is_alive()
        minutes_pass(clock, 15)
        assert not out(evaluation)
        minutes_pass(clock, 0.5)
        assert out(evaluation)
    assert len(logged(json_log, "sitting_sweep_failed")) == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_it_stops_at_once_and_says_when_it_died(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """The watchdog finds a thread that is gone, and server.log says why."""
    thread = SittingSweep(e2, clock)
    thread.start()
    clock.wait_for_waiters(1)
    assert thread.stop(timeout=5) and not thread.is_alive()
    assert len(logged(json_log, "sitting_sweep_stopped")) == 1

    def die() -> Any:
        raise SystemExit

    monkeypatch.setattr(sweep, "_needs", die)
    dying = SittingSweep(e2, clock)
    dying.start()
    dying.join(5)
    assert not dying.is_alive() and len(logged(json_log, "sitting_sweep_died")) == 1


def test_a_stop_between_two_ticks_is_not_lost(e2: E2Service, seeded: TempDb, clock: FakeClock):
    """Catches a stop that comes just before the sweep clears its wake-up: it would then wait 30 s for the next tick."""
    class Stopped(threading.Event):
        def clear(self) -> None:
            thread._stopping.set()  # noqa: SLF001 (stop(), in its order)
            self.set()
            super().clear()

    e2.sitting_ended = Stopped()
    thread = SittingSweep(e2, clock)
    thread.start()
    thread.join(5)
    alive = thread.is_alive()
    clock.advance(30.0)
    assert not alive


def test_a_tick_costs_one_read_and_an_exam_that_runs_one_short_transaction(e2: E2Service, seeded: TempDb, clock: FakeClock,
                                                                           monkeypatch: pytest.MonkeyPatch):
    """The cost (D-157). Catches statements for each student, for an exam that is over and waits, for one that has not begun,
    for a practice evaluation and for a past exam that nobody sat."""
    make_evaluation(opens_s=3600, closes_s=7200)
    make_evaluation(opens_s=-7200, closes_s=-3600)
    make_evaluation("practice")
    asked: list[str] = []
    real = Tx.execute

    def counted(t: Tx, query: Any, params: Any = None) -> Any:
        asked.append(str(query))
        return real(t, query, params)

    def cost() -> int:
        asked.clear()
        minutes_pass(clock, 0.5)
        return len(asked)

    with sweeping(e2, clock):
        monkeypatch.setattr(Tx, "execute", counted)
        assert cost() == 1
        crowd(seeded, 1)
        small = cost()
        crowd(seeded, 500)
        both = cost()
        assert both - 1 == 2 * (small - 1) and small <= 5
        over, _ = finished(seeded)
        minutes_pass(clock, 0.5)
        assert cost() == both and not out(over)
    assert rows("SELECT count(*) FROM lab_sessions WHERE served_until > closes_at AND cases_released_at IS NULL") != [(0,)]


def test_a_student_practises_again_once_the_time_is_up(e2: E2Service, seeded: TempDb, clock: FakeClock):
    practice, student = make_evaluation("practice", duration_s=300), make_user("student")
    first = e2.start(User(student, "student"), practice)
    time_passes(seeded, practice, 400)
    with sweeping(e2, clock):
        assert reason(first.sitting_id) == "deadline"
    assert e2.start(User(student, "student"), practice).sitting_id != first.sitting_id
