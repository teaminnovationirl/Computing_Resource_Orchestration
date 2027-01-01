"""New evaluations and their publication (slice E2-8, PRODUCT_SPEC sections 11, 13 and 14; D-389, D-391). create() writes a
draft, all of it or nothing, and publish() opens it to its students. scripts/add_evaluation.py is their command line until
X-3's pages call them. Every refusal is an ApiError that names the field and says why in a teacher's words; whoever else
writes these tables, EV001, EV003 and EV005 of db/schema.sql hold.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Final
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.common.db import Tx, assert_outside_tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log

EXAM: Final = "exam"          # a lab evaluation: a class sits it together, inside its window
PRACTICE: Final = "practice"  # each student starts it when they like, as often as they like
TITLE_MAX: Final = 200
PROBLEMS_MAX: Final = 20
POINTS_MAX: Final = 1000
CLASSES_MAX: Final = 10  # proposal (D-388)
YEARS: Final = range(2000, 2101)  # of a window: another one is a slip, and not every date can be shown in local time
EXAM_LONGEST: Final = timedelta(hours=6)  # an extension may go past it once the exam is published
DURATION_S: Final = (300, 21600)          # of a practice sitting
LANGUAGES: Final = ("c", "cpp", "java", "py")
SCORINGS: Final = ("partial", "all_or_nothing")
NOT_FOUND: Final = "not found"

_PERSON: Final = 'SELECT user_id, role FROM users WHERE upper(user_id COLLATE "C") = upper(%s COLLATE "C")'
_NOT_THEIR_CLASSES: Final = ("SELECT named FROM unnest(%s::bigint[]) named WHERE NOT EXISTS "
                             "(SELECT 1 FROM classes WHERE class_id = named AND faculty_id = %s) ORDER BY named LIMIT 1")
_NOT_THEIR_PROBLEMS: Final = ("SELECT named FROM unnest(%s::bigint[]) named WHERE NOT EXISTS (SELECT 1 FROM problems "
                              "WHERE problem_id = named AND (created_by = %s OR (%s AND visibility = 'bank'))) "
                              "ORDER BY named LIMIT 1")
_DRAFT: Final = (
    "INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at, duration_s, scoring, roster_only, ip_range, "
    "results_held) SELECT %(owner)s, %(kind)s, %(title)s, w.opens_at, coalesce(%(closes_at)s, w.opens_at + interval '10 years'), "
    "%(duration_s)s, %(scoring)s, %(roster_only)s, %(ip_range)s, %(results_held)s "
    "FROM (SELECT coalesce(%(opens_at)s, clock_timestamp()) AS opens_at) w RETURNING lab_session_id")
# In the order of problem_id, whatever their positions: EV003 takes one lock a problem, and so does E1's
# publish_problems(), so whoever takes several takes them in this one order (D-391)
_PROBLEMS: Final = ("INSERT INTO evaluation_problems (lab_session_id, problem_id, position, points) "
                    "SELECT %s, p.problem_id, p.position, p.points FROM unnest(%s::bigint[], %s::integer[]) "
                    "WITH ORDINALITY AS p (problem_id, points, position) ORDER BY p.problem_id")
_LANGUAGES: Final = "INSERT INTO evaluation_languages (lab_session_id, language) SELECT %s, unnest(%s::text[])"
_CLASSES: Final = "INSERT INTO evaluation_classes (lab_session_id, class_id) SELECT %s, unnest(%s::bigint[])"
_TO_PUBLISH: Final = ("SELECT s.status, s.closes_at <= clock_timestamp() FROM lab_sessions s WHERE s.lab_session_id = %s "
                      "AND (s.faculty_id = %s OR %s) FOR NO KEY UPDATE")
_PUBLISH: Final = "UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = %s"
_EVENT: Final = ("INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail, request_id) "
                 "VALUES (%s, %s, %s, %s, %s, %s)")


@dataclass(frozen=True)
class NewEvaluation:
    """What a teacher sets up. opens_at and closes_at carry their UTC offset; a practice evaluation may have neither and is
    then open from its creation for 10 years. It is for the classes it names, unless open_to_all (R4)."""
    kind: str
    title: str
    opens_at: datetime | None
    closes_at: datetime | None
    problems: tuple[tuple[int, int], ...]  # (problem_id, points), in the order the students see
    languages: tuple[str, ...]
    classes: tuple[int, ...] = ()
    open_to_all: bool = False
    duration_s: int | None = None  # of a practice sitting; an exam ends with its window
    scoring: str = "partial"
    ip_range: str | None = None
    results_held: bool = False


def create(owner: str, new: NewEvaluation) -> int:
    """The new draft's number. It belongs to the teacher owner, whatever the capitals of their ID here, and holds their
    own problems and classes, a practice one also problems of the bank. ApiError 400 for a mistake, 409 when a problem
    may not be in it now (EV003), and nothing is written."""
    assert_outside_tx("e2.create")
    _check(new)
    lab_session_id, faculty_id = retrying(partial(_create, owner, new))
    log.info("evaluation_created", engine="E2", lab_session_id=lab_session_id, user_id=faculty_id, kind=new.kind,
             problems=len(new.problems), classes=len(new.classes), open_to_all=_for_all(new))
    return lab_session_id


def publish(lab_session_id: int, by: str) -> None:
    """The draft becomes joinable inside its window. by is its teacher or an administrator; for anybody else it does not
    exist (ApiError 404). 409 when nobody could sit it: cancelled, over, or without what EV005 asks for. A repeat changes
    nothing."""
    assert_outside_tx("e2.publish")
    actor = retrying(partial(_publish, lab_session_id, by))
    if actor is not None:
        log.info("evaluation_published", engine="E2", lab_session_id=lab_session_id, user_id=actor)


def record(t: Tx, lab_session_id: int, kind: str, actor: str | None, sitting_id: int | None = None,
           request_id: UUID | None = None, **detail: Any) -> None:
    """One line of the evaluation's history, in the transaction that does what it says; actor None is the server. A control's
    has the request_id that asked for it."""
    t.execute(_EVENT, (lab_session_id, sitting_id, actor, kind, Jsonb(detail), request_id))


# ---- create() --------------------------------------------------------------------------------------------------------

def _bad(field: str, error: str) -> ApiError:
    return ApiError(400, error, field)


def _for_all(new: NewEvaluation) -> bool:
    return new.open_to_all or not new.classes


def _check(new: NewEvaluation) -> None:
    """Everything that needs no database, each list's length before anything that reads the list."""
    if new.kind not in (EXAM, PRACTICE):
        raise _bad("kind", "must be exam or practice")
    title = new.title.strip()
    if not title or len(title) > TITLE_MAX or not title.isprintable():
        raise _bad("title", f"must be 1 to {TITLE_MAX} characters in one line")
    _check_window(new)
    low, high = DURATION_S
    if new.kind == EXAM and new.duration_s is not None:
        raise _bad("duration_s", "is for a practice evaluation: an exam ends with its window")
    if new.kind == PRACTICE and (new.duration_s is None or not low <= new.duration_s <= high):
        raise _bad("duration_s", f"must be {low} to {high} seconds")
    if not 1 <= len(new.problems) <= PROBLEMS_MAX or len({n for n, _ in new.problems}) < len(new.problems):
        raise _bad("problems", f"must be 1 to {PROBLEMS_MAX} different problems")
    for problem_id, points in new.problems:
        if not 1 <= points <= POINTS_MAX:
            raise _bad("problems", f"must give problem {problem_id} 1 to {POINTS_MAX} points")
    if not new.languages or len(new.languages) > len(LANGUAGES) or len(set(new.languages)) < len(new.languages) or (
            set(new.languages) - set(LANGUAGES)):
        raise _bad("languages", f"must be one or more of {', '.join(LANGUAGES)}, each once")
    if len(new.classes) > CLASSES_MAX or len(set(new.classes)) < len(new.classes):
        raise _bad("classes", f"must be at most {CLASSES_MAX} different classes")
    if new.kind == EXAM and not new.classes and not new.open_to_all:
        raise _bad("classes", "must name the classes that sit this exam, or say open_to_all = true")
    if new.scoring not in SCORINGS:
        raise _bad("scoring", f"must be {' or '.join(SCORINGS)}")
    if new.ip_range is not None:
        if new.kind == PRACTICE:
            raise _bad("ip_range", "is for an exam only")
        _check_range(new.ip_range)
    if new.results_held and new.kind == PRACTICE:
        raise _bad("results_held", "is for an exam only")


