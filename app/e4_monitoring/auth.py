"""Login, sessions and access (plan 10.1, PRODUCT_SPEC section 19; slices E4-2 and E4-10).

POST /api/auth/login checks a password with bcrypt and returns a token of which only the SHA-256 is stored, in
login_sessions with an expiry; every route declares access(route_class, roles), one dependency that loads the caller
from the token's hash in one indexed query and refuses a role or a class it does not admit. The hub runs the same query
(Access.load) for a socket's auth message and again every 60 s, and a logout closes the token's sockets.

A user ID counts in capitals and without the spaces around it (canonical(), D-376), here, in the throttle and wherever else
one is typed; the answers name the account as it is stored. Only an active account logs in, and its state is read again with
every token. One without a password (nobody opened it yet) answers as an unknown user does, after the same check. A
session is written only while the account's row still says what the password was checked against (start_session()), so no
login outlives a block or a new password that came between the two.

The login throttle lives in this process's memory (section 19, the owner's answers of D-226):
- per user_id and address, FAILURES_PER_KEY failures, then a delay that doubles from FIRST_DELAY_S;
- per address, once ADDRESS_FAILURES failures fall within ADDRESS_WINDOW_S, only the accounts that already failed from
  that address wait, so one student's failures never make a lab behind one gateway wait; past that number, an ERROR
  line login_failures and a staff alert, at most once an address every ALERT_EVERY_S;
- an attempt in progress counts with the failures, so a concurrent burst cannot pass a limit;
- at most CHECKS_AT_ONCE bcrypt checks and new hashes at once: a login waits at most SLOT_WAIT_S for a slot, else 429 with
  Retry-After, which the login page retries by itself (C-5a, D-226).
Successes never count. A correct password is refused (429) only while its account is in its delay, while it has
failed from an address over that address's limit, or when no slot frees in time; an account that never failed from
an address is never held by that address. The numbers are proposals. Neither a password nor a token is ever logged,
and a user_id only when it names an account (a password typed into the user_id box must not reach the log).
"""
from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import secrets
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from functools import partial
from typing import Annotated, Any, Final, NamedTuple, cast

import bcrypt
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from app.common.clock import Clock
from app.common.db import Tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.ports import engines
from app.common.types import User
from app.config import Config

FAILURES_PER_KEY: Final = 5          # failures of one user_id from one address before its delay
FIRST_DELAY_S: Final = 60.0          # the first delay, doubled at each failure after it
# Behind one gateway a classmate can start an account's delay with 5 wrong guesses (security review of E4-2): the cap
# keeps each such wait short; staff see the WARNING line login_delayed
DELAY_MAX_S: Final = 300.0
ADDRESS_FAILURES: Final = 20         # failures an address may have within the window before its failed accounts wait
ADDRESS_WINDOW_S: Final = 60.0
ALERT_EVERY_S: Final = 60.0          # at most one login_failures alert an address in this time
KEY_QUIET_S: Final = 900.0           # a key that never reached its delay is forgotten this long after its last failure
DELAYED_KEEP_S: Final = 3600.0       # a delayed key is kept this long after its delay ends, so the doubling survives
KEYS_MAX: Final = 10_000             # keys, and addresses, the throttle keeps; past it the oldest is dropped first
CHECKS_AT_ONCE: Final = 4            # bcrypt checks at once
SLOT_WAIT_S: Final = 2.0             # a bound on a wait for a slot, real time like E2's lock wait (D-195)
# Logins that may wait for a slot at once; past it 429 at once, so a flood of fresh user_ids holds at most
# CHECKS_AT_ONCE + WAITERS_MAX of the 40 request threads (security review of E4-2; E2's SUBMIT_WAITERS_MAX)
WAITERS_MAX: Final = 8
BUSY_RETRY_AFTER_S: Final = 1
BCRYPT_COST: Final = 12              # scripts/add_users.py's, and the dummy hash's, so an unknown user costs the same
PASSWORD_MAX_BYTES: Final = 72       # bcrypt 5.0 raises ValueError for a longer password
PASSWORD_MIN: Final = 8              # characters of a password that a person chooses (D-377)
SESSIONS_MAX: Final = 10             # live login sessions a user; a login drops the oldest beyond it
TOKEN_BYTES: Final = 32
USER_ID: Final = re.compile(r"[A-Za-z0-9._-]{3,32}")  # users' CHECK
TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{20,128}")   # what token_urlsafe() makes, with room
LOGIN_FAILED: Final = "login failed"
BUSY: Final = "the server is busy: try again"
THROTTLED: Final = "too many failed logins: try again later"
LOGIN_REQUIRED: Final = "login required"
ROLE_REFUSED: Final = "not allowed for your role"
LAB_IN_PROGRESS: Final = "a lab evaluation is in progress"
ACTIVE: Final = "active"
WAITING: Final = "your teacher has to accept this account first"
BLOCKED: Final = "this account is blocked: ask an administrator"

