"""Slice E2-8, steps 2 and 4 (docs/plans/E2-8.md sections 2, 3 and 7): a Run or a Submit of a sitting through submit(), on
real PostgreSQL. The sitting gives the class and the evaluation. It must be the student's own, open and not locked, its
evaluation must hold the problem and the language, and a Submit is judged by when it reached the server (D-392).

Exam 7 (problem 12) and practice evaluation 8 (problem 13) are db/demo.sql's, both in all four languages. Nothing here waits
for a sitting's end: time_passes() moves its rows into the past.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

import app.e2_scheduling.service as service
from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import RunInput, SubmitRequest, User
from app.e2_scheduling import E2Service
from app.e2_scheduling.evaluations import publish
from app.e4_monitoring.state import set_actor, transition
from tests.helpers import (TempDb, advance, assert_invariants, assert_queue_is_the_queued_rows, lockable, logged,
                           make_evaluation, make_user, sit, time_passes, wait_until_waiting)

Spool = Callable[[bytes], Path]
C = b"int main(void) { return 0; }\n"
PY = b"print(input())\n"
EXAM, PRACTICE = 7, 8  # db/demo.sql's
PROBLEM = {EXAM: 12, PRACTICE: 13, None: 12}
SUBMIT = SubmitRequest("code_eval", problem_id=12, source_name="a.c")
RUN = SubmitRequest("code_run", problem_id=12, source_name="a.py")
SUBMITS_MAX = 30  # of one problem in one exam (PRODUCT_SPEC section 15)


@pytest.fixture(autouse=True)
def _exam_7_is_published(seeded: TempDb) -> None:
    publish(EXAM, "FAC001")


def student() -> User:
    return User(make_user("student"), "student")


def seat(evaluation: int = EXAM) -> tuple[User, int]:
    """A new student and their new sitting."""
    user = student()
    return user, sit(evaluation, user.user_id)


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def change(db: TempDb, sitting_id: int, what: str) -> None:
    """What a control or the student's own end leaves in the sitting's row."""
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        conn.execute(f"UPDATE sittings SET {what} WHERE sitting_id = %s".encode(), (sitting_id,))  # noqa: S608


ENDED = "ended_at = clock_timestamp(), end_reason = 'evaluation_ended'"
LOCKED = "locked_at = clock_timestamp()"


def made(db: TempDb, sitting_id: int, count: int, type_code: str = "code_eval", problem_id: int = 12,
         rejudge_of: int | None = None) -> list[int]:
    """count released jobs of the sitting, in bulk past the triggers, each with its last line of history."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        ids = [row[0] for row in conn.execute(
            "INSERT INTO jobs (user_id, type_code, problem_id, lab_session_id, sitting_id, rejudge_of, cpu_millicores, "
            "ram_mib, time_limit_s, need_class, state, payload_path, language) SELECT user_id, %s, %s, lab_session_id, "
            "sitting_id, %s, 1000, 256, 28, 1, 'released', 'payloads/x', 'c' FROM sittings, generate_series(1, %s) "
            "WHERE sitting_id = %s RETURNING job_id", (type_code, problem_id, rejudge_of, count, sitting_id)).fetchall()]
        conn.execute("INSERT INTO job_state_history (job_id, from_state, to_state, reason, actor) "
                     "SELECT unnest(%s::bigint[]), 'completed', 'released', 'test', 'E3'", (ids,))
    return ids


def refused(e2: E2Service, user: User, req: SubmitRequest, source: Path) -> tuple[int, str | None, str]:
    with pytest.raises(ApiError) as caught:
        e2.submit(user, req, source)
    return caught.value.status, caught.value.field, caught.value.error


NONE_LEFT = (409, "problem_id", "has no Submits left: an exam allows 30 of each problem")
HAS_ENDED, IS_LOCKED = (409, "sitting_id", "has ended"), (409, "sitting_id", "is locked")


# ---- what a job of a sitting is ----------------------------------------------------------------------------------------

