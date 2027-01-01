"""A rejudge (slice E2-8, PRODUCT_SPEC section 13; docs/plans/E2-8.md section 3): once the cases of a problem were fixed, every
Submit of it that an evaluation's students sent is judged again, by a new job on the same file. E2Service inherits Rejudge.

A job of it is the teacher's: class 3, so it holds up nobody who writes, and outside its student's limits and the deadline.
They go in BATCH a transaction, each under E2's lock and then the evaluation's row, so Submits go on between two of them.
The first transaction writes the event with what the others go by: how many Submits there are, its first new job, and where
the jobs' history ended. By these a request that is sent again goes on where it stopped, judges no Submit twice, and leaves
out one that still waited at the beginning, which meets the new cases anyway.
"""
from __future__ import annotations

import threading
from contextlib import AbstractContextManager
from functools import partial
from typing import TYPE_CHECKING, Any, Final, LiteralString, NamedTuple
from uuid import UUID

from app.common.db import Tx, assert_outside_tx, retrying, tx
from app.common.errors import ApiError
from app.common.types import Language, QueueEntry, Vector
from app.config import Config
from app.e2_scheduling.controls import did, earlier, only_lab, only_published, run_control, settle
from app.e2_scheduling.queue import JobQueue
from app.e2_scheduling.sittings import push
from app.e2_scheduling.validation import LANGUAGE_OF, FileName, Problem, judge_profile
from app.e4_monitoring.state import clear_actor, set_actor

BATCH: Final = 100            # jobs inserted a transaction
CANCEL_BATCH: Final = 50
MOST: Final = 2000            # Submits a rejudge
NEED_CLASS: Final = 3
CANCELLED: Final = "the rejudge was cancelled"  # the reason in the jobs' history, by which they are counted
_FILE_OF: Final[dict[Language, FileName]] = {language: name for name, language in LANGUAGE_OF.items()
                                                  if name != "payload.zip"}  # a Submit's file

_PROBLEM: Final = (
    "SELECT p.time_limit_ms, p.memory_limit_mib, (SELECT count(*) FROM test_cases c WHERE c.problem_id = p.problem_id), "
    "(SELECT max_time_limit_s FROM workload_types WHERE type_code = 'code_eval') "
    "FROM evaluation_problems e JOIN problems p USING (problem_id) WHERE e.lab_session_id = %s AND e.problem_id = %s")
# The Submits that had left the queue when the rejudge began: whoever was allocated by then met the old cases
_ORIGINALS: Final = (
    "SELECT o.job_id, o.user_id, o.sitting_id, o.payload_path, o.language FROM jobs o WHERE o.lab_session_id = %(id)s "
    "AND o.problem_id = %(problem)s AND o.type_code = 'code_eval' AND o.rejudge_of IS NULL AND o.job_id > %(after)s "
    "AND EXISTS (SELECT 1 FROM job_state_history h WHERE h.job_id = o.job_id AND h.to_state = 'allocated' "
    "AND h.event_id <= %(history)s) ORDER BY o.job_id LIMIT %(limit)s")
_HISTORY: Final = "SELECT coalesce(max(event_id), 0) FROM job_state_history"
_COUNT: Final = "SELECT count(*), array_agg(DISTINCT language) FROM (" + _ORIGINALS + ") o"  # noqa: S608 (constants only)
_INSERT: Final = (
    "INSERT INTO jobs (user_id, type_code, lab_session_id, sitting_id, problem_id, rejudge_of, "  # noqa: S608 (the same)
    "cpu_millicores, ram_mib, "
    "vram_mib, time_limit_s, need_class, payload_path, language) "
    "SELECT o.user_id, 'code_eval', %(id)s, o.sitting_id, %(problem)s, o.job_id, %(cpu)s, %(ram)s, 0, l.seconds, %(class)s, "
    "o.payload_path, o.language FROM (" + _ORIGINALS + ") o "
    "JOIN unnest(%(languages)s::text[], %(seconds)s::integer[]) AS l (language, seconds) USING (language) ORDER BY o.job_id "
    "RETURNING job_id, user_id, sitting_id, rejudge_of, submitted_at")
