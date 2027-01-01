"""A sitting's life (slice E2-8, PRODUCT_SPEC sections 11, 13 and 19; docs/plans/E2-8.md section 3): a student joins an exam or
starts a practice evaluation, goes on at one PC, and ends. E2Service inherits Sittings.

Each call is one transaction, and the pages hear of it after its COMMIT. The locks go in the order of every control: the
evaluation's row, then the sitting's. Who may sit, when and until when is EV004's rule in db/schema.sql, asked by the insert
itself: a student taken out of the class a moment before is out, and one accepted a moment before is in. Nothing here takes
E2's lock. The queued Runs of a sitting that has ended are SittingSweep's.
"""
from __future__ import annotations

import ipaddress
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from typing import Any, Final, LiteralString, NamedTuple, TypeVar

import psycopg

from app.common.db import MAX_TRIES, Tx, assert_outside_tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.ports import engines
from app.common.types import Sitting, User
from app.e2_scheduling.evaluations import EXAM, NOT_FOUND, PRACTICE, record

T = TypeVar("T")
FLAGS: Final = ("tab", "blur", "paste")  # what a page counts: tabs switched, focus lost, large pastes (section 13)
FLAG_MAX: Final = 1000
FLAGS_MAX: Final = 200  # rows of flags a sitting
NOT_YET: Final = "this evaluation has not opened yet"
OTHER_DEVICE: Final = "this sitting is open on another device: ask your teacher to move it"

# FOR SHARE: a control that has the evaluation is waited for and then seen, and one that comes later sees this sitting
_EVALUATION: Final = (
    "SELECT ip_range IS NULL OR coalesce(%s::inet <<= ip_range, false) FROM lab_sessions "
    "WHERE lab_session_id = %s AND kind = %s FOR SHARE")
_ROW: Final = ("SELECT sitting_id, user_id, lab_session_id, kind, bound_token_hash, ended_at IS NOT NULL, "
               "deadline <= clock_timestamp() FROM sittings ")
_THIS: Final = _ROW + "WHERE sitting_id = %s FOR NO KEY UPDATE"
_OPEN_OF: Final = _ROW + "WHERE user_id = %s AND ended_at IS NULL FOR NO KEY UPDATE"  # one at most: sittings_one_open_uk
# Only one that has ended: a sitting that another join of this student opened since _OPEN_OF is met by the insert (23505)
_HAS_ENDED: Final = "SELECT 1 FROM sittings WHERE lab_session_id = %s AND user_id = %s AND ended_at IS NOT NULL LIMIT 1"
_SIT: Final = ("INSERT INTO sittings (lab_session_id, kind, user_id, bound_token_hash, client_ip) "
               "VALUES (%s, %s, %s, %s, %s) RETURNING sitting_id, started_at")
_WHY_NOT: Final = (
    "SELECT status, clock_timestamp() >= closes_at OR cases_released_at IS NOT NULL, clock_timestamp() < opens_at, "
    "roster_only AND NOT EXISTS "
    "(SELECT 1 FROM evaluation_classes JOIN class_members m USING (class_id) "
    "WHERE lab_session_id = s.lab_session_id AND m.user_id = %s) FROM lab_sessions s WHERE lab_session_id = %s")
# One reading of the clock decides both: whoever ends a sitting after its deadline has ended nothing, and a clock that was
# set back never puts the end before the start (section 16)
_END: Final = (
    "UPDATE sittings s SET ended_at = greatest(s.started_at, least(c.now, s.deadline)), "
    "end_reason = CASE WHEN s.deadline <= c.now THEN 'deadline' ELSE %s END FROM (SELECT clock_timestamp() AS now) c "
    "WHERE s.sitting_id = %s RETURNING s.end_reason, c.now")
_ANSWER: Final = ("SELECT sitting_id, lab_session_id, kind, deadline, ended_at, clock_timestamp() FROM sittings "
                  "WHERE sitting_id = %s")
