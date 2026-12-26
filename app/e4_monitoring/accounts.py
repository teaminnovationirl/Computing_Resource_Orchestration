"""Accounts that people open themselves (slice E4-10, docs/plans/E4-10.md; PRODUCT_SPEC section 19, D-374 to D-377).

lock_accounts() is the only place that locks accounts for a change: in one order, and FOR NO KEY UPDATE, since E2 inserts a
job while it holds its own lock and that job's foreign key waits for a FOR UPDATE on its student's row. Every change reads
the account under that lock and decides from what it reads. Who did it, and from where, is one row of account_events in
the same transaction. Neither a password nor a code is ever logged.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Final, Literal, NamedTuple

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict

from app.common.db import Tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.e4_monitoring.auth import (ANYONE, LOGIN_REQUIRED, PUBLIC, TOKEN_BYTES, Auth, Caller, Login, RouteClass, access,
                                    auth_of, canonical, logged_in, new_password, signed_in, start_session, token_hash,
                                    typed_id, typed_secret)
from app.e4_monitoring.classlist import Unreadable, read_usn

Kind = Literal["created", "signed_up", "accepted", "refused", "named", "blocked", "unblocked", "code_made", "code_used",
               "password_reset"]  # account_events' CHECK
ADDRESS_MAX: Final = 64            # characters, account_events' CHECK
ALPHABET: Final = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 31: nobody misreads or mishears one of them (D-377)
CLASS_CODE: Final = 8              # characters
PERSONAL_CODE: Final = 12          # a setup code's too
WAITING_MAX: Final = 100           # accounts that wait for one class's teacher (D-377)
# What a page shows as it is
TAKEN: Final = ("this USN has an account already: log in with the password you chose. If you never chose one, "
                "tell your teacher")
STAFF_ID: Final = "this is the ID of a teacher or an administrator, who start with a personal code"
CODE_OPEN: Final = "your teacher made a personal code for this USN: use that code"
NO_CLASS_CODE: Final = "no class has this code now: ask your teacher for the one that is open"
WAITING_FULL: Final = "too many sign ups are waiting for this class: tell your teacher"
NO_CODE: Final = "the user ID or the code is wrong, or the code was used already or is too old: ask for a new one"
OLD_WRONG: Final = "is not your password"

_LOCK: Final = ('SELECT user_id, role, name, status FROM users WHERE upper(user_id COLLATE "C") = ANY(%s) '
                'ORDER BY upper(user_id COLLATE "C") FOR NO KEY UPDATE')
_RECORD: Final = ("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT e.user_id, %s, e.kind, %s, %s "
                  "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS e (kind, user_id, n) ORDER BY e.n")
# FOR NO KEY UPDATE: whoever changes a class or its students, a sign up included, does so one after the other
_CLASS_OF: Final = ("SELECT class_id FROM classes WHERE signup_code = %s AND signup_ends_at > clock_timestamp() "
                    "FOR NO KEY UPDATE")
_NEW: Final = "INSERT INTO users (user_id, role, status) VALUES (%s, 'student', 'new') ON CONFLICT DO NOTHING"
_STANDING: Final = (
    "SELECT u.role, u.status, EXISTS (SELECT 1 FROM personal_codes WHERE user_id = u.user_id "
    "AND expires_at > clock_timestamp()), EXISTS (SELECT 1 FROM class_members WHERE user_id = u.user_id AND class_id = %s) "
    "FROM users u WHERE upper(u.user_id COLLATE \"C\") = %s")
_WAIT: Final = ("SELECT count(*) FROM users u CROSS JOIN LATERAL (SELECT class_id FROM account_events "
                "WHERE user_id = u.user_id AND kind = 'signed_up' ORDER BY event_id DESC LIMIT 1) e "
                "WHERE u.status = 'waiting' AND e.class_id = %s")
_OPEN_ACCOUNT: Final = "UPDATE users SET password_hash = %s, status = %s WHERE user_id = %s"
_HAS_CODE: Final = ("SELECT u.user_id, c.user_id IS NOT NULL FROM users u LEFT JOIN personal_codes c ON c.user_id = u.user_id "
                    "AND c.code_hash = %s AND c.expires_at > clock_timestamp() WHERE upper(u.user_id COLLATE \"C\") = %s")
_USE_CODE: Final = ("DELETE FROM personal_codes WHERE user_id = %s AND code_hash = %s "
                    "AND expires_at > clock_timestamp()")
_NEW_HASH: Final = ("UPDATE users SET password_hash = %s WHERE user_id = %s AND status = 'active' "
                           "AND password_hash = %s")
_OTHER_LOGINS: Final = "DELETE FROM login_sessions WHERE user_id = %s AND token_hash <> %s RETURNING token_hash"
_ASKED: Final = ("SELECT DISTINCT ON (user_id) user_id, class_id FROM account_events WHERE kind = 'signed_up' "
                 "AND user_id = ANY(%s) ORDER BY user_id, event_id DESC")


class Account(NamedTuple):
    """An account as it is while its row is locked; user_id is the stored spelling."""
    user_id: str
    role: str
    name: str | None
    status: str


@dataclass(frozen=True)
class By:
    """Who changes an account, and from which address: no actor for a script on the server's own PC."""
    actor_id: str | None
    address: str