# By users_one_spelling_uk's expression, compared with canonical()'s
_USER: Final = 'SELECT user_id, role, password_hash, status FROM users WHERE upper(user_id COLLATE "C") = %s'
# FOR SHARE waits for a change to the account under way, then sees it (a block, a new password), and holds up no job:
# the foreign key of E2's insert takes KEY SHARE
_STILL: Final = "SELECT 1 FROM users WHERE user_id = %s AND status = 'active' AND password_hash = %s FOR SHARE"
_EXPIRED: Final = "DELETE FROM login_sessions WHERE user_id = %s AND expires_at <= clock_timestamp()"
_INSERT: Final = ("INSERT INTO login_sessions (token_hash, user_id, expires_at) "
                  "VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))")
# The user's sessions beyond the newest SESSIONS_MAX - 1 others, the new one never among them: ranked by expires_at, a
# session made under a longer TOKEN_TTL_S would outrank it (code review of E4-2). The one that an open lab sitting is bound to
# comes first among the others: it expires soon after the deadline, and dropping it would free the sitting for any PC (D-390)
_BEYOND: Final = ("DELETE FROM login_sessions WHERE token_hash IN (SELECT token_hash FROM login_sessions l "
                  "WHERE user_id = %s AND token_hash <> %s ORDER BY EXISTS (SELECT 1 FROM sittings s WHERE s.user_id = l.user_id "
                  "AND s.bound_token_hash = l.token_hash AND s.ended_at IS NULL AND s.deadline > clock_timestamp()) DESC, "
                  "expires_at DESC, token_hash OFFSET %s)")
_LOGOUT: Final = "DELETE FROM login_sessions WHERE token_hash = %s"
_CALLER: Final = ("SELECT u.user_id, u.role, clock_timestamp(), u.name FROM login_sessions s JOIN users u USING (user_id) "
                  "WHERE s.token_hash = %s AND s.expires_at > clock_timestamp() AND u.status = 'active'")


def token_hash(token: str) -> str:
    """The SHA-256 of a token in hex: all that login_sessions keeps of it."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def canonical(typed: str) -> str:
    """A user ID as the server counts it (D-376): without the spaces and tabs around it, a to z in capitals. Any other
    letter stays as it is, and USER_ID then refuses it: Python would turn a few of them into ASCII ones."""
    cut = typed.strip(" \t\u00a0")
    return cut.upper() if cut.isascii() else cut


def typed_id(user_id: str) -> str:
    """A typed user ID as canonical() counts it; ApiError 400 for one outside users' pattern."""
    typed = canonical(user_id)
    if USER_ID.fullmatch(typed) is None:
        raise ApiError(400, "must be 3 to 32 letters, digits, dots, dashes or underscores", "user_id")
    return typed


def typed_secret(password: str, field: str = "password") -> bytes:
    """A typed password's bytes; ApiError 400 on field for one that is not text or that bcrypt does not take."""
    try:
        secret = password.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate from JSON
        raise ApiError(400, "must be text", field) from None
    if len(secret) > PASSWORD_MAX_BYTES:
        raise ApiError(400, f"must be at most {PASSWORD_MAX_BYTES} bytes", field)
    return secret


