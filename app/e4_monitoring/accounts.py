"""Accounts that people open themselves (slice E4-10, docs/plans/E4-10.md; PRODUCT_SPEC section 19, D-374 to D-384).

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
from typing import Annotated, Final, Literal, LiteralString, NamedTuple

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.common.db import Tx, retrying, tx
from app.common.errors import ApiError, NotFound
from app.common.logging import log
from app.common.types import User
from app.e4_monitoring.auth import (ACTIVE, ADMINISTRATORS, ANYONE, LOGIN_REQUIRED, PUBLIC, STAFF, TOKEN_BYTES, USER_ID, Auth,
                                    Caller, Login, RouteClass, access, auth_of, canonical, logged_in, new_password,
                                    signed_in, start_session, token_hash, typed_id, typed_secret)
from app.e4_monitoring.classlist import Unreadable, read_usn, typed_name

Kind = Literal["created", "signed_up", "accepted", "refused", "named", "blocked", "unblocked", "code_made", "code_used",
               "password_reset", "joined", "left"]  # account_events' CHECK
OF_A_CLASS: Final = ("signed_up", "joined", "left")  # the kinds that name a class, and no other does: its CHECK too
ADDRESS_MAX: Final = 64            # characters, account_events' CHECK
ALPHABET: Final = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 31: nobody misreads or mishears one of them (D-377)
CLASS_CODE: Final = 8              # characters
PERSONAL_CODE: Final = 12          # a setup code's too
WAITING_MAX: Final = 100           # accounts that wait for one class's teacher (D-377)
CLASS_MAX: Final = 500             # students a class
CODE_S: Final = 7 * 86_400         # a personal code holds for 7 days
PEOPLE_PAGE: Final = 50
EVENTS_SHOWN: Final = 50           # the last ones, on an account's page
# What a page shows as it is
TAKEN: Final = ("this USN has an account already: log in with the password you chose. If you never chose one, "
                "tell your teacher")
STAFF_ID: Final = "this is the ID of a teacher or an administrator, who start with a personal code"
CODE_OPEN: Final = "a personal code was made for this USN: use that code, or ask your teacher for a new one"
NO_CLASS_CODE: Final = "no class has this code now: ask your teacher for the one that is open"
OTHER_LIST: Final = ("this USN is on another class's list: use your own class's code, or ask this teacher to add you to the "
                     "list")
WAITING_FULL: Final = "too many sign ups are waiting for this class: tell your teacher"
NO_CODE: Final = "the user ID or the code is wrong, or the code was used already or is too old: ask for a new one"
OLD_WRONG: Final = "is not your password"
NOT_WAITING: Final = "this account does not wait any more: load the page again"
IS_BLOCKED: Final = "this account is blocked: an administrator has to unblock it first"
NOT_FOR_YOURSELF: Final = "a personal code is for somebody else: change your own password on your account's page"
REFUSE_FIRST: Final = "this account waits for a teacher: accept or refuse it instead"
LAST_ADMINISTRATOR: Final = "this is the only administrator who can log in: make another one first"
CHANGED: Final = "this account has just changed: look at it again"
# Held while an administrator is made at the setup or loses their access, so that one is always left: it reads
# "CROSADMN" in ASCII, beside app/main.py's instance lock
ADMINISTRATORS_KEY: Final = 0x43524F5341444D4E

_LOCK: Final = ('SELECT user_id, role, name, status FROM users WHERE upper(user_id COLLATE "C") = ANY(%s) '
                'ORDER BY upper(user_id COLLATE "C") FOR NO KEY UPDATE')
_RECORD: Final = ("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT e.user_id, %s, e.kind, "
                  "CASE WHEN e.kind = ANY(%s) THEN %s::bigint END, %s "
                  "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS e (kind, user_id, n) ORDER BY e.n")
_CLASS_READ: Final = "SELECT class_id FROM classes WHERE signup_code = %s AND signup_ends_at > clock_timestamp()"
# Whoever changes a class or its students, a sign up included, does so one after the other
_CLASS_OF: Final = _CLASS_READ + " FOR NO KEY UPDATE"
_NEW: Final = "INSERT INTO users (user_id, role, status) VALUES (%s, 'student', 'new') ON CONFLICT DO NOTHING"
# An expired personal code counts too: its account was given back to its owner, whom a class code cannot tell from the
# one who took it (security review of step 5)
_STANDING: Final = (
    "SELECT u.role, u.status, EXISTS (SELECT 1 FROM personal_codes WHERE user_id = u.user_id), "
    "EXISTS (SELECT 1 FROM class_members WHERE user_id = u.user_id AND class_id = %s), "
    "EXISTS (SELECT 1 FROM class_members WHERE user_id = u.user_id) "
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
# Another teacher's class and one that does not exist are the same to the caller
_OWN: Final = "SELECT 1 FROM classes WHERE class_id = %s AND (faculty_id = %s OR %s) FOR NO KEY UPDATE"
# So are an account that is not in one of the teacher's classes and one that does not exist. With asked also one that waits
# for them: the class whose code it used last is theirs
_REACH: Final = (
    "SELECT u.user_id, u.role, u.name, u.status FROM users u WHERE upper(u.user_id COLLATE \"C\") = %(usn)s AND (%(all)s OR EXISTS "
    "(SELECT 1 FROM class_members m JOIN classes c USING (class_id) WHERE m.user_id = u.user_id AND c.faculty_id = %(who)s) "
    "OR (%(asked)s AND u.status = 'waiting' AND EXISTS (SELECT 1 FROM classes WHERE faculty_id = %(who)s AND class_id = "
    "(SELECT class_id FROM account_events WHERE user_id = u.user_id AND kind = 'signed_up' ORDER BY event_id DESC LIMIT 1))))")
_STORED: Final = 'SELECT user_id FROM users WHERE upper(user_id COLLATE "C") = %s'
_HOLD_ADMINISTRATORS: Final = "SELECT pg_advisory_xact_lock(%s)"
_ANOTHER_ADMINISTRATOR: Final = ("SELECT 1 FROM users WHERE role = 'administrator' AND status = 'active' "
                                 "AND user_id <> %s LIMIT 1")
_STATE: Final = "UPDATE users SET status = %s WHERE user_id = %s RETURNING status"
_UNBLOCK: Final = ("UPDATE users SET status = CASE WHEN password_hash IS NULL THEN 'new' ELSE 'active' END WHERE user_id = %s "
                   "RETURNING status")
_NAME: Final = "UPDATE users SET name = %s WHERE user_id = %s"
_CLOSE: Final = "UPDATE users SET status = 'new', password_hash = NULL WHERE user_id = %s"
_NO_LOGINS: Final = "DELETE FROM login_sessions WHERE user_id = %s"
_END_CODE: Final = ("UPDATE personal_codes SET expires_at = clock_timestamp() "
                    "WHERE user_id = %s AND expires_at > clock_timestamp()")
_GIVE_CODE: Final = ("INSERT INTO personal_codes (user_id, code_hash, expires_at) VALUES (%s, %s, clock_timestamp() + "
                     "make_interval(secs => %s)) ON CONFLICT (user_id) DO UPDATE SET code_hash = EXCLUDED.code_hash, "
                     "expires_at = EXCLUDED.expires_at RETURNING expires_at")
_IN_CLASS: Final = ("SELECT count(*), count(*) FILTER (WHERE user_id = %s) FROM class_members WHERE class_id = %s")
_JOIN: Final = "INSERT INTO class_members (class_id, user_id) VALUES (%s, %s)"
_ACCEPT: Final = "UPDATE users SET status = 'active', name = %s WHERE user_id = %s"
_NEW_STAFF: Final = "INSERT INTO users (user_id, role, name, status) VALUES (%s, %s, %s, 'new') ON CONFLICT DO NOTHING"
# EV002 keeps whoever is in a class or has a sitting a student, so both are asked before the role changes
_USED_BY: Final = ("SELECT EXISTS (SELECT 1 FROM class_members WHERE user_id = %(who)s), "
                   "EXISTS (SELECT 1 FROM jobs WHERE user_id = %(who)s), "
                   "EXISTS (SELECT 1 FROM sittings WHERE user_id = %(who)s)")
_TAKE_OVER: Final = "UPDATE users SET role = %s, name = %s, status = 'new', password_hash = NULL WHERE user_id = %s"
_OPEN_CODE: Final = "SELECT expires_at FROM personal_codes WHERE user_id = %s AND expires_at > clock_timestamp()"
# Of a student a teacher sees their own classes only, and no address of staff (D-380). That the student came into another
# teacher's class or left it is that teacher's; that they signed up is not: it says from where somebody took the USN
_CLASSES_OF: Final = ("SELECT c.class_id, c.name, c.faculty_id, f.name FROM class_members m JOIN classes c USING (class_id) "
                      "JOIN users f ON f.user_id = c.faculty_id WHERE m.user_id = %(user_id)s AND (%(all)s OR c.faculty_id = %(who)s) "
                      "ORDER BY c.name, c.class_id")
_EVENTS_OF: Final = (
    "SELECT e.kind, e.actor_id, a.name, c.class_id, c.name, CASE WHEN %(all)s OR a.role = 'student' OR e.actor_id IS NULL "
    "THEN e.address END, e.at FROM account_events e LEFT JOIN users a ON a.user_id = e.actor_id "
    "LEFT JOIN classes c ON c.class_id = e.class_id AND (%(all)s OR c.faculty_id = %(who)s) "
    "WHERE e.user_id = %(user_id)s AND (c.class_id IS NOT NULL OR e.kind NOT IN ('joined', 'left')) "
    "ORDER BY e.event_id DESC LIMIT %(limit)s")
# A teacher's classes, before the teacher's own row: whoever opens one's sign up locks them in this order too
_HOLD_CLASSES: Final = "SELECT 1 FROM classes WHERE faculty_id = %s ORDER BY class_id FOR NO KEY UPDATE"
_END_SIGNUPS: Final = ("UPDATE classes SET signup_code = NULL, signup_ends_at = NULL WHERE faculty_id = %s "
                       "AND signup_code IS NOT NULL")
# strpos(), not LIKE: a % or a _ is a character like any other
_PEOPLE: Final = (
    "SELECT user_id, name, role, status FROM users WHERE user_id > %(after)s "
    "AND (%(q)s = '' OR strpos(upper(user_id), upper(%(q)s)) > 0 OR strpos(lower(name), lower(%(q)s)) > 0) "
    "AND (%(role)s::text IS NULL OR role = %(role)s) AND (%(status)s::text IS NULL OR status = %(status)s) "
    "ORDER BY user_id LIMIT %(limit)s")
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
    """One row for each (kind, user_id), in their order, in one statement: user_ids as they are stored. class_id is the
    class of those that name one (OF_A_CLASS)."""
    pairs = list(events)
    if pairs:
        t.execute(_RECORD, (by.actor_id, list(OF_A_CLASS), class_id, by.address[:ADDRESS_MAX], [kind for kind, _ in pairs],
                            [user_id for _, user_id in pairs]))


def record(t: Tx, kind: Kind, user_ids: Sequence[str], by: By, class_id: int | None = None) -> None:
    """One event an account, in the order given: user_ids as they are stored."""
    record_each(t, ((kind, user_id) for user_id in user_ids), by, class_id)


def class_asked(t: Tx, user_ids: Sequence[str]) -> dict[str, int]:
    """The class whose code each of user_ids (as stored) used last, for those who ever used one. Read it after their
    accounts are locked, in this statement of its own, so that it is the latest (R1)."""
    return dict(t.execute(_ASKED, (list(user_ids),)).fetchall())


def by_caller(caller: Caller) -> By:
    return By(signed_in(caller).user_id, caller.address)


def reaches_all(user: User) -> bool:
    """Whether user may do to every class and account what a teacher may do to their own (choices C and D)."""
    return user.role == "administrator"


def own_class(t: Tx, user: User, class_id: int) -> None:
    """Locks class_id until t ends; NotFound unless user is its teacher or an administrator."""
    if t.execute(_OWN, (class_id, user.user_id, reaches_all(user))).fetchone() is None:
        raise NotFound(f"class {class_id}")


def class_full(students: int) -> ApiError:
    return ApiError(409, f"a class has at most {CLASS_MAX} students, and this would make {students}")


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
    that somebody opened, a teacher's, one with a personal code that nobody has used (whoever took the USN could else take
    it again with the code on the projector), one on other classes' lists alone (D-382: one PC with this class's code could
    else park another teacher's students), or a class for which too many wait."""
    row = t.execute(_STANDING, (class_id, usn)).fetchone()
    listed = False
    if row is not None:
        role, status, has_code, listed, in_a_class = row
        if role != "student":
            raise ApiError(409, STAFF_ID)
        if status != "new":
            raise ApiError(409, TAKEN)
        if has_code:
            raise ApiError(409, CODE_OPEN)
        if in_a_class and not listed:
            raise ApiError(409, OTHER_LIST)
    if not listed:
        waiting = t.execute(_WAIT, (class_id,)).fetchone()
        if waiting is None or waiting[0] >= WAITING_MAX:
            raise ApiError(409, WAITING_FULL)
    return listed