SCRIPT: Final = By(None, "server")


def lock_accounts(t: Tx, user_ids: Sequence[str]) -> list[Account]:
    """The accounts of user_ids, in any spelling, locked until t ends, in the order of their IDs; one that does not exist
    is left out. Read anything else that a decision needs in a later statement: this one sees the other tables as they
    were before it waited."""
    return [Account(*row) for row in t.execute(_LOCK, ([canonical(typed) for typed in user_ids],)).fetchall()]


def record_each(t: Tx, events: Iterable[tuple[Kind, str]], by: By, class_id: int | None = None) -> None:
    """One row for each (kind, user_id), in their order, in one statement: user_ids as they are stored."""
    pairs = list(events)
    if pairs:
        t.execute(_RECORD, (by.actor_id, class_id, by.address[:ADDRESS_MAX], [kind for kind, _ in pairs],
                            [user_id for _, user_id in pairs]))


def record(t: Tx, kind: Kind, user_ids: Sequence[str], by: By, class_id: int | None = None) -> None:
    """One event an account, in the order given: user_ids as they are stored."""
    record_each(t, ((kind, user_id) for user_id in user_ids), by, class_id)


def class_asked(t: Tx, user_ids: Sequence[str]) -> dict[str, int]:
    """The class whose code each of user_ids (as stored) used last, for those who ever used one. Read it after their
    accounts are locked, in this statement of its own, so that it is the latest (R1)."""
    return dict(t.execute(_ASKED, (list(user_ids),)).fetchall())


def new_code(length: int) -> str:
    """A class code, a personal code or a setup code."""
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def typed_code(typed: str, length: int, field: str) -> str:
    """A typed code without its dashes and spaces, in capitals; ApiError 400 on field for what can be none."""
    cut = re.sub(r"[-\s]", "", typed)
    code = cut.upper() if cut.isascii() else ""
    if len(code) != length or not set(code) <= set(ALPHABET):
        raise ApiError(400, f"a code has {length} letters and digits, without 0, 1, I, L and O", field)
    return code


def code_hash(code: str) -> str:
    """The SHA-256 of a personal code: all that is stored of it. No bcrypt: 31^12 codes cannot be tried in 7 days."""
    return hashlib.sha256(code.encode("ascii")).hexdigest()


# --- sign up --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SignedUp:
    """What a sign up made of user_id's account: login is None while it waits for the teacher."""
    user_id: str
    login: Login | None