@pytest.mark.parametrize(("evaluation", "need_class"), [(EXAM, 1), (PRACTICE, 2), (None, 3)],
                         ids=["exam", "practice", "no sitting"])
def test_a_job_has_the_class_and_the_evaluation_of_its_sitting_and_its_events_name_it(
        e2: E2Service, seeded: TempDb, spool: Spool, json_log: Path, evaluation: int | None, need_class: int):
    """PRODUCT_SPEC section 15. Catches a class taken from the type inside a sitting, the exam's class given to a practice
    sitting, a row without its sitting or evaluation, and an event by which the hub cannot tell a job of the sitting: a
    student in an exam would then see none of their own results. Outside a sitting nothing changes: no new key."""
    user = student()
    sitting_id = None if evaluation is None else sit(evaluation, user.user_id)
    run = e2.submit(user, replace(RUN, problem_id=PROBLEM[evaluation], sitting_id=sitting_id), spool(PY))
    submit = e2.submit(user, replace(SUBMIT, problem_id=PROBLEM[evaluation], sitting_id=sitting_id), spool(C))
    assert (run.need_class, submit.need_class) == (need_class, need_class)
    assert rows("SELECT job_id, lab_session_id, sitting_id, need_class, state FROM jobs ORDER BY job_id") == [
        (run.job_id, evaluation, sitting_id, need_class, "cancelled"),  # the Submit replaced the queued Run
        (submit.job_id, evaluation, sitting_id, need_class, "queued")]
    assert_queue_is_the_queued_rows(e2.queue)
    events = seeded.stubs.hub.events
    assert [(event["job_id"], event["state"]) for event in events] == [
        (run.job_id, "queued"), (run.job_id, "cancelled"), (submit.job_id, "queued")]
    new = [{key: event[key] for key in ("sitting_id", "rejudge_of") if key in event} for event in events]
    assert new == [{} if sitting_id is None else {"sitting_id": sitting_id}] * 3
    assert [line["sitting_id"] for line in logged(json_log, "submit")] == [sitting_id, sitting_id]
    assert_invariants(settled=True)


def test_a_rejudge_holds_up_no_submit_and_its_events_name_the_original(e2: E2Service, seeded: TempDb, spool: Spool):
    """Section 13: a rejudge is the teacher's job on the student's file. Catches one that refuses its student's next
    Submit, one that takes a Submit from the 30, and events by which a page takes the rejudge for the job it waits for."""
    user, sitting_id = seat()
    [original] = made(seeded, sitting_id, SUBMITS_MAX - 1)[:1]
    with tx("E2") as t:
        set_actor(t, "E2", "rejudge")
        row = t.execute("INSERT INTO jobs (user_id, type_code, problem_id, lab_session_id, sitting_id, rejudge_of, "
                        "cpu_millicores, ram_mib, time_limit_s, need_class, payload_path, language) SELECT user_id, type_code, "
                        "problem_id, lab_session_id, sitting_id, job_id, cpu_millicores, ram_mib, time_limit_s, 3, "
                        "payload_path, language FROM jobs WHERE job_id = %s RETURNING job_id", (original,)).fetchone()
    assert row is not None
    assert e2.submit(user, replace(SUBMIT, sitting_id=sitting_id), spool(C)).state == "queued"
    seeded.stubs.hub.events.clear()
    with tx("E2") as t:
        transition(t, row[0], "cancelled", "E2", "test", expected="queued")
    [event] = seeded.stubs.hub.events
    assert (event["job_id"], event["sitting_id"], event["rejudge_of"]) == (row[0], sitting_id, original)
    assert_invariants()


# ---- what is refused ---------------------------------------------------------------------------------------------------

