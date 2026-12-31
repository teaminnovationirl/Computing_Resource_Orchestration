"""Classes: a teacher's students, the class list's import and the code that opens the sign up (slice E4-10, docs/plans/
E4-10.md sections 2 and 3; D-374 to D-384).

A class belongs to one teacher; its teacher and the administrators reach it, and to anybody else it does not exist (404).
Every change locks the class's row first and the accounts after it (lock_accounts()), so a sign up, an import and a single
add decide one after the other. add_members() is the import and the single add: it makes the accounts that are missing,
without a password, never changes one that somebody has opened, and takes nobody out. A class code is on a projector for
two hours and is stored as it is; it is never logged. Whoever comes into a class or leaves it has an event that names it
(D-381): being in one is what lets its teacher read the account and make a code for it.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Annotated, Final

import psycopg
from fastapi import APIRouter, Depends, Request, Response
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import Scope

from app.common.db import Tx, retrying, tx
from app.common.errors import ApiError, NotFound
from app.common.logging import log
from app.common.types import User
from app.e4_monitoring.accounts import (CLASS_CODE, CLASS_MAX, By, Kind, by_caller, class_asked, class_full, lock_accounts,
                                        new_code, own_class, reaches_all, record, record_each)
from app.e4_monitoring.auth import (LOGIN_REQUIRED, STAFF, TEACHERS, USER_ID, Caller, RouteClass, access, canonical,
                                    signed_in)
from app.e4_monitoring.classlist import Listed, Unreadable, parse, read_usn, typed_name
from app.e4_monitoring.joblog import MAX_ID

CLASSES_MAX: Final = 50            # a teacher (D-377)
SIGNUP_S: Final = 7200             # a class code opens the sign up for 2 hours
IS_STAFF: Final = "is the ID of a teacher or an administrator"
NAME_TAKEN: Final = "another class of this teacher has that name"
_LIST_PATH: Final = re.compile(r"/api/classes/[0-9]{1,19}/list")

_LOCK: Final = "SELECT 1 FROM classes WHERE class_id = %s FOR NO KEY UPDATE"
_MAKE: Final = ("INSERT INTO classes (faculty_id, name) SELECT %s, %s WHERE (SELECT count(*) FROM classes "
                "WHERE faculty_id = %s) < %s RETURNING class_id")
_RENAME: Final = "UPDATE classes SET name = %s WHERE class_id = %s"
# FOR SHARE: a block of this teacher under way comes first, or waits and then ends the sign up (D-384)
_STILL: Final = "SELECT 1 FROM users WHERE user_id = %s AND status = 'active' FOR SHARE"
_OPEN: Final = ("UPDATE classes SET signup_code = %s, signup_ends_at = clock_timestamp() + make_interval(secs => %s) "
                "WHERE class_id = %s RETURNING signup_ends_at")
_CLOSE: Final = "UPDATE classes SET signup_code = NULL, signup_ends_at = NULL WHERE class_id = %s"
# In the order of the IDs: two lists with the same new USNs in opposite order would else wait for each other
_ACCOUNTS: Final = ("INSERT INTO users (user_id, role, name, status) SELECT n.user_id, 'student', n.name, 'new' "
                    "FROM unnest(%s::text[], %s::text[]) AS n (user_id, name) ORDER BY n.user_id COLLATE \"C\" "
                    "ON CONFLICT DO NOTHING RETURNING user_id")
_MEMBERS: Final = ("SELECT m.user_id, u.name FROM class_members m JOIN users u USING (user_id) WHERE m.class_id = %s "
                   "ORDER BY m.user_id")
_CHANGE: Final = ("UPDATE users u SET name = n.name, status = CASE WHEN n.accepted THEN 'active' ELSE u.status END "
                  "FROM unnest(%s::text[], %s::text[], %s::boolean[]) AS n (user_id, name, accepted) "
                  "WHERE u.user_id = n.user_id")
_JOIN: Final = "INSERT INTO class_members (class_id, user_id) SELECT %s, n.user_id FROM unnest(%s::text[]) AS n (user_id)"
_LEAVE: Final = ("DELETE FROM class_members WHERE class_id = %s AND user_id = (SELECT user_id FROM users "
                 "WHERE upper(user_id COLLATE \"C\") = %s) RETURNING user_id")
_CLASSES: Final = (
    "WITH waiting AS (SELECT e.class_id, count(*) AS n FROM users u CROSS JOIN LATERAL (SELECT class_id FROM "
    "account_events WHERE user_id = u.user_id AND kind = 'signed_up' ORDER BY event_id DESC LIMIT 1) e "
    "WHERE u.status = 'waiting' GROUP BY e.class_id) "
    "SELECT c.class_id, c.name, c.faculty_id, f.name, m.students, m.signed_up, coalesce(w.n, 0), "
    "CASE WHEN c.signup_ends_at > clock_timestamp() THEN c.signup_ends_at END FROM classes c "
    "JOIN users f ON f.user_id = c.faculty_id CROSS JOIN LATERAL (SELECT count(*) AS students, "
    "count(u.password_hash) AS signed_up FROM class_members JOIN users u USING (user_id) WHERE class_id = c.class_id) m "
    "LEFT JOIN waiting w ON w.class_id = c.class_id WHERE c.faculty_id = %s OR %s ORDER BY c.faculty_id, c.name")
_CLASS: Final = (
    "SELECT c.name, c.faculty_id, f.name, c.signup_code, c.signup_ends_at, c.signup_ends_at > clock_timestamp(), "
    "clock_timestamp() FROM classes c JOIN users f ON f.user_id = c.faculty_id "
    "WHERE c.class_id = %s AND (c.faculty_id = %s OR %s)")
# When and from where each student last opened the account: five from one PC are seen at a glance
_STUDENTS: Final = (
    "SELECT u.user_id, u.name, u.status, e.at, e.address FROM class_members m JOIN users u USING (user_id) "
    "LEFT JOIN LATERAL (SELECT at, address FROM account_events WHERE user_id = u.user_id "
    "AND kind IN ('signed_up', 'code_used') ORDER BY event_id DESC LIMIT 1) e ON u.password_hash IS NOT NULL "
    "WHERE m.class_id = %s ORDER BY u.user_id")
_WAITING: Final = (
    "SELECT u.user_id, u.name, e.at, e.address FROM users u CROSS JOIN LATERAL (SELECT class_id, at, address FROM "
    "account_events WHERE user_id = u.user_id AND kind = 'signed_up' ORDER BY event_id DESC LIMIT 1) e "
    "WHERE u.status = 'waiting' AND e.class_id = %s ORDER BY u.user_id")


def is_class_list(scope: Scope) -> bool:
    """Whether an HTTP request is POST /api/classes/{id}/list, whose body may have LIST_MAX_BYTES (api.EdgeMiddleware)."""
    return scope["method"] == "POST" and _LIST_PATH.fullmatch(scope["path"]) is not None


# --- the import and the single add ----------------------------------------------------------------------------------

class StaffListed(Exception):
    """A student of the list has a teacher's or an administrator's ID: nothing is written."""

    def __init__(self, listed: Listed) -> None:
        super().__init__(f"{listed.user_id} {IS_STAFF}")
        self.listed = listed


@dataclass
class Added:
    """What add_members() did. joined are the accounts there were before that joined the class, names_kept those whose name
    is not the list's, not_in_file the class's other students, whom it leaves in."""
    added: int = 0
    already: int = 0
    new_accounts: int = 0
    joined: list[str] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    names_kept: list[dict[str, str]] = field(default_factory=list)
    not_in_file: list[dict[str, str | None]] = field(default_factory=list)


def add_members(t: Tx, class_id: int, rows: Sequence[Listed], by: By) -> Added:
    """rows, each user_id once, become students of class_id, whose row this locks. One without an account gets one with
    the list's name and no password. One that waits with this class's code becomes active with the list's name, as if the
    list had come first (R1). Any other that somebody has opened keeps its password, its state and the name it has.
    StaffListed for a teacher's ID, ApiError 409 over CLASS_MAX, NotFound without the class: t must then roll back. As many
    statements for 500 rows as for one."""
    if t.execute(_LOCK, (class_id,)).fetchone() is None:
        raise NotFound(f"class {class_id}")
    listed = {row.user_id: row for row in rows}
    made = {user_id for user_id, in t.execute(_ACCOUNTS, ([row.user_id for row in rows], [row.name for row in rows]))}
    accounts = lock_accounts(t, list(listed))
    staff = [listed[canonical(account.user_id)] for account in accounts if account.role != "student"]
    if staff:
        raise StaffListed(min(staff))
    members: dict[str, str | None] = dict(t.execute(_MEMBERS, (class_id,)).fetchall())
    joining = [account.user_id for account in accounts if account.user_id not in members]
    if len(members) + len(joining) > CLASS_MAX:
        raise class_full(len(members) + len(joining))
    waiting = [account.user_id for account in accounts if account.status == "waiting"]
    asked = class_asked(t, waiting) if waiting else {}
    done = Added(len(joining), len(accounts) - len(joining), len(made), [user_id for user_id in joining if user_id not in made])
    changes: list[tuple[str, str, bool]] = []
    events: list[tuple[Kind, str]] = []
    joined = set(joining)
    for account in accounts:
        name = listed[canonical(account.user_id)].name
        accepted = asked.get(account.user_id) == class_id
        if account.user_id in made:
            events.append(("created", account.user_id))
        elif accepted:
            changes.append((account.user_id, name, True))
            events.append(("accepted", account.user_id))
            done.accepted.append(account.user_id)
        elif account.name is None or account.status == "new":
            if account.name != name:
                changes.append((account.user_id, name, False))
                events.append(("named", account.user_id))
        elif account.name.casefold() != name.casefold():
            done.names_kept.append({"user_id": account.user_id, "name": account.name, "in_file": name})
        if account.user_id in joined:
            events.append(("joined", account.user_id))
    if changes:
        t.execute(_CHANGE, tuple(list(column) for column in zip(*changes, strict=True)))
    if joining:
        t.execute(_JOIN, (class_id, joining))
    record_each(t, events, by, class_id)
    found = {account.user_id for account in accounts}
    done.not_in_file = [{"user_id": user_id, "name": name} for user_id, name in members.items() if user_id not in found]
    return done


# --- routes ---------------------------------------------------------------------------------------------------------

class NameBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str


class StudentBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    name: str


router = APIRouter()
ClassId = Annotated[int, PathParam(ge=1, le=MAX_ID)]
_STAFF: Final = access(RouteClass.BLOCKED, STAFF)  # one object: a route that reads a file after it checks the caller once


def _unique_name(change: partial[int]) -> int:
    """change's result; ApiError 409 when the teacher has a class of that name."""
    try:
        return retrying(change)
    except psycopg.errors.UniqueViolation as exc:
        if exc.diag.constraint_name != "classes_name_uk":
            raise
        raise ApiError(409, NAME_TAKEN, "name") from None