def _standing(t: Tx, class_id: int, usn: str) -> bool:
    """Whether usn is on class_id's list, and so works at once. ApiError 409 when it may not sign up at all: an account
    that somebody opened, a teacher's, one with an open personal code (whoever took the USN could else take it again with
    the code on the projector), or a class for which too many wait."""
    row = t.execute(_STANDING, (class_id, usn)).fetchone()
    listed = False
    if row is not None:
        role, status, has_code, listed = row
        if role != "student":
            raise ApiError(409, STAFF_ID)
        if status != "new":
            raise ApiError(409, TAKEN)
        if has_code:
            raise ApiError(409, CODE_OPEN)
    if not listed:
        waiting = t.execute(_WAIT, (class_id,)).fetchone()
        if waiting is None or waiting[0] >= WAITING_MAX:
            raise ApiError(409, WAITING_FULL)
    return listed


def _class_of(t: Tx, code: str) -> int:
    """The class whose sign up is open with code, locked until t ends; ApiError 400 for none."""
    row = t.execute(_CLASS_OF, (code,)).fetchone()
    if row is None:
        raise ApiError(400, NO_CLASS_CODE, "class_code")
    return row[0]


def _look(code: str, usn: str) -> None:
    with tx("E4") as t:
        _standing(t, _class_of(t, code), usn)


def _sign_up(code: str, usn: str, hashed: str, token: str, ttl_s: float, address: str) -> tuple[str, int, bool]:
    with tx("E4") as t:
        class_id = _class_of(t, code)
        t.execute(_NEW, (usn,))  # so that there is a row to lock; a refusal below takes it back
        [account] = lock_accounts(t, [usn])
        listed = _standing(t, class_id, usn)
        t.execute(_OPEN_ACCOUNT, (hashed, "active" if listed else "waiting", account.user_id))
        record(t, "signed_up", [account.user_id], By(account.user_id, address), class_id)
        if listed and not start_session(t, token, account.user_id, ttl_s, hashed):
            raise RuntimeError("the account signed up a moment ago is not active")
        return account.user_id, class_id, listed


def sign_up(auth: Auth, user_id: str, class_code: str, password: str, address: str) -> SignedUp:
    """user_id's first password, with the code of a class: active and logged in when the class's list has it, else waiting
    for the class's teacher. ApiError: 400 for a field that cannot be or a code that is not open; 409 as _standing()
    says; 429 without a place for the hash. Everything is looked at before the hash and again under the locks of the
    class and the account, since the hash takes its time."""
    usn = typed_id(user_id)
    try:
        read_usn(usn)
    except Unreadable as bad:
        raise ApiError(400, str(bad), "user_id") from None
    code, secret = typed_code(class_code, CLASS_CODE, "class_code"), new_password(password, usn)
    _look(code, usn)
    hashed, token = auth.hash(secret, address), secrets.token_urlsafe(TOKEN_BYTES)
    stored_id, class_id, listed = retrying(partial(_sign_up, code, usn, hashed, token_hash(token), auth.ttl_s, address))
    log.info("signed_up", engine="E4", user_id=stored_id, class_id=class_id, waiting=not listed, address=address)
    return SignedUp(stored_id, Login(token, "student", stored_id) if listed else None)


# --- a personal code, one's own password ----------------------------------------------------------------------------

def _has_code(usn: str, hashed: str) -> tuple[str | None, bool]:
    """The stored ID of usn, None without an account, and whether it has the open code of this hash."""
    with tx("E4") as t:
        row = t.execute(_HAS_CODE, (hashed, usn)).fetchone()
    return (None, False) if row is None else (row[0], row[1])


def _use_code(usn: str, code: str, hashed: str, token: str, ttl_s: float, address: str) -> Account:
    with tx("E4") as t:
        for account in lock_accounts(t, [usn]):
            if account.status != "new" or t.execute(_USE_CODE, (account.user_id, code)).rowcount == 0:
                break
            t.execute(_OPEN_ACCOUNT, (hashed, "active", account.user_id))
            record(t, "code_used", [account.user_id], By(account.user_id, address))
            if not start_session(t, token, account.user_id, ttl_s, hashed):
                raise RuntimeError("the account opened a moment ago is not active")
            return account
        raise ApiError(401, NO_CODE)