def test_every_refusal_of_a_sitting_leaves_no_job_no_folder_and_the_upload(e2: E2Service, seeded: TempDb, spool: Spool,
                                                                          tmp_path: Path):
    """Sections 15 and 19. Catches a sitting of somebody else taken, or told apart from one that does not exist; one that
    has ended, whose time is up or that is locked; a private problem or a language that the exam does not have; a job of
    another type, whose class 1 would let a benchmark or a training job past every exam; and a refusal that leaves
    anything behind."""
    small = make_evaluation(languages=("c", "py"))
    [(its_problem,)] = rows("SELECT problem_id FROM evaluation_problems WHERE lab_session_id = %s", small)
    _, theirs = seat()
    mine, sitting_id = seat()
    ended, locked, late, in_small = seat(), seat(), seat(PRACTICE), seat(small)
    change(seeded, ended[1], ENDED)
    change(seeded, locked[1], LOCKED)
    time_passes(seeded, PRACTICE, 3601)
    at = replace(SUBMIT, sitting_id=sitting_id)
    no_such = (404, "sitting_id", "does not exist")
    cases: list[tuple[User, SubmitRequest, tuple[int, str | None, str]]] = [
        (mine, replace(at, sitting_id=999999), no_such),
        (mine, replace(at, sitting_id=theirs), no_such),
        (User("FAC001", "faculty"), at, no_such),
        (mine, replace(at, sitting_id="1"), (400, "sitting_id", "must be an integer")),  # type: ignore[arg-type]
        (ended[0], replace(at, sitting_id=ended[1]), HAS_ENDED),
        (ended[0], replace(RUN, sitting_id=ended[1]), HAS_ENDED),
        (late[0], replace(at, sitting_id=late[1], problem_id=13), HAS_ENDED),
        (locked[0], replace(at, sitting_id=locked[1]), IS_LOCKED),
        (locked[0], replace(RUN, sitting_id=locked[1]), IS_LOCKED),
        (mine, replace(at, problem_id=13), (404, "problem_id", "does not exist")),  # it exists, in the bank
        (mine, replace(at, problem_id=999999), (404, "problem_id", "does not exist")),
        (mine, replace(at, problem_id=None), (400, "problem_id", "is required for code_eval")),
        (mine, replace(RUN, sitting_id=sitting_id, problem_id=None), (400, "problem_id", "is required in a sitting")),
        (mine, SubmitRequest("python_ml", sitting_id=sitting_id, source_name="a.py"),
         (400, "workload_type", "must be code_eval or code_run in a sitting")),
        (in_small[0], replace(at, sitting_id=in_small[1], problem_id=its_problem, source_name="Main.java"),
         (400, "source_name", "must end in .c or .py")),
        (in_small[0], replace(RUN, sitting_id=in_small[1], problem_id=its_problem, source_name="a.txt"),
         (400, "source_name", "must end in .c or .py")),
    ]
    paths: list[Path] = []
    for user, req, expected in cases:
        paths.append(spool(C))
        assert refused(e2, user, req, paths[-1]) == expected
    assert rows("SELECT count(*) FROM jobs") == [(0,)]
    assert not (tmp_path / "payloads").exists() and all(path.read_bytes() == C for path in paths)
    assert seeded.stubs.hub.events == [] and len(e2.queue) == 0
    assert e2.submit(in_small[0], replace(RUN, sitting_id=in_small[1], problem_id=its_problem), spool(PY)).need_class == 1
    assert_invariants(settled=True)


