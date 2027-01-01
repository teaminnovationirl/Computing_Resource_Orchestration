"""What a teacher does to an evaluation (slice E2-8, PRODUCT_SPEC section 13; docs/plans/E2-8.md sections 2 and 3): more time,
End now and its undo, another window or none, lock, move and reopen, announcements, the results and the hidden cases.
E2Service inherits Controls.

Each control is one transaction. It locks the evaluation, settles it, looks whether its request_id has been here before,
acts, and writes one event with what was asked and what came of it, so a request that is sent twice applies once. The locks:
the evaluation's row FOR NO KEY UPDATE (a Submit holds its sitting and then needs that row for its foreign key), its
sittings by id, then other sittings of those students by id. Pushes, sockets and alerts follow after the COMMIT, and nothing
here takes E2's lock. Every moment is the database's, read once the evaluation is locked. EV004 and EV005 of db/schema.sql
hold the same rules against everybody else.
"""
from __future__ import annotations

import math
import threading
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Final, LiteralString, NamedTuple, TypeVar
from uuid import UUID

import psycopg

from app.common.db import Tx, assert_outside_tx, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.types import Extended, Sitting
from app.e2_scheduling.evaluations import EXAM, NOT_FOUND, check_window, record
from app.e2_scheduling.sittings import close_sockets, one_a_student, push, tell

T = TypeVar("T")
SECONDS_MAX: Final = 10800          # an extension, either way
LEAST: Final = timedelta(seconds=60)  # no control leaves a student less than this
GONE: Final = timedelta(seconds=90)   # the sweep looks every 30 s, so a longer silence is an outage (section 20)
ALERT_OVER_S: Final = 1800            # a longer extension alerts the staff (D-361)
TEXT_MAX: Final = 1000
ANNOUNCEMENTS_MAX: Final = 20

_EVALUATION: Final = (
    "SELECT lab_session_id, kind, status, opens_at, closes_at, cases_released_at IS NOT NULL, served_until, down_from, down_to "
    "FROM lab_sessions WHERE lab_session_id = %s FOR NO KEY UPDATE")
_NOW: Final = "SELECT clock_timestamp()"  # a statement of its own: one that waits for a lock has read its clock before
_SERVED: Final = "UPDATE lab_sessions SET served_until = %s, down_from = %s, down_to = %s WHERE lab_session_id = %s"
# Who had joined by then, and until when those who were writing then may write
_WRITERS: Final = ("SELECT count(*) > 0, max(deadline) FILTER (WHERE least(ended_at, deadline) > %(since)s) FROM sittings "
                   "WHERE lab_session_id = %(id)s AND started_at <= %(since)s")
_OUT_OF_TIME: Final = ("SELECT sitting_id FROM sittings WHERE lab_session_id = %s AND ended_at IS NULL AND deadline <= %s "
                       "ORDER BY sitting_id FOR NO KEY UPDATE")
# As sittings.py's _END, for many: whoever's time was up has ended by itself, at its deadline
_CLOSE: Final = (
    "UPDATE sittings SET ended_at = greatest(started_at, least(%(now)s, deadline)), "
    "end_reason = CASE WHEN deadline <= %(now)s THEN 'deadline' ELSE %(reason)s END "
    "WHERE sitting_id = ANY(%(ids)s) RETURNING sitting_id, user_id, kind, end_reason")
_ENDS: Final = (
    "INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) SELECT lab_session_id, sitting_id, "
    "CASE WHEN end_reason = 'deadline' THEN NULL ELSE %s::text END, 'end', jsonb_build_object('reason', end_reason) "
    "FROM sittings WHERE sitting_id = ANY(%s) ORDER BY sitting_id")
_REQUEST: Final = "SELECT kind, sitting_id, detail FROM evaluation_events WHERE lab_session_id = %s AND request_id = %s"
_SITTING: Final = "SELECT sitting_id, user_id, deadline, end_reason FROM sittings "
# Those who write, and those whose sitting ended for one reason
_SITTINGS: Final = (_SITTING + "WHERE lab_session_id = %s AND (ended_at IS NULL OR end_reason = %s) ORDER BY sitting_id "
                    "FOR NO KEY UPDATE")
_ONE_SITTING: Final = _SITTING + "WHERE sitting_id = %s FOR NO KEY UPDATE"
_SITTING_OF: Final = "SELECT sitting_id FROM sittings WHERE lab_session_id = %s AND user_id = %s"
_EVALUATION_OF: Final = "SELECT lab_session_id FROM sittings WHERE sitting_id = %s"
_HAS_SAT: Final = "SELECT 1 FROM sittings WHERE lab_session_id = %s LIMIT 1"
_WRITING: Final = "SELECT 1 FROM sittings WHERE lab_session_id = %s AND ended_at IS NULL LIMIT 1"
# Other open sittings of students who are to write here again: what stands in their way. A live exam elsewhere is not
# locked, only seen by the next query
_OTHERS: Final = ("SELECT sitting_id FROM sittings WHERE user_id = ANY(%s) AND ended_at IS NULL AND lab_session_id <> %s "
                  "AND (deadline <= %s OR (%s AND kind = 'practice')) ORDER BY sitting_id FOR NO KEY UPDATE")