_LOGIN_LIVES: Final = "SELECT 1 FROM login_sessions WHERE token_hash = %s AND expires_at > clock_timestamp()"
_BIND: Final = ("UPDATE sittings SET bound_token_hash = %s, client_ip = coalesce(%s::inet, client_ip) "
                "WHERE sitting_id = %s")
# at <= now: flags from before a clock that was set back hold up no later ones
_FLAGS_SO_FAR: Final = (
    "SELECT count(*), coalesce(bool_or(at BETWEEN clock_timestamp() - interval '30 seconds' AND clock_timestamp()), false) "
    "FROM evaluation_events WHERE sitting_id = %s AND kind = 'flags'")
_ONE_A_STUDENT: Final = frozenset({"sittings_one_open_uk", "sittings_one_exam_uk"})


class _Row(NamedTuple):
    """A sitting under its lock. It is open while it has not ended and its time is not up."""
    sitting_id: int
    user_id: str
    lab_session_id: int
    kind: str
    bound: str | None
    ended: bool
    time_up: bool


class Sittings:
    """The sittings' part of E2Port. ApiError 404 for an unknown id; each call refuses to run inside a transaction."""
    sitting_ended: threading.Event  # wakes SittingSweep, which takes the queued Runs; E2Service makes it

    def join(self, user: User, lab_session_id: int, token_hash: str, client_ip: str) -> Sitting:
        """user's sitting of a lab evaluation, bound to the login token_hash. The same login gets the same sitting again, and
        so does a new one once the bound one is gone, as bind(). An open practice sitting ends (replaced). ApiError 403 for
        whoever is no student or in none of its classes, and for an address outside its range; 409 while it is not open,
        during another lab sitting, on a second device and once the sitting has ended."""
        assert_outside_tx("e2.join")
        _only_students(user)
        return one_a_student(partial(_enter, user.user_id, lab_session_id, EXAM, token_hash, _address(client_ip)))

    def start(self, user: User, lab_session_id: int) -> Sitting:
        """user's sitting of a practice evaluation: the open one again, else a new one of its full duration. ApiError as
        join(), and 409 during any other open sitting."""
        assert_outside_tx("e2.start")
        _only_students(user)
        return one_a_student(partial(_enter, user.user_id, lab_session_id, PRACTICE, None, None))

    def end_sitting(self, sitting_id: int, by: str) -> Sitting:
        """Ended now, by its student or, when by is anybody else, by staff; one whose time was up ended at its deadline. A
        repeat changes nothing and gets the same answer."""
        assert_outside_tx("e2.end_sitting")
        return retrying(partial(_end_now, sitting_id, by, self.sitting_ended.set))

    def bind(self, sitting_id: int, token_hash: str) -> bool:
        """Whether the login token_hash may go on with the sitting: it is the bound one, or becomes it because no login is
        bound or the bound one is gone (ended, or expired). False once the sitting has ended; a practice sitting is bound to
        nobody, and every login may."""
        assert_outside_tx("e2.bind")
        return retrying(partial(_bind, sitting_id, token_hash))

    def record_flags(self, sitting_id: int, counts: Mapping[str, int]) -> bool:
        """What the page of an open lab sitting counted since it last sent: tab, blur and paste, each 0 to FLAG_MAX, else
        ApiError 400. False, and nothing kept, within 30 s of the last ones, past FLAGS_MAX, and when all are 0."""
        assert_outside_tx("e2.record_flags")
        kept = _counts(counts)
        return any(kept.values()) and retrying(partial(_record_flags, sitting_id, kept))


# ---- join() and start() ------------------------------------------------------------------------------------------------

def _only_students(user: User) -> None:
    if user.role != "student":
        raise ApiError(403, "only students take an evaluation")


def _address(client_ip: str) -> str | None:
    """client_ip as a lab's range means it: without an IPv6 zone, and an IPv4 address inside an IPv6 one (a socket that
    listens on both) as itself. None for what is no address, which is inside no range."""
    try:
        ip = ipaddress.ip_address(client_ip.partition("%")[0])
    except ValueError:
        return None
    return str((ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None) or ip)