def _class_of(t: Tx, code: str, query: LiteralString = _CLASS_OF) -> int:
    """The class whose sign up is open with code, locked until t ends unless query only reads; ApiError 400 for none."""
    row = t.execute(query, (code,)).fetchone()
    if row is None:
        raise ApiError(400, NO_CLASS_CODE, "class_code")
    return row[0]


def _look(code: str, usn: str) -> None:
    """Refuses at the cost of a read what cannot be: it locks nothing, so a flood of such sign ups stands in no queue."""
    with tx("E4") as t:
        _standing(t, _class_of(t, code, _CLASS_READ), usn)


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
    counted as a failure of its ID and address; 429 while that throttle refuses, or without a place for the hash."""
    usn, typed = typed_id(user_id), typed_code(code, PERSONAL_CODE, "code")
    secret, looked_for = new_password(password, usn), code_hash(typed)
    with auth.trial(auth.codes, usn, address) as seen:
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


# --- people: who may do what to whose account -----------------------------------------------------------------------

def reach(t: Tx, user: User, typed: str, asked: bool = False) -> Account:
    """The account typed names, for user: any for an administrator, a student of one of their classes for a teacher, and
    with asked also one that waits for them. It is the one check of who may touch whom; NotFound for any other account, as
    for none. It locks nothing: whoever changes the account asks again under its lock (_locked())."""
    user_id = canonical(typed)
    row = None
    if USER_ID.fullmatch(user_id) is not None:
        row = t.execute(_REACH, {"usn": user_id, "all": reaches_all(user), "who": user.user_id, "asked": asked}).fetchone()
    if row is None:
        raise NotFound("no such account")
    return Account(*row)


def _locked(t: Tx, user: User, account: Account, asked: bool = False) -> Account:
    """account as it is now, locked until t ends; NotFound when it is not user's any more. While this waited, the student
    may have left the class and an administrator made the ID a teacher's (R2): the code would be the teacher's too."""
    lock_accounts(t, [account.user_id])
    return reach(t, user, account.user_id, asked)


def hold_administrators(t: Tx) -> None:
    """Until t ends, nobody else makes the first administrator or ends an administrator's access. Before any row's lock."""
    t.execute(_HOLD_ADMINISTRATORS, (ADMINISTRATORS_KEY,))


def _locked_to_end(t: Tx, user: User, account: Account, asked: bool = False) -> Account:
    """account, locked, whose logins are about to end. An administrator's is held with every other administrator's, and
    ApiError 409 when no other one could log in: two who end each other's access at once would else both succeed. 409 too
    when the role is another one than before the lock: that of the administrators comes first."""
    if account.role == "administrator":
        hold_administrators(t)
    found = _locked(t, user, account, asked)
    if found.role != account.role:
        raise ApiError(409, CHANGED)
    if (found.role == "administrator" and found.status == ACTIVE
            and t.execute(_ANOTHER_ADMINISTRATOR, (found.user_id,)).fetchone() is None):
        raise ApiError(409, LAST_ADMINISTRATOR)
    return found


@dataclass(frozen=True)
class Given:
    """A personal code to hand over: nothing but this answer ever holds it."""
    user_id: str
    code: str
    expires_at: str


def _give_code(t: Tx, user_id: str) -> Given:
    code = new_code(PERSONAL_CODE)
    row = t.execute(_GIVE_CODE, (user_id, code_hash(code), CODE_S)).fetchone()
    if row is None:
        raise RuntimeError("personal_codes returned no row")
    return Given(user_id, code, row[0].isoformat())


def make_code(user: User, by: By, typed: str) -> Given:
    """A new personal code for typed's account, whose password and logins end now (choice B). One that waits gets it from
    the teacher whose class it asked too (D-383): it goes back to its owner, and the class code opens it no more. ApiError
    409 for oneself, a blocked account and the last administrator who can log in."""
    with tx("E4") as t:
        found = reach(t, user, typed, asked=True)
        if found.user_id == user.user_id:
            raise ApiError(409, NOT_FOR_YOURSELF)
        account = _locked_to_end(t, user, found, asked=True)
        if account.status == "blocked":
            raise ApiError(409, IS_BLOCKED)
        t.execute(_CLOSE, (account.user_id,))
        t.execute(_NO_LOGINS, (account.user_id,))
        record(t, "code_made", [account.user_id], by)
        return _give_code(t, account.user_id)


def block(user: User, by: By, typed: str) -> Account:
    """typed's account blocked, its logins and its open code ended, and a teacher's open sign ups (D-384); jobs and marks
    stay. A blocked one is left as it is."""
    with tx("E4") as t:
        found = reach(t, user, typed)
        if found.role == "faculty":
            t.execute(_HOLD_CLASSES, (found.user_id,))
        account = _locked_to_end(t, user, found)
        if account.status == "waiting":
            raise ApiError(409, REFUSE_FIRST)
        if account.status != "blocked":
            t.execute(_STATE, ("blocked", account.user_id))
            t.execute(_NO_LOGINS, (account.user_id,))
            t.execute(_END_CODE, (account.user_id,))  # its row stays, so that the class code opens nothing after an unblock
            t.execute(_END_SIGNUPS, (account.user_id,))
            record(t, "blocked", [account.user_id], by)
        return account._replace(status="blocked")


def unblock(user: User, by: By, typed: str) -> Account:
    """typed's account as it was before the block, but new when it has no password. One that is not blocked stays."""
    with tx("E4") as t:
        account = _locked(t, user, reach(t, user, typed))
        if account.status == "waiting":
            raise ApiError(409, REFUSE_FIRST)
        if account.status != "blocked":
            return account
        row = t.execute(_UNBLOCK, (account.user_id,)).fetchone()
        record(t, "unblocked", [account.user_id], by)
        return account._replace(status="new" if row is None else row[0])