def _make(user: User, name: str) -> int:
    with tx("E4") as t:
        lock_accounts(t, [user.user_id])  # one new class of a teacher after the other, so the count below holds
        row = t.execute(_MAKE, (user.user_id, name, user.user_id, CLASSES_MAX)).fetchone()
        if row is None:
            raise ApiError(409, f"a teacher has at most {CLASSES_MAX} classes")
        return row[0]


def _rename(user: User, class_id: int, name: str) -> int:
    with tx("E4") as t:
        own_class(t, user, class_id)
        t.execute(_RENAME, (name, class_id))
    return class_id


def _add(user: User, class_id: int, rows: Sequence[Listed], by: By) -> Added:
    with tx("E4") as t:
        own_class(t, user, class_id)
        return add_members(t, class_id, rows, by)


@router.get("/classes")
def list_classes(caller: Annotated[Caller, _STAFF]) -> list[dict[str, object]]:
    user = signed_in(caller)
    with tx("E4") as t:
        rows = t.execute(_CLASSES, (user.user_id, reaches_all(user))).fetchall()
    return [{"class_id": row[0], "name": row[1], "faculty_id": row[2], "faculty_name": row[3], "students": row[4],
             "signed_up": row[5], "waiting": row[6], "signup_ends_at": None if row[7] is None else row[7].isoformat()}
            for row in rows]