# The problem's rejudges, the newest first: what its event says of it, and whether it was cancelled
_REJUDGES: Final = (
    "SELECT (e.detail #>> '{answer,first}')::bigint, (e.detail #>> '{answer,count}')::integer, EXISTS "
    "(SELECT 1 FROM evaluation_events c WHERE c.lab_session_id = e.lab_session_id AND c.sitting_id IS NULL "
    "AND c.kind = 'rejudge_cancelled' AND c.detail #> '{answer,first}' = e.detail #> '{answer,first}') "
    "FROM evaluation_events e WHERE e.lab_session_id = %s AND e.sitting_id IS NULL AND e.kind = 'rejudge' "
    "AND e.detail -> 'problem_id' = to_jsonb(%s::bigint) ORDER BY e.event_id DESC")
_UNDER_WAY: Final = (
    "SELECT count(*) FILTER (WHERE job_id >= %(first)s), count(*) FILTER (WHERE state IN ('queued', 'admitted', "
    "'allocated', 'running')), count(*) FILTER (WHERE job_id >= %(first)s AND state = 'queued') FROM jobs "
    "WHERE lab_session_id = %(id)s AND problem_id = %(problem)s AND rejudge_of IS NOT NULL")
_JOBS: Final = ("FROM jobs j WHERE j.lab_session_id = %(id)s AND j.problem_id = %(problem)s AND j.rejudge_of IS NOT NULL "
                "AND j.job_id >= %(first)s AND (%(next)s::bigint IS NULL OR j.job_id < %(next)s) ")
_MADE: Final = "SELECT j.job_id, j.rejudge_of " + _JOBS + "ORDER BY j.job_id"
_WAITING: Final = ("SELECT j.job_id, j.type_code, j.payload_path " + _JOBS + "AND j.state = 'queued' ORDER BY j.job_id "
                   "LIMIT %(limit)s FOR UPDATE")
_TAKEN: Final = (
    "SELECT count(*) " + _JOBS +  # noqa: S608 (the same)
    "AND EXISTS (SELECT 1 FROM job_state_history h WHERE h.job_id = j.job_id "
    "AND h.to_state = 'cancelled' AND h.reason = %(reason)s)")


class _Asked(NamedTuple):
    lab_session_id: int
    problem_id: int
    by: str
    request_id: UUID


class _Span(NamedTuple):
    """The jobs of one rejudge of a problem: from its first to before the next one's. One comes after the other has ended."""
    first: int
    submits: int         # that it judges
    cancelled: bool
    next: int | None     # the first job of the rejudge after it


class Rejudge:
    """The rejudge's part of E2Port."""

    if TYPE_CHECKING:  # E2Service's, which inherits this
        queue: JobQueue
        wake: threading.Event
        _config: Config

        def _holding(self, event: str, refusals: tuple[type[Exception], ...] = ..., warn_on: tuple[str, ...] = ...,
                     **fields: object) -> AbstractContextManager[dict[str, object]]: ...
        def _cancel_in(self, t: Tx, job_id: int, reason: str, type_code: str, payload_path: str) -> None: ...
        def _allocatable(self, t: Tx) -> Vector: ...

    def rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> list[int]:
        """Every Submit of the problem in this lab evaluation that met the old cases gets a new job with the problem's
        limits as they are now; their job_ids. ApiError 404 for a problem that is not in it, 409 when no Submit has been
        judged, for more than MOST, and while an earlier rejudge of the problem has jobs to insert or to judge. The same
        request again goes on where it stopped."""
        assert_outside_tx("e2.rejudge")
        asked = _Asked(lab_session_id, problem_id, by, request_id)
        while True:
            with self._holding("rejudged", refusals=(ApiError,), lab_session_id=lab_session_id, problem_id=problem_id,
                               by=by) as line:
                inserted = retrying(partial(_batch, self, asked))
                line.update(outcome="inserted", inserted=inserted)
            if inserted < BATCH:
                return retrying(partial(_made, asked))

    def cancel_rejudge(self, lab_session_id: int, problem_id: int, by: str, request_id: UUID) -> int:
        """The newest rejudge of the problem inserts no further job, and those that wait are cancelled; one that runs is
        judged to its end. How many were cancelled. ApiError 409 when none is under way. A cancel that was cut off is
        finished by the same request, or by the next one."""
        span = run_control("cancel_rejudge", partial(_cancel, _Asked(lab_session_id, problem_id, by, request_id)))
        while True:
            with self._holding("rejudge_cancelled", lab_session_id=lab_session_id, problem_id=problem_id, by=by) as line:
                cancelled = retrying(partial(_take_back, self, lab_session_id, problem_id, span))
                line.update(outcome="cancelled", cancelled=cancelled)
            if cancelled < CANCEL_BATCH:
                return retrying(partial(_taken, lab_session_id, problem_id, span))

    def _queued(self, t: Tx, jobs: list[tuple[Any, ...]], vector: Vector) -> None:
        """After the COMMIT: each job into the queue, then its event, as submit() does it; then the loop is woken."""
        for job_id, user_id, sitting_id, original, submitted_at in jobs:
            t.after_commit(partial(self.queue.push, QueueEntry(job_id, user_id, NEED_CLASS, submitted_at, vector)))
            t.after_commit(partial(push, {"type": "job_state", "job_id": job_id, "user_id": user_id, "state": "queued",
                                          "reason": "judged again", "at": submitted_at.isoformat(), "sitting_id": sitting_id,
                                          "rejudge_of": original}))
        t.after_commit(self.wake.set)