_ELSEWHERE: Final = "SELECT user_id FROM sittings WHERE user_id = ANY(%s) AND ended_at IS NULL AND lab_session_id <> %s"
_GO_ON: Final = ("UPDATE sittings s SET deadline = n.deadline, ended_at = NULL, end_reason = NULL "
                 "FROM unnest(%s::bigint[], %s::timestamptz[]) AS n (sitting_id, deadline) WHERE s.sitting_id = n.sitting_id")
_END: Final = "UPDATE lab_sessions SET closes_at = %s, down_from = %s, down_to = %s WHERE lab_session_id = %s"
# Each outage since down_from, the first that nobody has answered yet
_GAPS: Final = ("SELECT (detail ->> 'from')::timestamptz, (detail ->> 'to')::timestamptz FROM evaluation_events "
                "WHERE lab_session_id = %s AND sitting_id IS NULL AND kind = 'server_down' "
                "AND (detail ->> 'from')::timestamptz >= %s ORDER BY event_id")
# End now stands until it is undone or the evaluation moves to another window
_ENDED_NOW: Final = (
    "SELECT kind, (detail #>> '{answer,closes_at}')::timestamptz, (detail #>> '{answer,at}')::timestamptz "
    "FROM evaluation_events WHERE lab_session_id = %s AND sitting_id IS NULL "
    "AND kind IN ('end_now', 'undo_end_now', 'reschedule') ORDER BY event_id DESC LIMIT 1")
_MOVE_WINDOW: Final = ("UPDATE lab_sessions SET opens_at = %s, closes_at = %s, down_from = NULL, down_to = NULL "
                       "WHERE lab_session_id = %s")
_CANCEL: Final = "UPDATE lab_sessions SET status = 'cancelled' WHERE lab_session_id = %s"
_ONE: Final[dict[str, LiteralString]] = {
    "lock": "UPDATE sittings SET locked_at = coalesce(locked_at, clock_timestamp()) WHERE sitting_id = %s",
    "unlock": "UPDATE sittings SET locked_at = NULL WHERE sitting_id = %s",
    "move": "UPDATE sittings SET bound_token_hash = NULL WHERE sitting_id = %s"}
_REOPEN: Final = ("UPDATE sittings SET deadline = %s, ended_at = NULL, end_reason = NULL, bound_token_hash = NULL "
                  "WHERE sitting_id = %s")
_ANNOUNCED: Final = ("SELECT count(*) FROM evaluation_events WHERE lab_session_id = %s AND sitting_id IS NULL "
                     "AND kind = 'announce'")
_HOLD: Final = "UPDATE lab_sessions SET results_held = %s WHERE lab_session_id = %s"
_CASES: Final = ("UPDATE lab_sessions SET cases_released_at = %(now)s, closes_at = least(closes_at, %(now)s) "
                 "WHERE lab_session_id = %(id)s")
_PUBLISHED: Final = ("SELECT 1 FROM evaluation_events WHERE lab_session_id = %s AND sitting_id IS NULL "
                     "AND kind = 'published_to_bank' LIMIT 1")
_PROBLEMS: Final = ("SELECT problem_id, cases_hidden(problem_id) FROM evaluation_problems WHERE lab_session_id = %s "
                    "ORDER BY problem_id")


class Evaluation(NamedTuple):
    """An evaluation under its lock, as settle() leaves it. down_from to down_to holds every outage that nobody has answered:
    from the first one's start to the last one's end."""
    lab_session_id: int
    kind: str
    status: str
    opens_at: datetime
    closes_at: datetime
    cases_out: bool
    served_until: datetime | None
    down_from: datetime | None
    down_to: datetime | None
    now: datetime  # the database's clock, read under the lock


class _Row(NamedTuple):
    """A sitting under its lock."""
    sitting_id: int
    user_id: str
    deadline: datetime
    reason: str | None  # why it has ended, None while it is open