def test_an_exam_takes_30_submits_of_a_problem_and_a_practice_sitting_any_number(e2: E2Service, seeded: TempDb,
                                                                                spool: Spool):
    """Section 19: the cap bounds what the verdicts can tell about hidden cases. Catches a 31st Submit, a cap over all
    problems of the exam or over all its sittings, Runs or rejudges counted, and a cap in a practice sitting."""
    two = make_evaluation(problems=((12, 50), (_another_problem(), 50)), owner="FAC001")
    [other] = [problem for (problem,) in rows("SELECT problem_id FROM evaluation_problems WHERE lab_session_id = %s "
                                              "AND problem_id <> 12", two)]
    user, sitting_id = seat(two)
    at = replace(SUBMIT, sitting_id=sitting_id)
    [first, *_] = made(seeded, sitting_id, SUBMITS_MAX - 1)
    made(seeded, sitting_id, 5, rejudge_of=first)
    made(seeded, sitting_id, 40, type_code="code_run")
    made(seeded, sit(two, student().user_id), 40)
    last = e2.submit(user, at, spool(C))
    advance(last.job_id, "released")
    assert refused(e2, user, at, spool(C)) == NONE_LEFT
    assert e2.submit(user, replace(RUN, sitting_id=sitting_id), spool(PY)).state == "queued"
    assert e2.submit(user, replace(at, problem_id=other), spool(C)).state == "queued"
    keen, practising = seat(PRACTICE)
    made(seeded, practising, 40, problem_id=13)
    assert e2.submit(keen, replace(SUBMIT, sitting_id=practising, problem_id=13), spool(C)).state == "queued"
    assert_invariants(settled=True)


def _another_problem() -> int:
    with tx("E1") as t:
        row = t.execute("INSERT INTO problems (created_by, title, time_limit_ms) VALUES ('FAC001', 'Other', 1000) "
                        "RETURNING problem_id").fetchone()
        assert row is not None
        t.execute("INSERT INTO test_cases (problem_id, case_no, input_path, expected_path) VALUES (%s, 1, %s, %s)",
                  (row[0], f"problems/{row[0]}/01.in", f"problems/{row[0]}/01.out"))
    return row[0]


def test_the_count_of_submits_reads_those_submits_and_nothing_else_of_the_table(seeded: TempDb):
    """The hostile input budget (D-156): a student makes as many Runs as they like, and every Submit counts under E2's
    lock. Catches a read of the whole table, which a LIMIT in this query brings about, and an index that passes over the
    Runs. The 30 Submits are the most there can be; a rejudge of each is read too, and not counted."""
    _, sitting_id = seat()
    made(seeded, seat()[1], 5000)  # a table in which the index pays
    made(seeded, sitting_id, 200, type_code="code_run")
    [original, *_] = made(seeded, sitting_id, SUBMITS_MAX)
    made(seeded, sitting_id, SUBMITS_MAX, rejudge_of=original)
    with psycopg.connect(seeded.owner_url, autocommit=True) as conn:
        conn.execute("ANALYZE jobs")
        assert conn.execute(service._SUBMITS, (sitting_id, 12)).fetchone() == (SUBMITS_MAX,)
        row = conn.execute(("EXPLAIN (ANALYZE, FORMAT JSON) " + service._SUBMITS).encode(), (sitting_id, 12)).fetchone()
    assert row is not None
    read: list[float] = []

    def walk(node: dict[str, Any]) -> None:
        if "Relation Name" in node:
            assert node["Node Type"] in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan"), node
            read.append(node["Actual Rows"] * node["Actual Loops"] + node.get("Rows Removed by Filter", 0)
                        + node.get("Rows Removed by Index Recheck", 0))
        for child in node.get("Plans", []):
            walk(child)

    walk(row[0][0]["Plan"])
    assert read == [2 * SUBMITS_MAX], json.dumps(row[0], indent=1)


def test_an_active_submit_is_named_only_when_nothing_else_is_wrong(e2: E2Service, seeded: TempDb, spool: Spool):
    """R3 (D-392): a sitting's Submit that only an active one keeps out is remembered, so that check comes last. Outside a
    sitting it still comes first (section 15). Catches the old order, by which a file that is refused anyway would be
    remembered, and the student be told to wait for a job that changes nothing."""
    user, sitting_id = seat()
    at = replace(SUBMIT, sitting_id=sitting_id)
    first = e2.submit(user, at, spool(C))
    assert refused(e2, user, replace(at, source_name="a.txt"), spool(C)) == (
        400, "source_name", "must end in .c, .cpp, .java or .py")
    assert refused(e2, user, at, spool(b"\xff\xfe")) == (400, "source", "must be UTF-8 text")
    assert refused(e2, user, replace(SUBMIT, source_name="a.txt"), spool(C)) == (
        409, None, f"job {first.job_id} is still running")
    with pytest.raises(ApiError) as caught:
        e2.submit(user, at, spool(C))
    assert (caught.value.status, caught.value.job_id) == (409, first.job_id)
    change(seeded, sitting_id, LOCKED)
    assert refused(e2, user, at, spool(C)) == IS_LOCKED
    assert_invariants(settled=True)