def rename(user: User, by: By, typed: str, name: str) -> Account:
    with tx("E4") as t:
        account = _locked(t, user, reach(t, user, typed))
        if account.name != name:
            t.execute(_NAME, (name, account.user_id))
            record(t, "named", [account.user_id], by)
        return account._replace(name=name)


def _asking(t: Tx, user: User, typed: str) -> tuple[Account, int]:
    """typed's account, which waits, and the class whose code it used last, both locked, for the class's teacher or an
    administrator. NotFound for anybody else; ApiError 409 when it does not wait."""
    user_id = canonical(typed)
    asked = class_asked(t, _spelled(t, user_id))
    if not asked:
        reach(t, user, typed)  # an account that never asked: 404 unless the caller may see it
        raise ApiError(409, NOT_WAITING)
    [(stored_id, class_id)] = asked.items()
    own_class(t, user, class_id)
    [account] = lock_accounts(t, [stored_id])
    if account.status != "waiting" or class_asked(t, [stored_id]).get(stored_id) != class_id:
        raise ApiError(409, NOT_WAITING)
    return account, class_id


def _spelled(t: Tx, user_id: str) -> list[str]:
    """The stored spelling of a canonical() ID, none without an account."""
    if USER_ID.fullmatch(user_id) is None:
        return []
    return [stored for stored, in t.execute(_STORED, (user_id,))]