class Controls:
    """The controls' part of E2Port: what each may refuse is said there, and here what it does beyond its name."""
    sitting_ended: threading.Event  # wakes SittingSweep; E2Service makes it

    def extend(self, lab_session_id: int, seconds: int, by: str, request_id: UUID, user_id: str | None = None) -> Extended:
        """The end, and the deadline of everybody who writes, seconds later or, below 0, earlier; or one student's alone. Who
        ran out of time writes again if that leaves a minute. Nobody is left less than one: a class is refused then, and a
        student whose own time is short keeps it. More time for everybody also answers an outage."""
        _check_seconds(seconds, -SECONDS_MAX)
        if seconds == 0:
            raise ApiError(400, "must not be 0", "seconds")
        return run_control("extend", partial(_extend, lab_session_id, seconds, by, request_id, user_id))

    def give_time_back(self, lab_session_id: int, by: str, request_id: UUID) -> Extended:
        """Every end that an outage came before, closes_at too, becomes the later of now and that end, plus the exam time
        that the server was gone before it. Who ran out of time writes again, who had ended has ended."""
        return run_control("give_time_back", partial(_give_time_back, lab_session_id, by, request_id))

    def end_now(self, lab_session_id: int, by: str, request_id: UUID) -> int:
        """Nobody writes any more, and nobody joins. How many sittings it ended."""
        return run_control("end_now", partial(_end_now, lab_session_id, by, request_id, self.sitting_ended.set))

    def undo_end_now(self, lab_session_id: int, by: str, request_id: UUID) -> Extended:
        """Whoever End now cut off writes again, with the time they had left then, a minute at least."""
        return run_control("undo_end_now", partial(_undo_end_now, lab_session_id, by, request_id))

    def reschedule(self, lab_session_id: int, opens_at: datetime, closes_at: datetime, by: str, request_id: UUID) -> None:
        """Another window for a published evaluation that nobody has sat. ApiError 400 for a window that create() would not
        take, or one that is over."""
        run_control("reschedule", partial(_reschedule, lab_session_id, opens_at, closes_at, by, request_id))

    def cancel_evaluation(self, lab_session_id: int, by: str, request_id: UUID) -> None:
        """A draft or a published evaluation that nobody has sat ends for good, and its problems are free again."""
        run_control("cancel_evaluation", partial(_cancel, lab_session_id, by, request_id))

    def lock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None:
        """No Run, no Submit and no draft until it is unlocked; its time goes on."""
        run_control("lock_sitting", partial(_to_one, sitting_id, "lock", by, request_id))

    def unlock_sitting(self, sitting_id: int, by: str, request_id: UUID) -> None:
        run_control("unlock_sitting", partial(_to_one, sitting_id, "unlock", by, request_id))

    def move(self, sitting_id: int, by: str, request_id: UUID) -> None:
        """Bound to no login, so the student's next one binds it."""
        run_control("move", partial(_to_one, sitting_id, "move", by, request_id))

    def reopen(self, sitting_id: int, by: str, request_id: UUID, seconds: int = 0) -> Sitting:
        """A sitting that has ended goes on, bound to no login, until its own or the class's end, whichever is later, and
        seconds longer. Refused when that leaves less than a minute, and during any other open sitting of the student."""
        _check_seconds(seconds, 0)
        return run_control("reopen", partial(_reopen, sitting_id, seconds, by, request_id))

    def announce(self, lab_session_id: int, text: str, by: str, request_id: UUID) -> None:
        """A text for its students, which their pages then read."""
        run_control("announce", partial(_announce, lab_session_id, _check_text(text), by, request_id))

    def release_evaluation(self, lab_session_id: int, results: bool | None, cases: bool, by: str, request_id: UUID) -> None:
        """The cases come out only once nobody writes, and then the window is closed too: nobody reads them and then sits."""
        if results is None and not cases:
            raise ApiError(400, "must say what to release or to hold", "results")
        run_control("release_evaluation", partial(_release, lab_session_id, results, cases, by, request_id))

    def record_publication(self, lab_session_id: int, by: str) -> list[int]:
        """That its problems go into the bank, once its cases are out and no other exam hides one of them; the ids for E1's
        publish_problems()."""
        return run_control("record_publication", partial(_record_publication, lab_session_id, by))


# ---- what every control begins with --------------------------------------------------------------------------------------

def settle(t: Tx, lab_session_id: int) -> Evaluation:
    """The evaluation, locked in t and brought up to date: an outage is noted, and the sittings whose time is up are closed
    as of their deadlines. ApiError 404 for an unknown id. SittingSweep does the same every 30 s of an exam."""
    row = t.execute(_EVALUATION, (lab_session_id,)).fetchone()
    if row is None:
        raise ApiError(404, NOT_FOUND)
    clock = t.execute(_NOW).fetchone()
    if clock is None:
        raise RuntimeError("SELECT clock_timestamp() returned no row")
    it = Evaluation._make((*row, clock[0]))
    if it.kind != EXAM or it.status != "published" or it.cases_out or it.now < it.opens_at:
        return it
    gone = _gone(t, it)
    if gone is not None:
        it = _note_outage(t, it, *gone)
    t.execute(_SERVED, (it.now, it.down_from, it.down_to, lab_session_id))
    out_of_time = [row[0] for row in t.execute(_OUT_OF_TIME, (lab_session_id, it.now)).fetchall()]
    if out_of_time:
        close_sittings(t, out_of_time, "deadline", None, it.now)
    return it