def new_password(password: str, user_id: str) -> bytes:
    """The bytes of a password that user_id chooses: PASSWORD_MIN characters to PASSWORD_MAX_BYTES bytes, no NUL, not the
    user ID in any spelling; ApiError 400 on the field password for any other."""
    secret = typed_secret(password)
    if len(password) < PASSWORD_MIN:
        raise ApiError(400, f"must be at least {PASSWORD_MIN} characters", "password")
    if "\x00" in password:
        raise ApiError(400, "must not hold a NUL character", "password")
    if canonical(password) == canonical(user_id):
        raise ApiError(400, "must not be your user ID", "password")
    return secret


# --- the throttle ---------------------------------------------------------------------------------------------------

@dataclass
class _Key:
    """One user_id at one address: its failures since its last success, its attempts in progress, its delay."""
    failures: int = 0
    pending: int = 0
    delay_until: float = 0.0
    next_delay: float = FIRST_DELAY_S
    last_failure: float = 0.0


@dataclass
class _Address:
    """One address: the times of its latest ADDRESS_FAILURES + 1 failures, the attempts in progress of accounts that
    had failed from it, and when it was last alerted."""
    times: deque[float] = field(default_factory=lambda: deque(maxlen=ADDRESS_FAILURES + 1))
    pending: int = 0
    alerted_at: float | None = None


@dataclass(frozen=True)
class Attempt:
    """A login the throttle admitted; finish() ends it. failed_before: its account had failed from its address, so
    it counts toward the address's limit while in progress. address is the throttle's key (address_key())."""
    user_id: str
    address: str
    failed_before: bool


class Finished(NamedTuple):
    """What finish() saw: the address's failures in the window when an alert is due, and the delay this failure
    started, else None."""
    alert: int | None = None
    delay_s: float | None = None