def _check_window(new: NewEvaluation) -> None:
    opens, closes = new.opens_at, new.closes_at
    if opens is None and closes is None and new.kind == PRACTICE:
        return
    if opens is None or closes is None:
        raise _bad("opens_at" if opens is None else "closes_at", "is missing: a window has a start and an end")
    check_window(new.kind, opens, closes)


def check_window(kind: str, opens: datetime, closes: datetime) -> None:
    """Whether an evaluation of this kind may run from opens to closes, here and when it moves: ApiError 400."""
    for field, moment in (("opens_at", opens), ("closes_at", closes)):
        if moment.utcoffset() is None:
            raise _bad(field, "needs its offset from UTC, as in 2027-01-15T10:00:00+05:30")
        if moment.year not in YEARS:
            raise _bad(field, f"must be in the years {YEARS[0]} to {YEARS[-1]}")
    if closes <= opens:
        raise _bad("closes_at", "must come after opens_at")
    if kind == EXAM and closes - opens > EXAM_LONGEST:
        raise _bad("closes_at", "must come at most 6 hours after opens_at")


def _check_range(text: str) -> None:
    try:
        if "%" not in text:  # an IPv6 zone names an interface of one computer; PostgreSQL's CIDR has none
            ipaddress.ip_network(text)
            return
    except ValueError:
        pass
    raise _bad("ip_range", "must be a network such as 10.1.0.0/16, with zeros after its fixed part")


