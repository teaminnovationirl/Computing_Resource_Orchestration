"""Slice E2-8, step 7 (docs/plans/E2-8.md sections 3 and 7): a problem's Submits are judged again after its cases were fixed,
on real PostgreSQL. 100 jobs a transaction, one rejudge a problem at a time, and nothing of it in the students' way.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from app.common.db import Tx, tx
from app.common.errors import ApiError
from app.common.types import SubmitRequest, User
from app.e2_scheduling import E2Service, rejudge
from app.e4_monitoring.state import JobState, transition
from tests.helpers import (TempDb, advance, assert_invariants, assert_queue_is_the_queued_rows, crowd, job_history, job_state,
                           judged, later, logged, lose_commit_ack, make_evaluation, make_problem, make_user, sit)

TEACHER, PRACTICE = "FAC001", 8  # db/demo.sql's
SUBMIT = b"int main(void) { return 0; }\n"
UNFINISHED = (409, "an earlier rejudge of this problem is not finished: wait for it, or cancel it")
NOTHING_TO_CANCEL = (409, "no rejudge of this problem is under way")
Spool = Callable[[bytes], Path]


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def refused(call: Callable[[], object]) -> tuple[int, str]:
    with pytest.raises(ApiError) as caught:
        call()
    return caught.value.status, caught.value.error


def problem_of(evaluation: int) -> int:
    return rows("SELECT min(problem_id) FROM evaluation_problems WHERE lab_session_id = %s", evaluation)[0][0]


def judged_so_far(evaluation: int) -> list[int]:
    return [row[0] for row in rows("SELECT job_id FROM jobs WHERE lab_session_id = %s AND state = 'released' ORDER BY 1",
                                   evaluation)]


def submitted(e2: E2Service, spool: Spool, evaluation: int, kind: str = "code_eval") -> tuple[int, User, int]:
    """A Submit by a new student through submit(): its job, the student and the sitting."""
    user = User(make_user("student"), "student")
    sitting_id = sit(evaluation, user.user_id)
    return again(e2, spool, user, sitting_id, kind), user, sitting_id


def again(e2: E2Service, spool: Spool, user: User, sitting_id: int, kind: str = "code_eval") -> int:
    [(evaluation,)] = rows("SELECT lab_session_id FROM sittings WHERE sitting_id = %s", sitting_id)
    request = SubmitRequest(kind, problem_id=problem_of(evaluation), source_name="a.c", sitting_id=sitting_id)
    return e2.submit(user, request, spool(SUBMIT)).job_id


def moved(e2: E2Service, job_id: int, state: JobState) -> None:
    """The job in state, as the cycle and E1 bring it there: out of E2's queue first."""
    e2.queue.remove(job_id)
    advance(job_id, state)


def of(job_ids: list[int], columns: str) -> list[tuple[Any, ...]]:
    return rows(f"SELECT {columns} FROM jobs WHERE job_id = ANY(%s) ORDER BY job_id", job_ids)  # noqa: S608


def test_every_submit_of_the_problem_is_judged_again_100_a_transaction(e2: E2Service, seeded: TempDb, json_log: Path):
    """250 in three batches. Catches a job that is not its original's (student, sitting, file, language), one with the
    limits from before the problem was fixed, one of class 1 that holds up who still writes, a queue that misses them, and
    E2's lock held for a whole class."""
    evaluation = crowd(seeded, 125)
    originals, problem_id = judged(seeded, evaluation, 2), problem_of(evaluation)
    with tx("E1") as t:
        t.execute("UPDATE problems SET time_limit_ms = 2000, memory_limit_mib = 300 WHERE problem_id = %s", (problem_id,))
    seeded.stubs.hub.events.clear()
    made = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert made == sorted(made) and len(made) == 250
    assert [row[0] for row in of(made, "rejudge_of")] == originals
    same = "user_id, type_code, lab_session_id, sitting_id, problem_id, payload_path, language"
    assert of(made, same) == of(originals, same)
    # 1 compile of 10 s, no case, 2 s of allowance and 2 s: the problem of make_evaluation() has no cases
    limits = {(1000, 300, 0, 3, "queued", row[6]) for row in of(made, "1,1,1,1,1,1,time_limit_s")}
    assert set(of(made, "cpu_millicores, ram_mib, vram_mib, need_class, state::text, time_limit_s")) == limits
    assert [line["inserted"] for line in logged(json_log, "rejudged")] == [100, 100, 50]
    assert_queue_is_the_queued_rows(e2.queue)
    events = [event for event in seeded.stubs.hub.events if event["type"] == "job_state"]
    assert [(event["job_id"], event["rejudge_of"]) for event in events] == list(zip(made, originals, strict=True))
    assert all(event["sitting_id"] and event["state"] == "queued" for event in events) and e2.wake.is_set()
    assert rows("SELECT actor_id, detail -> 'problem_id', detail #> '{answer,count}' FROM evaluation_events "
                "WHERE lab_session_id = %s AND kind = 'rejudge'", evaluation) == [(TEACHER, problem_id, 250)]
    assert job_history(made[0]) == [(None, "queued", "E2", "judged again")]
    assert_invariants()