def address_key(address: str) -> str:
    """The throttle's key of a TCP peer's address: an IPv6 address by its /64, since a host picks any address in it
    (security review of E4-2); an IPv4-mapped one as its IPv4 address; anything else as it is."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


class Throttle:
    """Section 19's login limits as D-226 sets them, in memory, behind one lock; time from clock.monotonic(). Every
    address is first turned into its key (address_key()), and every user ID into the one it counts as (canonical()):
    each spelling of a USN would be five fresh guesses."""

    def __init__(self, clock: Clock, keys_max: int = KEYS_MAX) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: OrderedDict[tuple[str, str], _Key] = OrderedDict()   # oldest failure first
        self._addresses: OrderedDict[str, _Address] = OrderedDict()
        self._keys_max = keys_max

    def refusal(self, user_id: str, address: str) -> float | None:
        """The seconds a login of user_id from address must wait, None when it may run now. Counts nothing: the cheap
        check before a bcrypt slot is taken."""
        user_id, address = canonical(user_id), address_key(address)
        with self._lock:
            return self._wait(user_id, address, self._clock.monotonic())

    def admit(self, user_id: str, address: str) -> Attempt | float:
        """As refusal(), but a login that may run is counted as in progress until finish(): the check that decides,
        made once a bcrypt slot is held."""
        user_id, address = canonical(user_id), address_key(address)
        with self._lock:
            now = self._clock.monotonic()
            wait = self._wait(user_id, address, now)
            if wait is not None:
                return wait
            key = self._key(user_id, address, now) or self._new_key(user_id, address)
            key.pending += 1
            failed_before = key.failures > 0
            if failed_before:
                (self._addresses.get(address) or self._new_address(address)).pending += 1
            return Attempt(user_id, address, failed_before)

    def finish(self, attempt: Attempt, outcome: bool | None) -> Finished:
        """Ends an admitted attempt: True a success (its key is forgotten), False a failure (counted for its key and
        its address), None no verdict (a server error: nothing is counted). Returns the delay a failure started, and
        the address's failures within the window when they pass ADDRESS_FAILURES and it was not alerted within
        ALERT_EVERY_S; the caller then logs and alerts, outside this lock."""
        with self._lock:
            now = self._clock.monotonic()
            pair = (attempt.user_id, attempt.address)
            key = self._keys.get(pair)
            if key is not None:
                key.pending = max(0, key.pending - 1)
            place = self._addresses.get(attempt.address)
            if attempt.failed_before and place is not None:
                place.pending = max(0, place.pending - 1)
            if outcome is None:
                if key is not None and key.failures == 0 and key.pending == 0:
                    del self._keys[pair]
                return Finished()
            if outcome:
                self._keys.pop(pair, None)
                return Finished()
            if key is None:  # dropped while the attempt ran (KEYS_MAX)
                key = self._new_key(attempt.user_id, attempt.address)
            key.failures += 1
            key.last_failure = now
            delay: float | None = None
            if key.failures >= FAILURES_PER_KEY:
                delay = key.next_delay
                key.delay_until = now + delay
                key.next_delay = min(key.next_delay * 2, DELAY_MAX_S)
            self._keys.move_to_end(pair)
            if place is None:
                place = self._new_address(attempt.address)
            place.times.append(now)
            self._addresses.move_to_end(attempt.address)
            recent = sum(1 for at in place.times if at > now - ADDRESS_WINDOW_S)
            if recent > ADDRESS_FAILURES and (place.alerted_at is None or now - place.alerted_at >= ALERT_EVERY_S):
                place.alerted_at = now
                return Finished(recent, delay)
            return Finished(None, delay)

    def _wait(self, user_id: str, address: str, now: float) -> float | None:
        key = self._key(user_id, address, now)
        if key is None:
            return None  # a fresh account: no rule of its address applies to it (D-226)
        if key.delay_until > now:
            return key.delay_until - now
        if key.failures < FAILURES_PER_KEY:
            if key.failures + key.pending >= FAILURES_PER_KEY:
                return float(BUSY_RETRY_AFTER_S)  # the attempts in progress may still fail and start the delay
        elif key.pending:
            return float(BUSY_RETRY_AFTER_S)  # past its delay an account tries one attempt at a time
        if key.failures:
            place = self._addresses.get(address)
            if place is not None:
                return self._over(place, now)
        return None

    @staticmethod
    def _over(place: _Address, now: float) -> float | None:
        """None while the address is under its limit, counting its attempts in progress; else the seconds until its
        20th latest failure leaves the window, or 1 s when only attempts in progress fill it (they end within one)."""
        recent = [at for at in place.times if at > now - ADDRESS_WINDOW_S]  # oldest first, at most 21
        if len(recent) + place.pending < ADDRESS_FAILURES:
            return None
        if len(recent) < ADDRESS_FAILURES:
            return float(BUSY_RETRY_AFTER_S)
        return recent[-ADDRESS_FAILURES] + ADDRESS_WINDOW_S - now

    def _key(self, user_id: str, address: str, now: float) -> _Key | None:
        """The pair's key, None when it has none; an expired key with no attempt in progress is forgotten here."""
        pair = (user_id, address)
        key = self._keys.get(pair)
        if key is not None and key.pending == 0 and _expired(key, now):
            del self._keys[pair]
            return None
        return key

    def _new_key(self, user_id: str, address: str) -> _Key:
        while len(self._keys) >= self._keys_max:
            self._keys.popitem(last=False)  # the oldest first; a dropped key forgets its failures
        key = self._keys[(user_id, address)] = _Key()
        return key

    def _new_address(self, address: str) -> _Address:
        while len(self._addresses) >= self._keys_max:
            self._addresses.popitem(last=False)
        place = self._addresses[address] = _Address()
        return place


def _expired(key: _Key, now: float) -> bool:
    if key.failures == 0:
        return True  # made by an attempt that ended with no failure
    if key.failures >= FAILURES_PER_KEY:
        return now >= key.delay_until + DELAYED_KEEP_S
    return now >= key.last_failure + KEY_QUIET_S


# --- login and sessions ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Login:
    """POST /api/auth/login's 200 body."""
    token: str
    role: str
    user_id: str