def _batch(service: Rejudge, asked: _Asked) -> int:
    """One transaction of rejudge(), under E2's lock: the event with the first BATCH jobs, or the next BATCH. How many it
    inserted: fewer when nothing is left, 0 after a cancel."""
    number, problem_id, by, request_id = asked
    with tx("E2") as t:
        it = settle(t, number)
        only_lab(it)
        about = {"problem_id": problem_id}
        begun = earlier(t, it, "rejudge", request_id, about)
        problem, most_s = _problem(t, asked)
        which: dict[str, Any] = {"id": number, "problem": problem_id, "after": 0, "limit": BATCH}
        count = 0
        if begun is None:
            only_published(it)
            if _under_way(t, asked) is not None:
                raise ApiError(409, "an earlier rejudge of this problem is not finished: wait for it, or cancel it")
            which["history"] = _one(t, _HISTORY)[0]
            count = _countable(t, service, which, problem, most_s)
        else:
            span = _span(t, asked, begun["first"])
            if span.cancelled or span.next is not None:
                return 0
            which |= {"history": begun["history"], "after": _jobs_of(t, asked, span)[-1][1]}
        vector, _ = judge_profile("prog.c", problem, service._config)  # noqa: SLF001 (this module's own)
        limits = {language: judge_profile(name, problem, service._config)[1] for language, name in _FILE_OF.items()}  # noqa: SLF001
        set_actor(t, "E2", "judged again")
        jobs = sorted(t.execute(_INSERT, which | {
            "cpu": vector.cpu_millicores, "ram": vector.ram_mib, "class": NEED_CLASS, "languages": list(limits),
            "seconds": list(limits.values())}).fetchall())
        clear_actor(t)
        if begun is None:
            did(t, it, "rejudge", by, request_id, about, {"count": count, "first": jobs[0][0], "history": which["history"]})
        service._queued(t, jobs, vector)  # noqa: SLF001
        return len(jobs)


def _problem(t: Tx, asked: _Asked) -> tuple[Problem, int]:
    """The evaluation's problem as it is now, and the longest that a Submit may take on this server."""
    row = t.execute(_PROBLEM, (asked.lab_session_id, asked.problem_id)).fetchone()
    if row is None:
        raise ApiError(404, "is not in this evaluation", "problem_id")
    return Problem(row[0], row[1], row[2]), row[3]


def _countable(t: Tx, service: Rejudge, which: dict[str, Any], problem: Problem, most_s: int) -> int:
    """How many Submits there are to judge again, before the first insert; ApiError 409 for none, for too many, and for
    limits that no Submit would get either."""
    count, languages = _one(t, _COUNT, which | {"limit": MOST + 1})
    if count == 0:
        raise ApiError(409, "no Submit of this problem has been judged", "problem_id")
    if count > MOST:
        raise ApiError(409, f"has more than {MOST} Submits: one rejudge judges {MOST} at most", "problem_id")
    most = service._allocatable(t)  # noqa: SLF001
    for language in languages:
        vector, seconds = judge_profile(_FILE_OF[language], problem, service._config)  # noqa: SLF001
        if seconds > most_s or vector.ram_mib > most.ram_mib or vector.cpu_millicores > most.cpu_millicores:
            raise ApiError(409, "needs more memory or time than this server gives a Submit", "problem_id")
    return count