# ---- beside a control --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("control", "req", "came_first", "expected"), [
    (LOCKED, SUBMIT, True, IS_LOCKED), (LOCKED, RUN, True, IS_LOCKED), (ENDED, SUBMIT, True, None),
    (ENDED, SUBMIT, False, HAS_ENDED), (ENDED, RUN, True, HAS_ENDED)],
    ids=["lock, Submit", "lock, Run", "end now, Submit before it", "end now, Submit after it", "end now, Run"])
def test_a_control_that_commits_first_is_seen_by_the_insert(
        e2: E2Service, seeded: TempDb, spool: Spool, tmp_path: Path, control: str, req: SubmitRequest, came_first: bool,
        expected: tuple[int, str, str] | None):
    """Question 6: the first read sees the sitting as it was, since the control has not committed yet, and the insert waits
    for its row. Catches the insert that trusts the first read: a Run would start after the end, a Submit in a locked
    sitting. The Submit that reached the server before End now counts all the same (D-392)."""
    user, sitting_id = seat()
    arrived = e2._clock.monotonic() if came_first else None
    with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(seeded.owner_url) as conn:
        conn.execute(f"UPDATE sittings SET {control} WHERE sitting_id = %s".encode(), (sitting_id,))  # noqa: S608
        future = pool.submit(e2.submit, user, replace(req, sitting_id=sitting_id, arrived=arrived),
                             spool(C if req is SUBMIT else PY))
        wait_until_waiting(seeded, 1, [future])
        assert not future.done(), "submit() never waited for the sitting's row"
        conn.commit()
        outcome = future.exception(30) or future.result()
    if expected is None:
        assert not isinstance(outcome, BaseException) and outcome.need_class == 1
    else:
        assert isinstance(outcome, ApiError) and (outcome.status, outcome.field, outcome.error) == expected
    accepted = 1 if expected is None else 0
    assert rows("SELECT count(*) FROM jobs") == [(accepted,)]
    assert len(list((tmp_path / "payloads").iterdir())) == accepted  # a refused one takes its folder with it
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants(settled=True)


def test_a_control_waits_for_the_submit_that_has_the_sitting(e2: E2Service, seeded: TempDb, spool: Spool,
                                                             monkeypatch: pytest.MonkeyPatch):
    """Section 15's FOR SHARE. Catches a sitting that is read without its lock in the insert's transaction: End now could
    commit between the check and the insert, and a Run would be queued in a sitting that nobody ends again."""
    user, sitting_id = seat()
    real, free = service.insert_job, []

    def insert(*args: Any) -> Any:
        with psycopg.connect(seeded.owner_url, autocommit=True) as probe:
            free.append(lockable(probe, "SELECT 1 FROM sittings WHERE sitting_id = %s FOR NO KEY UPDATE NOWAIT", sitting_id))
            free.append(lockable(probe, "SELECT 1 FROM lab_sessions WHERE lab_session_id = %s FOR NO KEY UPDATE NOWAIT", EXAM))
        return real(*args)

    monkeypatch.setattr(service, "insert_job", insert)
    e2.submit(user, replace(RUN, sitting_id=sitting_id), spool(PY))
    assert free == [False, True]  # the sitting waits, another student's control of the evaluation does not


# ---- when a Submit counts ----------------------------------------------------------------------------------------------

def _deadline(sitting_id: int) -> datetime:
    return rows("SELECT deadline FROM sittings WHERE sitting_id = %s", sitting_id)[0][0]