def _gone(t: Tx, it: Evaluation) -> tuple[datetime, datetime] | None:
    """The exam time that has passed without a look, if it is an outage that cost somebody: who was writing, or the class that
    could not join yet. After the last end nothing is lost, so the outage ends there."""
    since = max(it.served_until or it.now, it.opens_at)
    if it.now - since <= GONE:
        return None
    row = t.execute(_WRITERS, {"id": it.lab_session_id, "since": since}).fetchone()
    had_joined, last = (False, None) if row is None else row
    if had_joined and last is None:
        return None
    until = min(it.now, max(it.closes_at, last or it.closes_at))
    return (since, until) if until - since > GONE else None


def _note_outage(t: Tx, it: Evaluation, since: datetime, until: datetime) -> Evaluation:
    gap: dict[str, Any] = {"from": _iso(since), "to": _iso(until)}
    record(t, it.lab_session_id, "server_down", None, **gap)
    t.after_commit(partial(log.error, "evaluation_downtime", engine="E2", lab_session_id=it.lab_session_id,
                           down_from=_iso(since), down_to=_iso(until)))
    tell_all(t, it, "server_down")
    _alert("evaluation_downtime", t, f"evaluation {it.lab_session_id}: {math.ceil((until - since) / timedelta(minutes=1))} "
                                     "min of its time")
    # min and max: a clock that was set back may put this one before the one that still waits
    return it._replace(down_from=min(it.down_from or since, since), down_to=max(it.down_to or until, until))


def close_sittings(t: Tx, sitting_ids: list[int], reason: str, by: str | None, now: datetime) -> None:
    """These open sittings, locked in t, ended for reason by by, or by themselves where their time was up. Their events and,
    after the COMMIT, their students' pages; the sockets of an exam's close, as sittings.py does it for one."""
    closed = sorted(t.execute(_CLOSE, {"ids": sitting_ids, "reason": reason, "now": now}).fetchall())
    t.execute(_ENDS, (by, sitting_ids))
    for sitting_id, user_id, _kind, why in closed:
        t.after_commit(partial(log.info, "sitting_ended", engine="E2", sitting_id=sitting_id, user_id=user_id, reason=why,
                               by=None if why == "deadline" else by))
        tell(t, user_id, sitting_id, "end", now)
    exams = [user_id for _, user_id, kind, _ in closed if kind == EXAM]
    if exams:
        t.after_commit(partial(close_sockets, exams))


def run_control(name: str, control: Callable[[], T]) -> T:
    """control(), one transaction, again after a deadlock and when a student opened another sitting meanwhile. What the
    database's own rules refuse is a 409 in their words."""
    assert_outside_tx(f"e2.{name}")
    try:
        return one_a_student(control)
    except psycopg.Error as exc:
        if exc.sqlstate not in ("EV004", "EV005"):
            raise
        raise ApiError(409, exc.diag.message_primary or "cannot be done now") from exc


def _check_seconds(seconds: object, least: int) -> None:
    if type(seconds) is not int or not least <= seconds <= SECONDS_MAX:
        raise ApiError(400, f"must be {least} to {SECONDS_MAX} seconds", "seconds")


def _check_text(text: str) -> str:
    """Without the space around it. jsonb takes no NUL and no half of a surrogate pair, and a page shows no other control."""
    text = text.strip()
    if not 1 <= len(text) <= TEXT_MAX or any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t" for c in text):
        raise ApiError(400, f"must be 1 to {TEXT_MAX} characters of text", "text")
    return text


def only_lab(it: Evaluation) -> None:
    if it.kind != EXAM:
        raise ApiError(409, "this is for a lab evaluation only")


def only_published(it: Evaluation) -> None:
    if it.status == "draft":
        raise ApiError(409, "it is still a draft: publish it first")
    _not_cancelled(it)


def _not_cancelled(it: Evaluation) -> None:
    if it.status == "cancelled":
        raise ApiError(409, "it was cancelled, and a cancelled evaluation never opens again")


def _only_hidden(it: Evaluation) -> None:
    if it.cases_out:
        raise ApiError(409, "its hidden cases are out, so nobody can write in it again")


def _only_running(t: Tx, it: Evaluation) -> None:
    """What gives time to the whole class or to one student of it."""
    only_published(it)
    _only_hidden(it)
    if _ended_now(t, it) is not None:
        raise ApiError(409, "it was ended with End now: undo that first")