def _spans(t: Tx, asked: _Asked) -> list[_Span]:
    """The problem's rejudges, the newest first."""
    spans: list[_Span] = []
    for first, submits, cancelled in t.execute(_REJUDGES, (asked.lab_session_id, asked.problem_id)).fetchall():
        spans.append(_Span(first, submits, cancelled, spans[-1].first if spans else None))
    return spans


def _span(t: Tx, asked: _Asked, first: int) -> _Span:
    return next(span for span in _spans(t, asked) if span.first == first)


def _under_way(t: Tx, asked: _Asked, to_cancel: bool = False) -> _Span | None:
    """The newest rejudge of the problem, if it has jobs left to insert or to judge. One that was cancelled counts while a
    job of it runs; to_cancel, while one waits: then its cancel was cut off after the event."""
    newest = next(iter(_spans(t, asked)), None)
    if newest is None:
        return None
    inserted, active, waiting = _one(t, _UNDER_WAY, {"first": newest.first, "id": asked.lab_session_id,
                                                     "problem": asked.problem_id})
    if newest.cancelled:
        return newest if (waiting if to_cancel else active) > 0 else None
    return newest if active > 0 or inserted < newest.submits else None


def _jobs_of(t: Tx, asked: _Asked, span: _Span) -> list[tuple[int, int]]:
    """Its jobs and their originals, in the order of both."""
    return t.execute(_MADE, {"id": asked.lab_session_id, "problem": asked.problem_id, "first": span.first,
                             "next": span.next}).fetchall()


def _made(asked: _Asked) -> list[int]:
    with tx("E2") as t:
        row = _one(t, "SELECT (detail #>> '{answer,first}')::bigint FROM evaluation_events WHERE lab_session_id = %s "
                      "AND request_id = %s", (asked.lab_session_id, asked.request_id))
        return [job_id for job_id, _ in _jobs_of(t, asked, _span(t, asked, row[0]))]


def _cancel(asked: _Asked) -> _Span:
    """The event alone, by which no further batch is inserted: a batch that comes now waits for this transaction."""
    number, problem_id, by, request_id = asked
    with tx("E2") as t:
        it = settle(t, number)
        only_lab(it)
        about = {"problem_id": problem_id}
        done = earlier(t, it, "rejudge_cancelled", request_id, about)
        if done is not None:
            return _span(t, asked, done["first"])
        span = _under_way(t, asked, to_cancel=True)
        if span is None:
            raise ApiError(409, "no rejudge of this problem is under way", "problem_id")
        did(t, it, "rejudge_cancelled", by, request_id, about, {"first": span.first})
        return span


def _take_back(service: Rejudge, lab_session_id: int, problem_id: int, span: _Span) -> int:
    with tx("E2") as t:
        waiting = t.execute(_WAITING, {"id": lab_session_id, "problem": problem_id, "first": span.first, "next": span.next,
                                       "limit": CANCEL_BATCH}).fetchall()
        for job_id, type_code, payload_path in waiting:
            service._cancel_in(t, job_id, CANCELLED, type_code, payload_path)  # noqa: SLF001
        if waiting:
            t.after_commit(service.wake.set)  # the head of the queue may have been one of them
        return len(waiting)


def _taken(lab_session_id: int, problem_id: int, span: _Span) -> int:
    with tx("E2") as t:
        return _one(t, _TAKEN, {"id": lab_session_id, "problem": problem_id, "first": span.first, "next": span.next,
                                "reason": CANCELLED})[0]


def _one(t: Tx, query: LiteralString, params: Any = None) -> tuple[Any, ...]:
    """The one row of a query that always has one."""
    row = t.execute(query, params).fetchone()
    if row is None:
        raise RuntimeError("the query gave no row")
    return row