def accept(user: User, by: By, typed: str, name: str | None) -> Account:
    """A waiting account becomes active and a student of the class whose code it used, with the password its owner chose.
    ApiError 400 without a name, given here or before (choice E); 409 when it does not wait or the class is full."""
    with tx("E4") as t:
        account, class_id = _asking(t, user, typed)
        name = name or account.name
        if name is None:
            raise ApiError(400, "is missing", "name")
        row = t.execute(_IN_CLASS, (account.user_id, class_id)).fetchone()
        students, is_in = (0, 0) if row is None else row
        if not is_in:
            if students >= CLASS_MAX:
                raise class_full(students + 1)
            t.execute(_JOIN, (class_id, account.user_id))
        t.execute(_ACCEPT, (name, account.user_id))
        events: list[tuple[Kind, str]] = [("accepted", account.user_id)]
        record_each(t, events if is_in else [*events, ("joined", account.user_id)], by, class_id)
        return account._replace(name=name, status=ACTIVE)


def refuse(user: User, by: By, typed: str) -> Account:
    """A waiting account is new again and has no password, so the USN's owner can sign up."""
    with tx("E4") as t:
        account, _ = _asking(t, user, typed)
        t.execute(_CLOSE, (account.user_id,))
        record(t, "refused", [account.user_id], by)
        return account._replace(status="new")