@dataclass
class Trial:
    """One counted attempt (Auth.trial()): outcome is what its caller found, True, False or None for no verdict; finished
    is what the throttle made of it, once the attempt ended."""
    outcome: bool | None = None
    finished: Finished = field(default_factory=Finished)


class _Stored(NamedTuple):
    """An account as the login reads it: its ID as it is stored, and no hash while nobody has set a password."""
    user_id: str
    role: str
    password_hash: str | None
    status: str


class Confirmed(NamedTuple):
    """An account whose password was just given, and the hash it was checked against."""
    user_id: str
    role: str
    password_hash: str
    status: str


def _hashed(secret: bytes) -> bytes:
    return bcrypt.hashpw(secret, bcrypt.gensalt(BCRYPT_COST))


class Auth:
    """E4's logins for one process: the throttle and the bcrypt slots, which new passwords share. check, make and
    dummy_hash are bcrypt's and a hash at BCRYPT_COST unless a test passes others; the dummy is what the password for an
    unknown user, and for an account without one, is checked against."""

    def __init__(self, config: Config, clock: Clock, *, dummy_hash: bytes | None = None,
                 check: Callable[[bytes, bytes], bool] = bcrypt.checkpw, make: Callable[[bytes], bytes] = _hashed,
                 checks_at_once: int = CHECKS_AT_ONCE, slot_wait_s: float = SLOT_WAIT_S,
                 waiters_max: int = WAITERS_MAX) -> None:
        self.ttl_s = config.token_ttl_s
        self.throttle = Throttle(clock)
        # Personal and setup codes: a wrong one costs no hash, so it must not push the login's keys out (D-379)
        self.codes = Throttle(clock)
        self._check = check
        self._make = make
        self._slots = threading.BoundedSemaphore(checks_at_once)
        self._slot_wait_s = slot_wait_s
        self._waiters_max = waiters_max
        self._waiting_lock = threading.Lock()
        self.waiting = 0   # logins waiting for a slot now, for tests
        self.waited = 0    # logins that ever waited for a slot, for tests
        self._dummy = dummy_hash if dummy_hash is not None else _hashed(secrets.token_urlsafe(16).encode())

    def _slot(self) -> bool:
        """A bcrypt slot: a free one at once, else a wait of at most the slot wait; False at once when WAITERS_MAX
        logins are waiting already. Only a login that must wait counts as waiting."""
        if self._slots.acquire(blocking=False):
            return True
        with self._waiting_lock:
            if self.waiting >= self._waiters_max:
                return False
            self.waiting += 1
            self.waited += 1
        try:
            return self._slots.acquire(timeout=self._slot_wait_s)
        finally:
            with self._waiting_lock:
                self.waiting -= 1

    @contextmanager
    def _place(self, address: str) -> Iterator[None]:
        """One of the bcrypt slots while the block runs; ApiError 429 with Retry-After when none frees in time."""
        if not self._slot():
            log.debug("login_busy", engine="E4", address=address)  # debug: a flood must not become a log flood
            raise ApiError(429, BUSY, retry_after_s=BUSY_RETRY_AFTER_S)
        try:
            yield
        finally:
            self._slots.release()

    def hash(self, secret: bytes, address: str) -> str:
        """The hash of a new password (new_password()'s bytes), made in one of the login's places."""
        with self._place(address):
            return self._make(secret).decode("ascii")

    @contextmanager
    def trial(self, throttle: Throttle, user_id: str, address: str) -> Iterator[Trial]:
        """One attempt to get into user_id's account from address, which throttle counts by the outcome that the block
        sets; ApiError 429 with Retry-After while it refuses. report() then tells of a failure, outside every slot."""
        admitted = throttle.admit(user_id, address)
        if not isinstance(admitted, Attempt):
            raise _throttled(address, admitted)
        seen = Trial()
        try:
            yield seen
        finally:
            seen.finished = throttle.finish(admitted, seen.outcome)

    @staticmethod
    def report(seen: Trial, stored_id: str | None, address: str, event: str = "login_failed") -> None:
        """A failed attempt's log lines and its alert. stored_id names a known account only: a password typed into the
        user_id box must not reach the log. A wrong personal code for nobody's ID is DEBUG: it costs neither a login nor a
        hash, and a new ID each time would turn server.log over. A wrong setup code stays a line: somebody tried to claim
        the server."""
        if seen.finished.alert is not None:
            _alert_failures(address_key(address), seen.finished.alert)
        if stored_id is None:
            (log.debug if event == "code_failed" else log.info)(event, engine="E4", known=False, address=address)
            return
        log.info(event, engine="E4", known=True, user_id=stored_id, address=address)
        if seen.finished.delay_s is not None:
            log.warning("login_delayed", engine="E4", user_id=stored_id, address=address,
                        delay_s=seen.finished.delay_s)

    def confirm(self, typed: str, secret: bytes, address: str) -> Confirmed | None:
        """The account of a typed_id() whose password secret is, in any state; None after a failure, which is counted and
        logged. ApiError 429 while the throttle refuses, or when no slot frees. One bcrypt check in every case."""
        wait = self.throttle.refusal(typed, address)
        if wait is not None:
            raise _throttled(address, wait)
        with self._place(address), self.trial(self.throttle, typed, address) as seen:
            found = _read_user(typed)
            hashed = None if found is None else found.password_hash
            matched = self._check(secret, self._dummy if hashed is None else hashed.encode())
            seen.outcome = matched and hashed is not None
        if seen.outcome and found is not None and hashed is not None:
            return Confirmed(found.user_id, found.role, hashed, found.status)
        self.report(seen, None if found is None else found.user_id, address)
        return None

    def login(self, user_id: str, password: str, address: str) -> Login:
        """A new login session for user_id, checked from address. ApiError: 400 for a user_id outside the users
        pattern or a password that is not text or is over PASSWORD_MAX_BYTES; 429 with retry_after_s while the
        throttle refuses, or when no bcrypt slot frees within the wait; 401 for a wrong password, for an unknown
        user and for an account without a password alike, each after one bcrypt check; 403 for the right password of an
        account that waits or is blocked. A database error is raised as it is, and counts no failure."""
        found = self.confirm(typed_id(user_id), typed_secret(password), address)
        if found is None:
            raise ApiError(401, LOGIN_FAILED)
        if found.status != ACTIVE:
            log.info("login_refused", engine="E4", user_id=found.user_id, status=found.status, address=address)
            raise ApiError(403, WAITING if found.status == "waiting" else BLOCKED)
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if not retrying(partial(_open_session, token_hash(token), found.user_id, self.ttl_s, found.password_hash)):
            log.info("login_overtaken", engine="E4", user_id=found.user_id, address=address)
            raise ApiError(401, LOGIN_FAILED)  # blocked, or given a new password, since the check
        log.info("login", engine="E4", user_id=found.user_id, address=address, role=found.role)
        return Login(token, found.role, found.user_id)