def _nobody_sat(t: Tx, it: Evaluation) -> None:
    if t.execute(_HAS_SAT, (it.lab_session_id,)).fetchone() is not None:
        raise ApiError(409, "somebody has sat it, so it neither moves nor is cancelled"
                            f"{': End now ends it' if it.kind == EXAM else ''}")


def earlier(t: Tx, it: Evaluation, kind: str, request_id: UUID, asked: dict[str, Any],
             sitting_id: int | None = None) -> dict[str, Any] | None:
    """What the same request got the first time, None when this is the first time."""
    row = t.execute(_REQUEST, (it.lab_session_id, request_id)).fetchone()
    if row is None:
        return None
    was, its_sitting, detail = row
    answer = detail.pop("answer", {})
    if (was, its_sitting, detail) != (kind, sitting_id, asked):
        raise ApiError(409, "was used for another control", "request_id")
    return answer


def did(t: Tx, it: Evaluation, kind: str, by: str, request_id: UUID, asked: dict[str, Any], answer: dict[str, Any],
         sitting_id: int | None = None) -> None:
    """The control's one event, in its own transaction: by it a repeat knows that this is done. And its line in the log."""
    record(t, it.lab_session_id, kind, by, sitting_id, request_id, **asked, answer=answer)
    t.after_commit(partial(log.info, "evaluation_control", engine="E2", kind=kind, lab_session_id=it.lab_session_id,
                           sitting_id=sitting_id, user_id=by, **answer))


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def tell_all(t: Tx, it: Evaluation, kind: str) -> None:
    """To everybody in the evaluation, after the COMMIT; the pages then read it again."""
    t.after_commit(partial(push, {"type": "evaluation", "lab_session_id": it.lab_session_id, "kind": kind,
                                  "at": it.now.isoformat()}))


def _alert(kind: str, t: Tx, detail: str) -> None:
    """For the staff, after the COMMIT (section 20)."""
    t.after_commit(partial(push, {"type": "alert", "kind": kind, "job_id": None, "detail": detail}))


# ---- more time -----------------------------------------------------------------------------------------------------------

def _extend(lab_session_id: int, seconds: int, by: str, request_id: UUID, user_id: str | None) -> Extended:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        sitting_id = None if user_id is None else _sitting_of(t, it, user_id)
        asked = {"seconds": seconds}
        done = earlier(t, it, "extend", request_id, asked, sitting_id)
        if done is not None:
            return _extended(done)
        _only_running(t, it)
        if sitting_id is None:
            closes_at = _moved_end(it, seconds)
            counts = _write_on(t, it, _sittings(t, it, "deadline"), partial(_moved, it, seconds), "extend", by)
            answered = seconds > 0
            t.execute(_END, (closes_at, None if answered else it.down_from, None if answered else it.down_to, lab_session_id))
            tell_all(t, it, "extend")
        else:
            closes_at = it.closes_at
            counts = _extend_one(t, it, sitting_id, seconds, by)
        answer = Extended(closes_at, *counts)
        did(t, it, "extend", by, request_id, asked, _as_json(answer), sitting_id)
        if seconds > ALERT_OVER_S:
            _alert("evaluation_extended", t, f"evaluation {lab_session_id}, {seconds // 60} min by {by}"
                                             f"{'' if user_id is None else f' for {user_id}'}")
        return answer


def _moved_end(it: Evaluation, seconds: int) -> datetime:
    """closes_at so much later, if that leaves the class a minute."""
    end, least = it.closes_at + timedelta(seconds=seconds), max(it.now, it.opens_at) + LEAST
    if end >= least:
        return end
    if seconds < 0 and it.closes_at <= it.now:
        raise ApiError(409, "it is over")
    raise _too_short(it.closes_at, least, seconds)


def _too_short(end: datetime, least: datetime, seconds: int) -> ApiError:
    """end cannot move by seconds: it would come before least."""
    if seconds < 0:
        most = math.floor((end - least).total_seconds())
        return ApiError(409, f"this would leave less than a minute: at most {most} seconds can go" if most > 0
                        else "less than a minute is left, so nothing can go")
    takes = math.ceil((least - end).total_seconds())
    return ApiError(409, f"this would leave less than a minute: it takes at least {takes} seconds"
                         f"{f', and one extension gives {SECONDS_MAX} at most' if takes > SECONDS_MAX else ''}")


def _moved(it: Evaluation, seconds: int, row: _Row) -> datetime | None:
    """The sitting's deadline so much later, None for one that stays as it is."""
    deadline = row.deadline + timedelta(seconds=seconds)
    if seconds > 0:
        return deadline if row.reason is None or deadline >= it.now + LEAST else None
    return min(row.deadline, max(deadline, it.now + LEAST)) if row.reason is None else None