@router.post("/classes", status_code=201)
def make_class(body: NameBody, caller: Annotated[Caller, access(RouteClass.BLOCKED, TEACHERS)]) -> dict[str, object]:
    user, name = signed_in(caller), typed_name(body.name)
    class_id = _unique_name(partial(_make, user, name))
    log.info("class_made", engine="E4", class_id=class_id, user_id=user.user_id)
    return {"class_id": class_id, "name": name}


@router.get("/classes/{class_id}")
def read_class(class_id: ClassId, caller: Annotated[Caller, _STAFF]) -> dict[str, object]:
    user = signed_in(caller)
    with tx("E4") as t:
        head = t.execute(_CLASS, (class_id, user.user_id, reaches_all(user))).fetchone()
        if head is None:
            raise NotFound(f"class {class_id}")
        students = t.execute(_STUDENTS, (class_id,)).fetchall()
        waiting = t.execute(_WAITING, (class_id,)).fetchall()
    name, faculty_id, faculty_name, code, ends_at, is_open, now = head
    return {"class_id": class_id, "name": name, "faculty_id": faculty_id, "faculty_name": faculty_name,
            "signup": {"class_code": code, "ends_at": ends_at.isoformat()} if is_open else None,
            "members": [{"user_id": user_id, "name": theirs, "status": status, "at": None if at is None else at.isoformat(),
                         "address": address} for user_id, theirs, status, at, address in students],
            "waiting": [{"user_id": user_id, "name": theirs, "at": at.isoformat(), "address": address}
                        for user_id, theirs, at, address in waiting],
            "server_now": now.isoformat()}


@router.put("/classes/{class_id}")
def rename_class(class_id: ClassId, body: NameBody, caller: Annotated[Caller, _STAFF]) -> dict[str, object]:
    name = typed_name(body.name)
    return {"class_id": _unique_name(partial(_rename, signed_in(caller), class_id, name)), "name": name}