def use_code(auth: Auth, user_id: str, code: str, password: str, address: str) -> Login:
    """The password that the holder of user_id's personal code chooses; the code is used up and the person logged in.
    ApiError: 400 for a field that cannot be; 401, one text, for a wrong, used or expired code and an unknown user, each
    counted as a failed login; 429 while the throttle refuses, or without a place for the hash."""
    usn, typed = typed_id(user_id), typed_code(code, PERSONAL_CODE, "code")
    secret, looked_for = new_password(password, usn), code_hash(typed)
    with auth.trial(usn, address) as seen:
        stored_id, seen.outcome = _has_code(usn, looked_for)
    if not seen.outcome:
        auth.report(seen, stored_id, address, "code_failed")
        raise ApiError(401, NO_CODE)
    hashed, token = auth.hash(secret, address), secrets.token_urlsafe(TOKEN_BYTES)
    account = retrying(partial(_use_code, usn, looked_for, hashed, token_hash(token), auth.ttl_s, address))
    log.info("code_used", engine="E4", user_id=account.user_id, address=address)
    return Login(token, account.role, account.user_id)


def _change_password(user_id: str, old: str, new: str, kept: str) -> list[str]:
    with tx("E4") as t:
        lock_accounts(t, [user_id])
        if t.execute(_NEW_HASH, (new, user_id, old)).rowcount == 0:
            raise ApiError(401, LOGIN_REQUIRED)  # blocked, or given a personal code, since the check
        return [token for token, in t.execute(_OTHER_LOGINS, (user_id, kept))]


def change_password(auth: Auth, user_id: str, old: str, password: str, kept: str, address: str) -> list[str]:
    """user_id's new password; the hashes of the logins it ended, all but kept. ApiError: 400 for a password that cannot
    be, or for a wrong old one, which counts as a failed login; 401 when the account changed meanwhile; 429."""
    secret, given = new_password(password, user_id), typed_secret(old, "old_password")
    found = auth.confirm(canonical(user_id), given, address)
    if found is None:
        raise ApiError(400, OLD_WRONG, "old_password")
    ended = retrying(partial(_change_password, user_id, found.password_hash, auth.hash(secret, address), kept))
    log.info("password_changed", engine="E4", user_id=user_id, logins_ended=len(ended), address=address)
    return ended


# --- routes ---------------------------------------------------------------------------------------------------------

class SignUpBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    class_code: str
    password: str


class CodeBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    code: str
    password: str


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    old_password: str
    password: str


router = APIRouter()


@router.post("/auth/signup", status_code=201)
def signup(body: SignUpBody, request: Request,
           caller: Annotated[Caller, access(RouteClass.ALWAYS, PUBLIC)]) -> dict[str, str]:
    done = sign_up(auth_of(request), body.user_id, body.class_code, body.password, caller.address)
    if done.login is None:
        return {"status": "waiting", "user_id": done.user_id}
    return {"status": "active", **logged_in(done.login)}


@router.post("/auth/code")
def personal_code(body: CodeBody, request: Request,
                  caller: Annotated[Caller, access(RouteClass.ALWAYS, PUBLIC)]) -> dict[str, str]:
    return logged_in(use_code(auth_of(request), body.user_id, body.code, body.password, caller.address))


@router.put("/me/password", status_code=204)
def my_password(body: PasswordBody, request: Request,
                caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]) -> Response:
    user, kept = signed_in(caller), caller.token_hash or ""  # a caller with a user has a token
    for ended in change_password(auth_of(request), user.user_id, body.old_password, body.password, kept, caller.address):
        request.app.state.hub.close_token(ended)
    return Response(status_code=204)