def test_the_time_limit_follows_the_problems_cases_and_each_language(e2: E2Service, seeded: TempDb, spool: Spool):
    """Catches a rejudge that is killed before its last case, since a case was added: the limit is a new Submit's."""
    problem_id = make_problem(10)
    [(owner,)] = rows("SELECT created_by FROM problems WHERE problem_id = %s", problem_id)
    evaluation = make_evaluation(problems=((problem_id, 100),), owner=owner)
    first, user, sitting_id = submitted(e2, spool, evaluation)
    advance(first, "released")
    fresh = again(e2, spool, user, sitting_id)
    [job_id] = e2.rejudge(evaluation, problem_of(evaluation), TEACHER, uuid4())
    limits = "cpu_millicores, ram_mib, vram_mib, time_limit_s"
    assert of([job_id], limits) == of([fresh], limits)


def test_only_what_was_judged_with_the_old_cases_is_judged_again(e2: E2Service, seeded: TempDb, spool: Spool):
    """Catches a Submit that still waits, and meets the new cases anyway, judged twice; one that its student took back
    before it ran; a Run; another problem's; another evaluation's; and a rejudge of a rejudge (EV006)."""
    evaluation, other = make_evaluation(owner=TEACHER), make_evaluation(owner=TEACHER)
    problem_id = problem_of(evaluation)
    waits, running, done, failed, stopped, taken_back = (submitted(e2, spool, evaluation)[0] for _ in range(6))
    steps: list[tuple[int, JobState]] = [(running, "running"), (done, "released"), (failed, "failed"), (stopped, "running")]
    for job_id, state in steps:
        moved(e2, job_id, state)
    with tx("E1") as t:
        transition(t, stopped, "cancelled", "E1", "the sandbox failed to start")
    assert e2.cancel_queued(taken_back, TEACHER)
    a_run = submitted(e2, spool, evaluation, "code_run")[0]
    advance(a_run, "released")
    elsewhere = submitted(e2, spool, other)[0]
    advance(elsewhere, "released")
    made = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert [row[0] for row in of(made, "rejudge_of")] == sorted([running, done, failed, stopped])
    for job_id in made:
        advance(job_id, "released")
    second = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert [row[0] for row in of(second, "rejudge_of")] == sorted([running, done, failed, stopped])
    assert job_state(waits) == "queued"


def test_a_student_goes_on_submitting_beside_a_rejudge(e2: E2Service, seeded: TempDb, spool: Spool):
    """Catches the planted bug: a rejudge that counts as its student's active job refuses them every Submit until the whole
    class has been judged again."""
    evaluation = make_evaluation(owner=TEACHER)
    first, user, sitting_id = submitted(e2, spool, evaluation)
    advance(first, "released")
    [job_id] = e2.rejudge(evaluation, problem_of(evaluation), TEACHER, uuid4())
    assert e2.active_job(user, "code_eval") is None and e2.active_job(user, "code_run") is None
    mine = again(e2, spool, user, sitting_id)
    assert (job_state(job_id), job_state(mine)) == ("queued", "queued")
    assert_invariants()


def stopped_after(monkeypatch: pytest.MonkeyPatch, batches: int, call: Callable[[], object]) -> None:
    """call() in a server that stops after so many batches."""
    real, done = rejudge._batch, []  # noqa: SLF001

    def until(*args: Any) -> Any:
        if len(done) == batches:
            raise RuntimeError("the server stops")
        done.append(1)
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(rejudge, "_batch", until)
        with pytest.raises(RuntimeError, match="the server stops"):
            call()