def _extend_one(t: Tx, it: Evaluation, sitting_id: int, seconds: int, by: str) -> tuple[int, int, int]:
    row = _one(t, sitting_id)
    if row.reason not in (None, "deadline") or (row.reason is not None and seconds < 0):
        raise ApiError(409, "this student's sitting has ended: reopen it")
    if row.deadline + timedelta(seconds=seconds) < it.now + LEAST and (row.reason is not None or seconds < 0):
        raise _too_short(row.deadline, it.now + LEAST, seconds)
    counts = _write_on(t, it, [row], partial(_moved, it, seconds), "extend", by)
    if counts[2]:
        raise ApiError(409, "this student is in another lab evaluation now")
    if row.reason is None:
        tell(t, row.user_id, sitting_id, "extend", it.now)
    return counts


def _give_time_back(lab_session_id: int, by: str, request_id: UUID) -> Extended:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        done = earlier(t, it, "give_time_back", request_id, {})
        if done is not None:
            return _extended(done)
        _only_running(t, it)
        if it.down_from is None:
            raise ApiError(409, f"no outage waits for its time back: one of {GONE.seconds} seconds of the exam or less, or after "
                                "everybody who had joined had ended, is not counted. Extend the class to give it more time")
        gaps: list[tuple[datetime, datetime]] = [(row[0], row[1]) for row in
                                                 t.execute(_GAPS, (lab_session_id, it.down_from)).fetchall()]

        def given(end: datetime) -> datetime | None:
            """The end with what was lost before it, None when nothing was."""
            lost = sum((max(min(end, until) - since, timedelta()) for since, until in gaps), timedelta())
            return max(it.now, end) + max(lost, LEAST) if lost else None

        counts = _write_on(t, it, _sittings(t, it, "deadline"), lambda row: given(row.deadline), "give_time_back", by)
        closes_at = given(it.closes_at) or it.closes_at
        t.execute(_END, (closes_at, None, None, lab_session_id))
        tell_all(t, it, "give_time_back")
        answer = Extended(closes_at, *counts)
        did(t, it, "give_time_back", by, request_id, {}, _as_json(answer))
        return answer


def _write_on(t: Tx, it: Evaluation, rows: list[_Row], later: Callable[[_Row], datetime | None], what: str,
              by: str) -> tuple[int, int, int]:
    """Each of rows, locked in t, goes on until later(), or stays as it is for None: how many went on, were opened again and
    were skipped, because their student sits another exam. An open practice sitting of a student who writes again ends."""
    moves = [(row, deadline) for row in rows
             if (deadline := later(row)) is not None and (deadline, None) != (row.deadline, row.reason)]
    back = [row.user_id for row, _ in moves if row.reason is not None]
    busy = _make_room(t, it, back, by) if back else set[str]()
    moves = [(row, deadline) for row, deadline in moves if row.reason is None or row.user_id not in busy]
    if moves:
        t.execute(_GO_ON, ([row.sitting_id for row, _ in moves], [deadline for _, deadline in moves]))
    again = [row for row, _ in moves if row.reason is not None]
    for row in again:
        tell(t, row.user_id, row.sitting_id, what, it.now)
    return len(moves) - len(again), len(again), len(busy)


def _make_room(t: Tx, it: Evaluation, user_ids: list[str], by: str, practice: bool = True) -> set[str]:
    """Ends what those students have open elsewhere and is over, and, for practice, their practice sittings. Who has another
    sitting open all the same."""
    others = [row[0] for row in t.execute(_OTHERS, (user_ids, it.lab_session_id, it.now, practice)).fetchall()]
    if others:
        close_sittings(t, others, "replaced", by, it.now)
    return {row[0] for row in t.execute(_ELSEWHERE, (user_ids, it.lab_session_id)).fetchall()}


def _sittings(t: Tx, it: Evaluation, reason: str | None) -> list[_Row]:
    """The evaluation's open sittings and those that ended for reason, locked by id."""
    return [_Row(*row) for row in t.execute(_SITTINGS, (it.lab_session_id, reason)).fetchall()]


def _one(t: Tx, sitting_id: int) -> _Row:
    row = t.execute(_ONE_SITTING, (sitting_id,)).fetchone()
    if row is None:
        raise ApiError(404, NOT_FOUND)
    return _Row(*row)


def _sitting_of(t: Tx, it: Evaluation, user_id: str) -> int:
    row = t.execute(_SITTING_OF, (it.lab_session_id, user_id)).fetchone()
    if row is None:
        raise ApiError(404, "has no sitting of this evaluation", "user_id")
    return row[0]