def make_staff(by: By, user_id: str, name: str, role: str) -> Given:
    """A teacher or an administrator without a password, and the personal code to hand over. An ID that only a sign up
    holds is taken over with everything it has (R2): a student's row, new or waiting, in no class, without a job and
    without a sitting. ApiError 409, with the reason, for any other that exists."""
    with tx("E4") as t:
        made = t.execute(_NEW_STAFF, (user_id, role, name)).rowcount == 1
        [account] = lock_accounts(t, [user_id])
        if not made:
            row = t.execute(_USED_BY, {"who": account.user_id}).fetchone()
            in_class, has_job, has_sat = (True, True, True) if row is None else row
            used = ("a teacher or an administrator has this ID already" if account.role != "student"
                    else "a blocked account has this ID" if account.status == "blocked"
                    else "a student uses this ID" if account.status == ACTIVE
                    else "a student of a class has this ID" if in_class
                    else "a student with jobs has this ID" if has_job
                    else "a student who sat an evaluation has this ID" if has_sat else None)
            if used is not None:
                raise ApiError(409, used, "user_id")
            t.execute(_TAKE_OVER, (role, name, account.user_id))
        record_each(t, [("created", account.user_id), ("code_made", account.user_id)], by)
        return _give_code(t, account.user_id)


def read_person(user: User, typed: str) -> dict[str, object]:
    """GET /api/people/{user_id}: the account, its classes and its last EVENTS_SHOWN events, the latest first; for a teacher
    without what is another teacher's and without the addresses of staff (D-380)."""
    with tx("E4") as t:
        account = reach(t, user, typed)
        shown = {"user_id": account.user_id, "all": reaches_all(user), "who": user.user_id, "limit": EVENTS_SHOWN}
        code = t.execute(_OPEN_CODE, (account.user_id,)).fetchone()
        classes = t.execute(_CLASSES_OF, shown).fetchall()
        events = t.execute(_EVENTS_OF, shown).fetchall()
    return {"user_id": account.user_id, "role": account.role, "name": account.name, "status": account.status,
            "code_expires_at": None if code is None else code[0].isoformat(),
            "classes": [{"class_id": row[0], "name": row[1], "faculty_id": row[2], "faculty_name": row[3]} for row in classes],
            "events": [{"kind": row[0], "actor_id": row[1], "actor_name": row[2], "class_id": row[3], "class_name": row[4],
                        "address": row[5], "at": row[6].isoformat()} for row in events]}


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