def test_a_repeat_after_a_stop_goes_on_where_it_was(e2: E2Service, seeded: TempDb, spool: Spool,
                                                    monkeypatch: pytest.MonkeyPatch):
    """Catches half a class judged again, a Submit judged twice, one that waited when the rejudge began and has met the new
    cases by now, and another rejudge that begins meanwhile."""
    evaluation = crowd(seeded, 150)
    problem_id, request_id = problem_of(evaluation), uuid4()
    judged(seeded, evaluation)
    waiting, user, sitting_id = submitted(e2, spool, evaluation)
    originals = judged_so_far(evaluation)
    stopped_after(monkeypatch, 1, lambda: e2.rejudge(evaluation, problem_id, TEACHER, request_id))
    moved(e2, waiting, "released")
    assert rows("SELECT count(*) FROM jobs WHERE rejudge_of IS NOT NULL") == [(100,)]
    assert refused(lambda: e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == UNFINISHED
    made = e2.rejudge(evaluation, problem_id, TEACHER, request_id)
    assert [row[0] for row in of(made, "rejudge_of")] == originals and len(made) == 150
    assert e2.rejudge(evaluation, problem_id, TEACHER, request_id) == made
    assert waiting not in originals and again(e2, spool, user, sitting_id) not in made
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants()


def test_a_lost_answer_judges_nobody_twice(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch):
    evaluation = crowd(seeded, 120)
    originals, problem_id, request_id = judged(seeded, evaluation), problem_of(evaluation), uuid4()
    for _ in range(2):  # of the first batch, then of the second
        with monkeypatch.context() as patch:
            lose_commit_ack(patch, rejudge, psycopg.OperationalError("the connection is gone"))
            with pytest.raises(psycopg.OperationalError):
                e2.rejudge(evaluation, problem_id, TEACHER, request_id)
    made = e2.rejudge(evaluation, problem_id, TEACHER, request_id)
    assert [row[0] for row in of(made, "rejudge_of")] == originals
    e2.rebuild()  # the queue learns of jobs whose COMMIT answer was lost at the next resync (D-106)
    assert_queue_is_the_queued_rows(e2.queue)


def test_one_rejudge_of_a_problem_at_a_time(e2: E2Service, seeded: TempDb):
    """Until the last job of the first has ended. Its request then still gets its own jobs, not the second one's."""
    evaluation = crowd(seeded, 3)
    judged(seeded, evaluation)
    problem_id, request_id = problem_of(evaluation), uuid4()
    first = e2.rejudge(evaluation, problem_id, TEACHER, request_id)
    for job_id in first:
        assert refused(lambda: e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == UNFINISHED
        advance(job_id, "released")
    second = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert len(second) == 3 and set(second).isdisjoint(first)
    assert e2.rejudge(evaluation, problem_id, TEACHER, request_id) == first


def test_a_cancel_takes_what_still_waits(e2: E2Service, seeded: TempDb, json_log: Path):
    """50 a transaction. Catches a job that is judged all the same, one that runs and is torn down, a repeat that says
    another number, and one that comes late and takes the next rejudge's jobs."""
    evaluation = crowd(seeded, 120)
    judged(seeded, evaluation)
    problem_id, request_id, first_id = problem_of(evaluation), uuid4(), uuid4()
    assert refused(lambda: e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4())) == NOTHING_TO_CANCEL
    made = e2.rejudge(evaluation, problem_id, TEACHER, first_id)
    moved(e2, made[0], "running")
    e2.wake.clear()
    assert e2.cancel_rejudge(evaluation, problem_id, TEACHER, request_id) == 119
    assert [line["cancelled"] for line in logged(json_log, "rejudge_cancelled")] == [50, 50, 19]
    assert job_state(made[0]) == "running" and len(e2.queue) == 0 and e2.wake.is_set()
    assert job_history(made[1])[-1] == ("queued", "cancelled", "E2", "the rejudge was cancelled")
    assert e2.rejudge(evaluation, problem_id, TEACHER, first_id) == made  # the repeat of a cancelled one inserts nothing
    assert refused(lambda: e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4())) == NOTHING_TO_CANCEL
    assert refused(lambda: e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == UNFINISHED
    with tx("E1") as t:
        transition(t, made[0], "completed", "E1", "judged")
    second = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert e2.cancel_rejudge(evaluation, problem_id, TEACHER, request_id) == 119
    assert {row[0] for row in of(second, "state::text")} == {"queued"}
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants()


@pytest.mark.parametrize("batches", [0, 1])
def test_a_cancel_that_was_cut_off_is_finished_by_the_next_press(e2: E2Service, seeded: TempDb,
                                                                 monkeypatch: pytest.MonkeyPatch, batches: int):
    """The server stops after the cancel's event, or after its first 50 jobs. The teacher's page has forgotten the request
    and sends a new one. Catches a 409 that says no rejudge is under way while the rest of its jobs wait to be judged."""
    evaluation = crowd(seeded, 120)
    judged(seeded, evaluation)
    problem_id, request_id = problem_of(evaluation), uuid4()
    made = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    real, done = rejudge._take_back, []  # noqa: SLF001

    def until(*args: Any) -> Any:
        if len(done) == batches:
            raise RuntimeError("the server stops")
        done.append(1)
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(rejudge, "_take_back", until)
        with pytest.raises(RuntimeError, match="the server stops"):
            e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert refused(lambda: e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == UNFINISHED
    for _ in range(2):
        assert e2.cancel_rejudge(evaluation, problem_id, TEACHER, request_id) == 120
    assert {row[0] for row in of(made, "state::text")} == {"cancelled"} and len(e2.queue) == 0
    assert refused(lambda: e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4())) == NOTHING_TO_CANCEL
    assert len(e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == 120
    assert_queue_is_the_queued_rows(e2.queue)
    assert_invariants()


def test_a_cancel_between_two_batches_ends_the_rejudge(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch):
    """Question 6. Catches the second hundred that comes after the cancel has looked."""
    evaluation = crowd(seeded, 250)
    judged(seeded, evaluation)
    problem_id = problem_of(evaluation)
    real, batches = rejudge._batch, []  # noqa: SLF001

    def overtaken(*args: Any) -> Any:
        batches.append(1)
        if len(batches) == 2:
            assert e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4()) == 100
        return real(*args)

    monkeypatch.setattr(rejudge, "_batch", overtaken)
    made = e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert len(made) == 100 and {row[0] for row in of(made, "state::text")} == {"cancelled"}
    assert rows("SELECT count(*) FROM jobs WHERE state = 'queued'") == [(0,)] and len(e2.queue) == 0
    monkeypatch.undo()
    assert len(e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == 250  # and the next one begins


def test_the_originals_file_stays(e2: E2Service, seeded: TempDb, spool: Spool, tmp_path: Path):
    """Both jobs name one payload. Catches a cancel or an end that removes what the original, and the next rejudge, need."""
    evaluation = make_evaluation(owner=TEACHER)
    first, _, _ = submitted(e2, spool, evaluation)
    advance(first, "released")
    [(payload_path,)] = of([first], "payload_path")
    problem_id = problem_of(evaluation)
    e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
    e2.cancel_rejudge(evaluation, problem_id, TEACHER, uuid4())
    assert (tmp_path / payload_path / "prog.c").read_bytes() == SUBMIT


def test_it_comes_after_the_end_and_after_the_cases_are_out(e2: E2Service, seeded: TempDb):
    """Section 13: outside the deadline. Cases are often found wrong by who reads them afterwards."""
    evaluation = crowd(seeded, 2)
    judged(seeded, evaluation)
    problem_id = problem_of(evaluation)
    later(seeded, evaluation, 7200)
    e2.release_evaluation(evaluation, None, True, TEACHER, uuid4())
    assert len(e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == 2


def test_2000_are_the_most_and_the_count_comes_before_the_first_insert(e2: E2Service, seeded: TempDb):
    evaluation = crowd(seeded, 87)
    judged(seeded, evaluation, 23)  # 2,001
    problem_id = problem_of(evaluation)
    assert refused(lambda: e2.rejudge(evaluation, problem_id, TEACHER, uuid4())) == (
        409, "has more than 2000 Submits: one rejudge judges 2000 at most")
    assert rows("SELECT count(*) FROM jobs WHERE rejudge_of IS NOT NULL") == [(0,)]
    assert rows("SELECT count(*) FROM evaluation_events WHERE kind = 'rejudge'") == [(0,)]


def test_a_batch_costs_as_many_statements_as_one_job(e2: E2Service, seeded: TempDb, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget (D-156): E2's lock is held for a batch, so it must not grow by a round trip a job."""
    asked: list[str] = []
    real = Tx.execute

    def counted(t: Tx, query: Any, params: Any = None) -> Any:
        asked.append(str(query))
        return real(t, query, params)

    costs = []
    for count in (1, 99):
        evaluation = crowd(seeded, count)
        judged(seeded, evaluation)
        problem_id = problem_of(evaluation)
        with monkeypatch.context() as patch:
            patch.setattr(Tx, "execute", counted)
            asked.clear()
            e2.rejudge(evaluation, problem_id, TEACHER, uuid4())
            costs.append(len(asked))
    assert costs[0] == costs[1] <= 20


def test_what_cannot_be_judged_again_is_refused(e2: E2Service, seeded: TempDb):
    evaluation = crowd(seeded, 1)
    problem_id = problem_of(evaluation)

    def asked(number: int, problem: int, request_id: UUID | None = None) -> tuple[int, str]:
        return refused(lambda: e2.rejudge(number, problem, TEACHER, request_id or uuid4()))

    assert asked(999999, problem_id) == (404, "not found")
    assert asked(evaluation, 999999) == (404, "is not in this evaluation")
    assert asked(PRACTICE, 13) == (409, "this is for a lab evaluation only")
    assert asked(evaluation, problem_id) == (409, "no Submit of this problem has been judged")
    judged(seeded, evaluation)
    with tx("E2") as t:
        t.execute("UPDATE workload_types SET max_time_limit_s = 1 WHERE type_code = 'code_eval'")
    assert asked(evaluation, problem_id) == (409, "needs more memory or time than this server gives a Submit")
    used = uuid4()
    e2.extend(evaluation, 60, TEACHER, used)
    assert asked(evaluation, problem_id, used) == (409, "was used for another control")