def _throttled(address: str, wait: float) -> ApiError:
    seconds = max(1, math.ceil(wait))
    log.debug("login_throttled", engine="E4", address=address, retry_after_s=seconds)
    return ApiError(429, THROTTLED, retry_after_s=seconds)


def _alert_failures(address: str, failures: int) -> None:
    """A password spray seen (D-226): an ERROR line and a staff alert, outside every lock and transaction."""
    log.error("login_failures", engine="E4", address=address, failures=failures, window_s=ADDRESS_WINDOW_S)
    try:
        engines().e4.publish({"type": "alert", "kind": "login_failures", "address": address})
    except Exception:  # noqa: BLE001 (a hub that is down must not change the login's answer; logged)
        log.exception("alert_failed", engine="E4", kind="login_failures", address=address)


def _read_user(typed: str) -> _Stored | None:
    """The account of a user ID as canonical() gives it, whatever its stored spelling."""
    with tx("E4") as t:
        row = t.execute(_USER, (typed,)).fetchone()
    return None if row is None else _Stored(*row)


def start_session(t: Tx, hashed: str, user_id: str, ttl_s: float, password_hash: str) -> bool:
    """In t: the user's expired sessions deleted, the new one written, and the others beyond SESSIONS_MAX - 1 dropped, the
    earliest to expire first: the new session always stays. False, and nothing written, unless the account is still
    active with password_hash. user_id is the stored one."""
    if t.execute(_STILL, (user_id, password_hash)).fetchone() is None:
        return False
    t.execute(_EXPIRED, (user_id,))
    t.execute(_INSERT, (hashed, user_id, ttl_s))
    t.execute(_BEYOND, (user_id, hashed, SESSIONS_MAX - 1))
    return True