def _create(typed: str, new: NewEvaluation) -> tuple[int, str]:
    numbers, points = [n for n, _ in new.problems], [p for _, p in new.problems]
    with tx("E2") as t:
        person = t.execute(_PERSON, (typed,)).fetchone()
        if person is None or person[1] != "faculty":
            raise _bad("owner", f"{typed[:40]} is not a faculty member, and only they own evaluations")
        owner: str = person[0]
        row = t.execute(_NOT_THEIR_CLASSES, (list(new.classes), owner)).fetchone()
        if row is not None:
            raise _bad("classes", f"has no class {row[0]} of yours")
        row = t.execute(_NOT_THEIR_PROBLEMS, (numbers, owner, new.kind == PRACTICE)).fetchone()
        if row is not None:
            raise _bad("problems", f"has no problem {row[0]} of yours")
        made = t.execute(_DRAFT, {
            "owner": owner, "kind": new.kind, "title": new.title.strip(), "opens_at": new.opens_at,
            "closes_at": new.closes_at, "duration_s": new.duration_s, "scoring": new.scoring,
            "roster_only": not _for_all(new), "ip_range": new.ip_range, "results_held": new.results_held}).fetchone()
        if made is None:
            raise RuntimeError("INSERT ... RETURNING gave no row")
        lab_session_id: int = made[0]
        try:
            t.execute(_PROBLEMS, (lab_session_id, numbers, points))
        except psycopg.Error as exc:
            if exc.sqlstate != "EV003":
                raise
            raise ApiError(409, exc.diag.message_primary or "cannot be used now", "problems") from exc
        t.execute(_LANGUAGES, (lab_session_id, list(new.languages)))
        t.execute(_CLASSES, (lab_session_id, list(new.classes)))
        return lab_session_id, owner


# ---- publish() -------------------------------------------------------------------------------------------------------

def _publish(lab_session_id: int, typed: str) -> str | None:
    """Who published it, by their stored ID, or None when it was published already."""
    with tx("E2") as t:
        person = t.execute(_PERSON, (typed,)).fetchone()
        row = None if person is None else t.execute(
            _TO_PUBLISH, (lab_session_id, person[0], person[1] == "administrator")).fetchone()
        if person is None or row is None:
            raise ApiError(404, NOT_FOUND)
        status, over = row
        if status == "published":
            return None
        if status == "cancelled":
            raise ApiError(409, "it was cancelled, and a cancelled evaluation never opens again")
        if over:
            raise ApiError(409, "its end has passed, so nobody could sit it: make it again with another window")
        try:
            t.execute(_PUBLISH, (lab_session_id,))
        except psycopg.Error as exc:
            if exc.sqlstate != "EV005":
                raise
            raise ApiError(409, exc.diag.message_primary or "is not complete") from exc
        record(t, lab_session_id, "publish", person[0])
        return person[0]