def _as_json(answer: Extended) -> dict[str, Any]:
    return {"closes_at": _iso(answer.closes_at), "extended": answer.extended, "reopened": answer.reopened,
            "skipped": answer.skipped}


def _extended(answer: dict[str, Any]) -> Extended:
    return Extended(**{**answer, "closes_at": datetime.fromisoformat(answer["closes_at"])})


# ---- End now and its undo --------------------------------------------------------------------------------------------------

def _end_now(lab_session_id: int, by: str, request_id: UUID, ended: Callable[[], None]) -> int:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        done = earlier(t, it, "end_now", request_id, {})
        if done is not None:
            return done["ended"]
        only_published(it)
        if it.now <= it.opens_at:
            raise ApiError(409, "it has not opened yet: cancel it")
        writing = _sittings(t, it, None)
        if it.cases_out or (it.closes_at <= it.now and not writing):
            raise ApiError(409, "it is over")
        if writing:
            t.execute(_CLOSE, {"ids": [row.sitting_id for row in writing], "reason": "evaluation_ended", "now": it.now})
        t.execute(_END, (min(it.closes_at, it.now), it.down_from, it.down_to, lab_session_id))
        did(t, it, "end_now", by, request_id, {},
             {"ended": len(writing), "closes_at": _iso(it.closes_at), "at": _iso(it.now)})
        tell_all(t, it, "end_now")
        if writing:
            t.after_commit(ended)
            t.after_commit(partial(close_sockets, [row.user_id for row in writing]))
        _alert("evaluation_ended_now", t, f"evaluation {lab_session_id} by {by}, {len(writing)} sittings")
        return len(writing)


def _ended_now(t: Tx, it: Evaluation) -> tuple[datetime, datetime] | None:
    """What closes_at was before End now, and when that came; None unless it stands."""
    row = t.execute(_ENDED_NOW, (it.lab_session_id,)).fetchone()
    return None if row is None or row[0] != "end_now" else (row[1], row[2])


def _undo_end_now(lab_session_id: int, by: str, request_id: UUID) -> Extended:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        done = earlier(t, it, "undo_end_now", request_id, {})
        if done is not None:
            return _extended(done)
        only_published(it)
        _only_hidden(it)
        ended = _ended_now(t, it)
        if ended is None:
            raise ApiError(409, "End now was not pressed, so there is nothing to undo")
        was, at = ended

        def resumed(end: datetime) -> datetime:
            return max(end + max(it.now - at, timedelta()), it.now + LEAST)

        counts = _write_on(t, it, _sittings(t, it, "evaluation_ended"),
                           lambda row: None if row.reason is None else resumed(row.deadline), "undo_end_now", by)
        closes_at = resumed(was) if was > at else was  # else only students with more time were still writing
        t.execute(_END, (closes_at, it.down_from, it.down_to, lab_session_id))
        tell_all(t, it, "undo_end_now")
        answer = Extended(closes_at, *counts)
        did(t, it, "undo_end_now", by, request_id, {}, _as_json(answer))
        return answer


# ---- another window, or none -----------------------------------------------------------------------------------------------

def _reschedule(lab_session_id: int, opens_at: datetime, closes_at: datetime, by: str, request_id: UUID) -> None:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        check_window(it.kind, opens_at, closes_at)
        asked = {"opens_at": _iso(opens_at), "closes_at": _iso(closes_at)}
        if earlier(t, it, "reschedule", request_id, asked) is not None:
            return
        only_published(it)
        _only_hidden(it)
        _nobody_sat(t, it)
        if closes_at <= it.now:
            raise ApiError(400, "has passed already", "closes_at")
        t.execute(_MOVE_WINDOW, (opens_at, closes_at, lab_session_id))
        did(t, it, "reschedule", by, request_id, asked, {})
        tell_all(t, it, "reschedule")


def _cancel(lab_session_id: int, by: str, request_id: UUID) -> None:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        if earlier(t, it, "cancel", request_id, {}) is not None:
            return
        _not_cancelled(it)
        _only_hidden(it)
        _nobody_sat(t, it)
        t.execute(_CANCEL, (lab_session_id,))
        did(t, it, "cancel", by, request_id, {}, {})
        tell_all(t, it, "cancel")


# ---- one sitting -----------------------------------------------------------------------------------------------------------

def _settle_of(t: Tx, sitting_id: int) -> Evaluation:
    """The sitting's lab evaluation, settled: its row is locked before the sitting's."""
    row = t.execute(_EVALUATION_OF, (sitting_id,)).fetchone()
    if row is None:
        raise ApiError(404, NOT_FOUND)
    it = settle(t, row[0])
    only_lab(it)
    return it