@pytest.mark.parametrize(("late_ms", "counts"), [(-1, True), (0, False), (1, False)])
def test_a_submit_counts_until_the_deadline_and_not_a_millisecond_longer(
        e2: E2Service, seeded: TempDb, spool: Spool, monkeypatch: pytest.MonkeyPatch, late_ms: int, counts: bool):
    """D-392. The arrival is given here; the database compares it. Catches <= for <, and a comparison of the moment in
    which the job is stored, which here is minutes after the deadline in every case."""
    user, sitting_id = seat()
    time_passes(seeded, EXAM, 6 * 3600)
    arrival = _deadline(sitting_id) + timedelta(milliseconds=late_ms)
    monkeypatch.setattr(service, "_arrival", lambda *_args: arrival)
    at, path = replace(SUBMIT, sitting_id=sitting_id), spool(C)
    if counts:
        assert e2.submit(user, at, path).need_class == 1
    else:
        assert refused(e2, user, at, path) == HAS_ENDED


def test_the_arrival_is_counted_back_on_the_databases_clock(e2: E2Service, seeded: TempDb, spool: Spool):
    """Section 20: deadlines are judged by the database's clock alone. arrived is the server's own; catches it taken for a
    time of day, subtracted the wrong way round, or left out: a Submit that waited 100 s before submit() for its turn
    counts when its exam ended 60 s ago, and does not when it ended 101 s ago. A Run never counts late."""
    clock = e2._clock
    for ended_s, counts in ((60, True), (101, False)):
        evaluation = make_evaluation(closes_s=1000)
        [(problem,)] = rows("SELECT problem_id FROM evaluation_problems WHERE lab_session_id = %s", evaluation)
        user, sitting_id = seat(evaluation)
        time_passes(seeded, evaluation, 1000 + ended_s)
        waited = replace(SUBMIT, sitting_id=sitting_id, problem_id=problem, arrived=clock.monotonic() - 100)
        assert refused(e2, user, replace(waited, workload_type="code_run"), spool(C)) == HAS_ENDED
        assert refused(e2, user, replace(waited, arrived=None), spool(C)) == HAS_ENDED  # it arrives now
        if counts:
            assert e2.submit(user, waited, spool(C)).state == "queued"
        else:
            assert refused(e2, user, waited, spool(C)) == HAS_ENDED
    assert_invariants(settled=True)


def test_a_submit_that_came_before_the_students_own_end_counts(e2: E2Service, seeded: TempDb, spool: Spool):
    """D-392: whatever ended the sitting. Catches a comparison with the deadline alone, by which a Submit sent an hour
    after the student pressed End would count too."""
    user, sitting_id = seat()
    at = replace(SUBMIT, sitting_id=sitting_id)
    before = e2._clock.monotonic()
    change(seeded, sitting_id, "ended_at = clock_timestamp(), end_reason = 'student'")
    assert refused(e2, user, at, spool(C)) == HAS_ENDED
    assert e2.submit(user, replace(at, arrived=before), spool(C)).need_class == 1
    change(seeded, sitting_id, LOCKED)
    assert refused(e2, user, replace(at, arrived=before), spool(C)) == IS_LOCKED  # a lock refuses at once
    assert_invariants(settled=True)


def test_a_run_with_samples_keeps_its_inputs_in_a_sitting(e2: E2Service, seeded: TempDb, spool: Spool, tmp_path: Path):
    """Section 7 inside a sitting: up to 5 inputs, each with its sample. Catches a Run of a sitting stored as a Submit is."""
    user, sitting_id = seat()
    inputs: Sequence[RunInput] = (RunInput(spool(b"1\n"), 1), RunInput(spool(b"2\n")))
    run = e2.submit(user, replace(RUN, sitting_id=sitting_id, inputs=tuple(inputs)), spool(PY))
    [(folder,)] = rows("SELECT payload_path FROM jobs WHERE job_id = %s", run.job_id)
    assert json.loads((tmp_path / folder / "inputs.json").read_bytes()) == [{"k": 1, "sample": 1}, {"k": 2, "sample": None}]