def one_a_student(call: Callable[[], T]) -> T:
    """call(), which opens a sitting, again when another join or start of the same student was first (23505): it then finds
    that one's sitting. Three tries in all, as retrying() has them."""
    for _ in range(MAX_TRIES - 1):
        try:
            return retrying(call)
        except psycopg.errors.UniqueViolation as exc:
            if exc.diag.constraint_name not in _ONE_A_STUDENT:
                raise
    return retrying(call)


def _enter(user_id: str, lab_session_id: int, kind: str, login: str | None, address: str | None) -> Sitting:
    with tx("E2") as t:
        evaluation = t.execute(_EVALUATION, (address, lab_session_id, kind)).fetchone()
        if evaluation is None:
            raise ApiError(404, NOT_FOUND)
        if not evaluation[0]:
            raise ApiError(403, "this evaluation can only be taken from the computers of its lab")
        mine = _locked(t, _OPEN_OF, user_id)
        if mine is not None and not mine.time_up and mine.lab_session_id == lab_session_id:
            if login is not None and not _take(t, mine, login, address):
                raise ApiError(409, OTHER_DEVICE)
            return _answer(t, mine.sitting_id)
        if mine is not None:
            if not mine.time_up and mine.kind == EXAM:
                raise ApiError(409, "you are in another lab evaluation")
            if not mine.time_up and kind == PRACTICE:
                raise ApiError(409, "end your other practice evaluation first")
            _end(t, mine, "replaced", user_id)
        if kind == EXAM and t.execute(_HAS_ENDED, (lab_session_id, user_id)).fetchone() is not None:
            raise ApiError(409, "your sitting of this evaluation has ended")
        sitting_id, started_at = _sit(t, user_id, lab_session_id, kind, login, address)
        what = "join" if kind == EXAM else "start"
        record(t, lab_session_id, what, user_id, sitting_id)
        t.after_commit(partial(log.info, f"sitting_{what}ed", engine="E2", lab_session_id=lab_session_id,
                               sitting_id=sitting_id, user_id=user_id))
        tell(t, user_id, sitting_id, what, started_at)
        return _answer(t, sitting_id)


def _sit(t: Tx, user_id: str, lab_session_id: int, kind: str, login: str | None,
         address: str | None) -> tuple[int, datetime]:
    """The new row. EV004 decides whether this student may sit now; what it refused is asked only to say why."""
    try:
        with t.savepoint():
            row = t.execute(_SIT, (lab_session_id, kind, user_id, login, address)).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate != "EV004":
            raise
        raise _why_not(t, user_id, lab_session_id) from exc
    if row is None:
        raise RuntimeError("INSERT ... RETURNING gave no row")
    return row[0], row[1]


def _why_not(t: Tx, user_id: str, lab_session_id: int) -> ApiError:
    """In the student's words. A draft answers like an evaluation that opens later: nobody has announced it yet."""
    row = t.execute(_WHY_NOT, (user_id, lab_session_id)).fetchone()
    if row is None:
        return ApiError(404, NOT_FOUND)
    status, over, early, other_classes = row
    if status == "cancelled":
        return ApiError(409, "this evaluation was cancelled")
    if status == "published" and over:
        return ApiError(409, "this evaluation is over")
    if status == "published" and not early and other_classes:
        return ApiError(403, "this evaluation is for other classes: ask your teacher to add you")
    return ApiError(409, NOT_YET)


# ---- the end, the login and the flags ------------------------------------------------------------------------------------

def _locked(t: Tx, query: LiteralString, key: int | str) -> _Row | None:
    row = t.execute(query, (key,)).fetchone()
    return None if row is None else _Row(*row)


def _this(t: Tx, sitting_id: int) -> _Row:
    row = _locked(t, _THIS, sitting_id)
    if row is None:
        raise ApiError(404, NOT_FOUND)
    return row