def _to_one(sitting_id: int, kind: str, by: str, request_id: UUID) -> None:
    with tx("E2") as t:
        it = _settle_of(t, sitting_id)
        if earlier(t, it, kind, request_id, {}, sitting_id) is not None:
            return
        row = _one(t, sitting_id)
        if row.reason is not None:
            raise ApiError(409, "this sitting has ended")
        t.execute(_ONE[kind], (sitting_id,))
        did(t, it, kind, by, request_id, {}, {}, sitting_id)  # also when it was locked already: a late repeat does nothing
        tell(t, row.user_id, sitting_id, kind, it.now)


def _reopen(sitting_id: int, seconds: int, by: str, request_id: UUID) -> Sitting:
    with tx("E2") as t:
        it = _settle_of(t, sitting_id)
        asked = {"seconds": seconds}
        done = earlier(t, it, "reopen", request_id, asked, sitting_id)
        if done is not None:
            return Sitting(sitting_id, it.lab_session_id, it.kind, datetime.fromisoformat(done["deadline"]), None, it.now)
        _only_hidden(it)
        row = _one(t, sitting_id)
        if row.reason is None:
            raise ApiError(409, "this sitting is open already")
        end = max(row.deadline, it.closes_at)  # an extension of the class came after they had ended
        deadline = end + timedelta(seconds=seconds)
        if deadline < it.now + LEAST:
            raise _too_short(end, it.now + LEAST, seconds)
        if _make_room(t, it, [row.user_id], by, practice=False):
            raise ApiError(409, "this student has another sitting open: it has to end first")
        t.execute(_REOPEN, (deadline, sitting_id))
        did(t, it, "reopen", by, request_id, asked, {"deadline": _iso(deadline)}, sitting_id)
        tell(t, row.user_id, sitting_id, "reopen", it.now)
        return Sitting(sitting_id, it.lab_session_id, it.kind, deadline, None, it.now)


# ---- announcements, results, cases and the bank -----------------------------------------------------------------------------

def _announce(lab_session_id: int, text: str, by: str, request_id: UUID) -> None:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        asked = {"text": text}
        if earlier(t, it, "announce", request_id, asked) is not None:
            return
        only_published(it)
        row = t.execute(_ANNOUNCED, (lab_session_id,)).fetchone()
        if row is None or row[0] >= ANNOUNCEMENTS_MAX:
            raise ApiError(409, f"has {ANNOUNCEMENTS_MAX} announcements already, the most there can be")
        did(t, it, "announce", by, request_id, asked, {})
        tell_all(t, it, "announce")


def _release(lab_session_id: int, results: bool | None, cases: bool, by: str, request_id: UUID) -> None:
    kind = "cases_released" if cases else "results_released" if results else "results_held"
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        asked = {"results": results, "cases": cases}
        if earlier(t, it, kind, request_id, asked) is not None:
            return
        only_published(it)
        if results is not None:
            t.execute(_HOLD, (not results, lab_session_id))
            if cases:  # two things, and the request's id goes with the one that is final
                record(t, lab_session_id, "results_released" if results else "results_held", by)
        if cases:
            release_cases(t, it)
        did(t, it, kind, by, request_id, asked, {})
        tell_all(t, it, "release")


def release_cases(t: Tx, it: Evaluation) -> None:
    """For good: nothing opens a sitting afterwards (EV004), and the window is closed for whoever has not come."""
    if it.cases_out:
        raise ApiError(409, "its hidden cases are out already")
    if it.now <= it.opens_at:
        raise ApiError(409, "it has not opened yet")
    if t.execute(_WRITING, (it.lab_session_id,)).fetchone() is not None:
        raise ApiError(409, "a student is still writing: its hidden cases stay hidden")
    t.execute(_CASES, {"now": it.now, "id": it.lab_session_id})


def _record_publication(lab_session_id: int, by: str) -> list[int]:
    with tx("E2") as t:
        it = settle(t, lab_session_id)
        only_lab(it)
        only_published(it)
        if not it.cases_out:
            raise ApiError(409, "its hidden cases are not out yet")
        problems = t.execute(_PROBLEMS, (lab_session_id,)).fetchall()
        for problem_id, hidden in problems:
            if hidden:  # EV003 would refuse them all, and the event below would stay
                raise ApiError(409, f"problem {problem_id} is also in another lab evaluation, whose hidden cases are not out yet")
        ids = [row[0] for row in problems]
        if t.execute(_PUBLISHED, (lab_session_id,)).fetchone() is None:
            record(t, lab_session_id, "published_to_bank", by, problems=ids)
            t.after_commit(partial(log.info, "evaluation_control", engine="E2", kind="published_to_bank",
                                   lab_session_id=lab_session_id, user_id=by, problems=ids))
        return ids