async def _list_file(request: Request, _caller: Annotated[Caller, _STAFF]) -> bytes:
    """The class list's bytes, read once the caller is known to be staff. The edge has their cap and their deadline."""
    try:
        return await request.body()
    except ClientDisconnect:
        raise StarletteHTTPException(400) from None


@router.post("/classes/{class_id}/list")
def import_list(class_id: ClassId, data: Annotated[bytes, Depends(_list_file)],
                caller: Annotated[Caller, _STAFF]) -> dict[str, object]:
    by, found = by_caller(caller), parse(data)
    try:
        done = retrying(partial(_add, signed_in(caller), class_id, found.rows, by))
    except StaffListed as bad:
        raise ApiError(400, f"line {bad.listed.line}: {bad}", "file") from None
    log.info("class_list", engine="E4", class_id=class_id, user_id=by.actor_id, address=by.address, rows=len(found.rows),
             added=done.added, new_accounts=done.new_accounts, accepted=len(done.accepted), joined=done.joined)
    return {"added": done.added, "already": done.already, "new_accounts": done.new_accounts, "accepted": done.accepted,
            "names_kept": done.names_kept, "not_in_file": done.not_in_file, "read_as": found.read_as}


@router.post("/classes/{class_id}/members")
def add_student(class_id: ClassId, body: StudentBody, caller: Annotated[Caller, _STAFF]) -> dict[str, object]:
    try:
        user_id = read_usn(body.user_id)
    except Unreadable as bad:
        raise ApiError(400, str(bad), "user_id") from None
    row, by = Listed(1, user_id, typed_name(body.name)), by_caller(caller)
    try:
        done = retrying(partial(_add, signed_in(caller), class_id, [row], by))
    except StaffListed:
        raise ApiError(400, IS_STAFF, "user_id") from None
    if done.added:
        _moved("student_added", class_id, user_id, by)
    return {"added": done.added, "already": done.already, "new_accounts": done.new_accounts, "accepted": done.accepted,
            "names_kept": done.names_kept}


def _moved(done: str, class_id: int, user_id: str, by: By) -> None:
    """A student who joins or leaves a class: that is what lets its teacher read the account and make a code for it."""
    log.info(done, engine="E4", class_id=class_id, user_id=user_id, actor=by.actor_id, address=by.address)


def _take_out(user: User, class_id: int, user_id: str, by: By) -> None:
    with tx("E4") as t:
        own_class(t, user, class_id)
        row = t.execute(_LEAVE, (class_id, user_id)).fetchone()
        if row is None:
            raise NotFound(f"no such student in class {class_id}")
        record(t, "left", [row[0]], by, class_id)


@router.delete("/classes/{class_id}/members/{user_id}", status_code=204)
def take_out(class_id: ClassId, user_id: str, caller: Annotated[Caller, _STAFF]) -> Response:
    """The student leaves the class; the account, its password and its jobs stay."""
    typed, by = canonical(user_id), by_caller(caller)
    if USER_ID.fullmatch(typed) is None:
        raise NotFound("no such account")
    retrying(partial(_take_out, signed_in(caller), class_id, typed, by))
    _moved("student_taken_out", class_id, typed, by)
    return Response(status_code=204)


def _open_signup(user: User, class_id: int) -> tuple[str, str]:
    code = new_code(CLASS_CODE)
    with tx("E4") as t:
        own_class(t, user, class_id)
        if t.execute(_STILL, (user.user_id,)).fetchone() is None:
            raise ApiError(401, LOGIN_REQUIRED)  # blocked, or given a personal code, since the request was let in
        row = t.execute(_OPEN, (code, SIGNUP_S, class_id)).fetchone()
    if row is None:
        raise NotFound(f"class {class_id}")  # own_class() holds its row
    return code, row[0].isoformat()


def _close_signup(user: User, class_id: int) -> None:
    with tx("E4") as t:
        own_class(t, user, class_id)
        t.execute(_CLOSE, (class_id,))


@router.post("/classes/{class_id}/signup")
def open_signup(class_id: ClassId, caller: Annotated[Caller, _STAFF]) -> dict[str, str]:
    """A new class code, which ends the one before it."""
    code, ends_at = retrying(partial(_open_signup, signed_in(caller), class_id))
    log.info("signup_opened", engine="E4", class_id=class_id, user_id=signed_in(caller).user_id, ends_at=ends_at)
    return {"class_code": code, "ends_at": ends_at}


@router.delete("/classes/{class_id}/signup", status_code=204)
def close_signup(class_id: ClassId, caller: Annotated[Caller, _STAFF]) -> Response:
    retrying(partial(_close_signup, signed_in(caller), class_id))
    return Response(status_code=204)