_NO_NUL: Final = r"^[^\x00]*$"  # PostgreSQL's text holds none


class PeoplePage(BaseModel):
    """GET /api/people: the filters, and the user ID that the page comes after."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    q: Annotated[str, Field(max_length=64, pattern=_NO_NUL)] = ""
    role: Literal["student", "faculty", "administrator"] | None = None
    status: Literal["new", "waiting", "active", "blocked"] | None = None
    after: Annotated[str, Field(max_length=32, pattern=_NO_NUL)] = ""


class StaffBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    name: str
    role: Literal["faculty", "administrator"]


class PersonBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str


class AcceptBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None = None


def _shown(account: Account) -> dict[str, object]:
    return {"user_id": account.user_id, "name": account.name, "status": account.status}


def _given(given: Given) -> dict[str, object]:
    return {"user_id": given.user_id, "code": given.code, "expires_at": given.expires_at}


def _logged(done: str, by: By, user_id: str) -> None:
    log.info(done, engine="E4", user_id=user_id, actor=by.actor_id, address=by.address)


@router.get("/people")
def list_people(page: Annotated[PeoplePage, Query()],
                caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, object]:
    """PEOPLE_PAGE accounts in the order of their IDs; next is the page after them, None at the end."""
    with tx("E4") as t:
        rows = t.execute(_PEOPLE, {"after": page.after, "q": page.q.strip(), "role": page.role, "status": page.status,
                                   "limit": PEOPLE_PAGE + 1}).fetchall()
    shown = rows[:PEOPLE_PAGE]
    return {"people": [{"user_id": row[0], "name": row[1], "role": row[2], "status": row[3]} for row in shown],
            "next": shown[-1][0] if len(rows) > PEOPLE_PAGE else None}


@router.post("/people", status_code=201)
def make_person(body: StaffBody, caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, object]:
    by, user_id, name = by_caller(caller), typed_id(body.user_id), typed_name(body.name)
    given = retrying(partial(make_staff, by, user_id, name, body.role))
    _logged("staff_made", by, given.user_id)
    _logged("code_made", by, given.user_id)
    return _given(given)


@router.get("/people/{user_id}")
def person(user_id: str, caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    return read_person(signed_in(caller), user_id)


@router.put("/people/{user_id}")
def name_person(user_id: str, body: PersonBody,
                caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    name = typed_name(body.name)
    return _shown(retrying(partial(rename, signed_in(caller), by_caller(caller), user_id, name)))


@router.post("/people/{user_id}/accept")
def accept_person(user_id: str, body: AcceptBody,
                  caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    by, name = by_caller(caller), None if body.name is None else typed_name(body.name)
    account = retrying(partial(accept, signed_in(caller), by, user_id, name))
    _logged("accepted", by, account.user_id)
    return _shown(account)


@router.post("/people/{user_id}/refuse")
def refuse_person(user_id: str, caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    by = by_caller(caller)
    account = retrying(partial(refuse, signed_in(caller), by, user_id))
    _logged("refused", by, account.user_id)
    return _shown(account)


@router.post("/people/{user_id}/code", status_code=201)
def code_for_person(user_id: str, request: Request,
                    caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    by = by_caller(caller)
    given = retrying(partial(make_code, signed_in(caller), by, user_id))
    request.app.state.hub.close_user(given.user_id)
    _logged("code_made", by, given.user_id)
    return _given(given)


@router.post("/people/{user_id}/block")
def block_person(user_id: str, request: Request,
                 caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, object]:
    by = by_caller(caller)
    account = retrying(partial(block, signed_in(caller), by, user_id))
    request.app.state.hub.close_user(account.user_id)
    _logged("blocked", by, account.user_id)
    return _shown(account)


@router.post("/people/{user_id}/unblock")
def unblock_person(user_id: str,
                   caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, object]:
    by = by_caller(caller)
    account = retrying(partial(unblock, signed_in(caller), by, user_id))
    _logged("unblocked", by, account.user_id)
    return _shown(account)