def _open_session(hashed: str, user_id: str, ttl_s: float, password_hash: str) -> bool:
    with tx("E4") as t:
        return start_session(t, hashed, user_id, ttl_s, password_hash)


def end_session(hashed: str) -> None:
    """Logout: the session's row deleted; a second logout finds nothing and changes nothing."""
    with tx("E4") as t:
        t.execute(_LOGOUT, (hashed,))


# --- access ---------------------------------------------------------------------------------------------------------

class RouteClass(StrEnum):
    """Section 19's lockdown classes: always (login, logout, me, joining), evaluation (served inside the open lab
    sitting, scoped to it) and blocked (refused while a lab sitting is open)."""
    ALWAYS = "always"
    EVALUATION = "evaluation"
    BLOCKED = "blocked"


ROLES: Final = frozenset({"student", "faculty", "administrator"})
# No token needed (login only): a marker of its own, so an empty set, a typo, fails closed (security review of E4-2)
PUBLIC: Final = frozenset({"public"})
ANYONE: Final = ROLES
STAFF: Final = frozenset({"faculty", "administrator"})
TEACHERS: Final = frozenset({"faculty"})
ADMINISTRATORS: Final = frozenset({"administrator"})


@dataclass(frozen=True)
class Scope:
    """The caller's open sitting (section 19). No sitting exists before E2-8; E4-8 loads it in the token's query and
    scopes the evaluation routes with it."""
    sitting_id: int | None = None
    lab_session_id: int | None = None
    lab: bool = False  # an open lab sitting: blocked routes answer 403


@dataclass(frozen=True)
class Caller:
    """Who calls: the user (None on a public route), the TCP peer's address, the token's hash, the database's
    clock_timestamp() of the token's check, the scope, and the user's name when they have one."""
    user: User | None
    address: str
    token_hash: str | None = None
    now: datetime | None = None
    scope: Scope = field(default_factory=Scope)
    name: str | None = None


def check_class(route_class: RouteClass, scope: Scope) -> None:
    """403 for a blocked route while a lab sitting is open; evaluation routes then serve only its evaluation (E4-8)."""
    if scope.lab and route_class is RouteClass.BLOCKED:
        raise ApiError(403, LAB_IN_PROGRESS)


class Access:
    """The one dependency of every route (section 19): the class and the roles it admits, which the test that walks
    app.routes reads. PUBLIC, and only PUBLIC, admits a caller without a token; any other set must name known roles,
    at least one."""

    def __init__(self, route_class: RouteClass, roles: frozenset[str]) -> None:
        if roles != PUBLIC and (not roles or not roles <= ROLES):
            raise ValueError(f"roles must be PUBLIC or known roles, got {sorted(roles)}")
        self.route_class = route_class
        self.roles = roles

    def __call__(self, request: Request) -> Caller:
        address = request.client.host if request.client is not None else "unknown"
        if self.roles == PUBLIC:
            return Caller(None, address)
        return self.load(_bearer(request.headers.get("authorization")), address)

    def load(self, hashed: str | None, address: str) -> Caller:
        """The caller of a token's hash, connected from address: one indexed query, the same for a route's header and
        for the hub's auth message and its re-check every 60 s (section 19). ApiError 401 for a missing, unknown or
        expired token and for one whose account is no longer active, 403 for a role or a class this access refuses. A
        PUBLIC access has no caller to load."""
        if self.roles == PUBLIC:
            raise ValueError("Access.load(): a PUBLIC access loads no caller")
        row = None if hashed is None else _read_caller(hashed)
        if row is None:
            raise ApiError(401, LOGIN_REQUIRED)
        user = User(row[0], cast(Any, row[1]))
        if user.role not in self.roles:
            raise ApiError(403, ROLE_REFUSED)
        scope = Scope()  # E4-8 reads the open sitting with the token
        check_class(self.route_class, scope)
        return Caller(user, address, hashed, row[2], scope, row[3])