def _answer(t: Tx, sitting_id: int) -> Sitting:
    """As the last statement: the locks are held, so server_now is the moment of the answer."""
    row = t.execute(_ANSWER, (sitting_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"sitting {sitting_id} is gone under its lock")
    return Sitting(*row)


def _end_now(sitting_id: int, by: str, ended: Callable[[], None]) -> Sitting:
    with tx("E2") as t:
        row = _this(t, sitting_id)
        if not row.ended:
            _end(t, row, "student" if by == row.user_id else "faculty", by)
            t.after_commit(ended)
        return _answer(t, sitting_id)


def _end(t: Tx, row: _Row, reason: str, by: str) -> None:
    """The open sitting row, locked in t, ended by by for reason, or by itself when its time was up. Its event and, after the
    COMMIT, its student's pages: they hear of it, and an exam's sockets close, since they may see more from now on."""
    ended = t.execute(_END, (reason, row.sitting_id)).fetchone()
    if ended is None:
        raise RuntimeError(f"sitting {row.sitting_id} is gone under its lock")
    why, at = ended
    actor = None if why == "deadline" else by
    record(t, row.lab_session_id, "end", actor, row.sitting_id, reason=why)
    t.after_commit(partial(log.info, "sitting_ended", engine="E2", lab_session_id=row.lab_session_id,
                           sitting_id=row.sitting_id, user_id=row.user_id, reason=why, by=actor))
    tell(t, row.user_id, row.sitting_id, "end", at)
    if row.kind == EXAM:
        t.after_commit(partial(close_sockets, [row.user_id]))


def tell(t: Tx, user_id: str, sitting_id: int, kind: str, at: datetime) -> None:
    """The student's own pages, after the COMMIT, on user:<user_id>; they read the sitting again."""
    t.after_commit(partial(push, {"type": "sitting", "sitting_id": sitting_id, "user_id": user_id, "kind": kind,
                                  "at": at.isoformat()}))


def push(event: dict[str, Any]) -> None:
    engines().e4.publish(event)


def close_sockets(user_ids: list[str]) -> None:
    engines().e4.sittings_ended(user_ids)


def _bind(sitting_id: int, login: str) -> bool:
    with tx("E2") as t:
        row = _this(t, sitting_id)
        if row.ended or row.time_up:
            return False
        return row.kind == PRACTICE or _take(t, row, login, None)


def _take(t: Tx, row: _Row, login: str, address: str | None) -> bool:
    """bind()'s rule for the open lab sitting row, locked in t."""
    if row.bound == login:
        return True
    if row.bound is not None and t.execute(_LOGIN_LIVES, (row.bound,)).fetchone() is not None:
        return False
    t.execute(_BIND, (login, address, row.sitting_id))
    record(t, row.lab_session_id, "bind", row.user_id, row.sitting_id)
    t.after_commit(partial(log.info, "sitting_bound", engine="E2", lab_session_id=row.lab_session_id,
                           sitting_id=row.sitting_id, user_id=row.user_id))
    return True


def _counts(counts: Mapping[str, int]) -> dict[str, int]:
    """The three counts of a page, judged before any lock."""
    if set(counts) != set(FLAGS):
        raise ApiError(400, f"must be the counts {', '.join(FLAGS)}", "counts")
    for name in FLAGS:
        if type(counts[name]) is not int or not 0 <= counts[name] <= FLAG_MAX:
            raise ApiError(400, f"must be an integer from 0 to {FLAG_MAX}", name)
    return {name: counts[name] for name in FLAGS}


def _record_flags(sitting_id: int, counts: Mapping[str, Any]) -> bool:
    with tx("E2") as t:
        row = _this(t, sitting_id)
        if row.kind != EXAM or row.ended or row.time_up:
            return False
        so_far = t.execute(_FLAGS_SO_FAR, (sitting_id,)).fetchone()
        if so_far is None or so_far[0] >= FLAGS_MAX or so_far[1]:
            return False
        record(t, row.lab_session_id, "flags", row.user_id, sitting_id, **counts)
        return True