def access(route_class: RouteClass, roles: frozenset[str]) -> Any:
    """Depends(Access(...)) for a route's caller parameter: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]."""
    return Depends(Access(route_class, roles))


# The attribute a WebSocket endpoint's Access is kept in (declare())
ACCESS_MARK: Final = "access"


def declare(endpoint: Callable[..., object], declared: Access) -> None:
    """Marks a WebSocket endpoint with the Access it applies itself: its caller comes in its first message, which no
    dependency can read, so the test that walks app.routes reads this mark as it reads a route's dependency."""
    setattr(endpoint, ACCESS_MARK, declared)


_OWNS: Final = "SELECT 1 FROM lab_sessions WHERE lab_session_id = %s AND (faculty_id = %s OR %s)"


def owns_evaluation(user: User, lab_session_id: int) -> bool:
    """Whether user may watch evaluation lab_session_id: its faculty owner or an administrator (section 19's monitor
    check, which E4-8's monitor route reuses). One indexed query for any staff member, so an evaluation that does not
    exist costs and answers as another's does; False without a query for a student."""
    if user.role not in STAFF:
        return False
    with tx("E4") as t:
        row = t.execute(_OWNS, (lab_session_id, user.user_id, user.role == "administrator")).fetchone()
    return row is not None


def _bearer(header: str | None) -> str | None:
    """The hash of the Bearer token in header, None for a missing or malformed one (no query is made for it)."""
    if header is None:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
        return None
    return token_hash(token)


def _read_caller(hashed: str) -> tuple[str, str, datetime, str | None] | None:
    with tx("E4") as t:
        row = t.execute(_CALLER, (hashed,)).fetchone()
    return None if row is None else (row[0], row[1], row[2], row[3])


# --- routes: login, logout, me --------------------------------------------------------------------------------------

class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    password: str


router = APIRouter()


def auth_of(request: Request) -> Auth:
    """The process's Auth, which api.install() keeps on the app."""
    return cast(Auth, request.app.state.auth)


def logged_in(done: Login) -> dict[str, str]:
    """The body that every route answers which logs somebody in."""
    return {"token": done.token, "role": done.role, "user_id": done.user_id}


@router.post("/auth/login")
def login(body: LoginBody, request: Request,
          caller: Annotated[Caller, access(RouteClass.ALWAYS, PUBLIC)]) -> dict[str, str]:
    return logged_in(auth_of(request).login(body.user_id, body.password, caller.address))


def signed_in(caller: Caller) -> User:
    """The caller's user on a route that needs a token; Access has refused every caller without one."""
    if caller.user is None:
        raise ApiError(401, LOGIN_REQUIRED)
    return caller.user


@router.post("/auth/logout", status_code=204)
def logout(request: Request, caller: Annotated[Caller, access(RouteClass.ALWAYS, ANYONE)]) -> Response:
    user = signed_in(caller)
    if caller.token_hash is not None:
        end_session(caller.token_hash)
        request.app.state.hub.close_token(caller.token_hash)  # the token's sockets close 4401 (section 19)
    log.info("logout", engine="E4", user_id=user.user_id, address=caller.address)
    return Response(status_code=204)


@router.get("/me")
def me(caller: Annotated[Caller, access(RouteClass.ALWAYS, ANYONE)]) -> dict[str, object]:
    user = signed_in(caller)
    return {"user_id": user.user_id, "name": caller.name, "role": user.role, "sitting": None,
            "server_now": None if caller.now is None else caller.now.isoformat()}
