"""The WebSocket hub (plan 10.4 as PRODUCT_SPEC sections 15, 17, 19 and 21 amend it; slice E4-4, D-237).

A page opens WS /ws/events and sends {"type": "auth", "token"} within AUTH_S. The hub runs the access query every route
runs (ACCESS.load, in a worker thread) and answers {"type": "hello", "user_id", "role", "topics"}, the topics it gave
the socket: user:<user_id> (the user's own jobs and sitting), staff (the alerts) for faculty and administrators, and evaluation:<id>
for a student with an open sitting. {"type": "subscribe", "topic", "id"} adds system (capacity and admission) or
monitor:<id> (for the evaluation's faculty and administrators), answered {"type": "subscribed", "topic", "id"} or,
whatever the reason, the same {"type": "refused", "topic", "id"}. A student in a lab sitting gets only the sitting's
job events and its evaluation's topic. The page answers each {"type": "ping"} with {"type": "pong"}.

publish(event) is message 12, from any thread outside a transaction; E2 calls it under its lock. It appends to a bounded
inbox under a leaf lock and wakes the event loop once a batch: it never waits for the loop or a socket. On the loop each
event is cut to its type's allow-list (section 19), serialised once an audience and put in the queue of each socket
subscribed to its topic: at most QUEUE_MAX events, where a job's newer state, capacity and admission replace the entry
still waiting (the newest by at, D-71) and move to the queue's end; a job's end state (completed, failed, cancelled)
keeps an entry of its own, so the release never replaces its verdict (D-239). The hub's own messages (hello, ping,
subscribe answers) wait beside them, at most CONTROL_MAX. One sender task a socket adds topic, seq (per socket and
topic, numbered at send, so coalescing leaves no gap) and sent_at. A socket whose queue is full is closed
(hub_slow_client_closed), never waited for. One ticker thread on the Clock closes a socket not authenticated within
AUTH_S, pings every PING_EVERY_S, closes a socket silent for SILENT_S and re-runs the access query every RECHECK_S.

Alerts (section 20; slice C-1c, D-359) take another way: publish() gives an alert, and an alert_over, to the hub's
AlertBoard, whether the hub runs or not, so a full inbox loses none. The topic staff carries only the board's whole list,
{"type": "alerts"}: at most one message every ALERTS_EVERY_S, which replaces the one that still waits in a socket's
queue, and one to each staff page right after its hello. The tick sends what a burst left, and raises watchdog_silent
itself when the watchdog has not looked for WATCHDOG_SILENT_S.

Close codes: 4401 no auth in time, a refused token, a logout, a failed re-check (the page goes to the login); 4408 a
slow or silent socket, and every socket once the inbox overflowed (hub_inbox_full); 4409 the oldest of a user's sockets
when a fourth one authenticates (replaced by a newer page: the page does not retry it by itself, it reconnects when
the user comes back to it, D-238); 4429 over the message rate; 1008 a malformed or unexpected message; 1009 one over
MESSAGE_MAX; 1011 a server error, a database error included; 1013 an idle socket whose place a newcomer took at a cap,
or an auth whose query ran while its own token's or user's session ended; 1001 the hub stopping. At a cap
(UNAUTHENTICATED_AN_ADDRESS, SOCKETS_MAX) a newcomer takes the place of the oldest socket yet to send its auth message
(D-240). A socket with none to take, a page of another site (its Origin names another host than its Host) and one
that comes while the hub is not running are refused before accept (1013, which uvicorn answers with 403). The page
retries every refusal and every close but 4401 and 4409 with backoff and jitter, then refetches (C-5a). Sockets,
topics and queues live on the event loop, and only the loop touches them. The numbers are proposals.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Coroutine, Hashable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, TypeVar, cast
from urllib.parse import urlsplit

import anyio
import anyio.to_thread
from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketDisconnected

from app.common.clock import Clock
from app.common.db import assert_outside_tx
from app.common.errors import ApiError
from app.common.logging import log
from app.common.types import User
from app.e4_monitoring.alerts import AlertBoard
from app.e4_monitoring.auth import (ANYONE, STAFF, TOKEN, USER_ID, Access, Caller, RouteClass, address_key, declare,
                                    owns_evaluation, token_hash)
from app.e4_monitoring.liveness import failure_key

T = TypeVar("T")

PATH: Final = "/ws/events"
AUTH_S: Final = 5.0                     # plan 10.4: the auth message within it
PING_EVERY_S: Final = 20.0
SILENT_S: Final = 40.0                  # no message for 40 s: one or two pings unanswered
RECHECK_S: Final = 60.0                 # section 19
TICK_S: Final = 1.0
QUEUE_MAX: Final = 64                   # entries a socket (owner decision c, D-237)
CONTROL_MAX: Final = 16                 # the hub's own messages waiting a socket (hello, ping, answers), apart (D-239)
INBOX_MAX: Final = 4096                 # events waiting for the loop
# Events a drain callback; the next batch runs after the senders this one woke, so a socket that keeps up never
# holds more than QUEUE_MAX entries, however long the loop was held
DRAIN_BATCH: Final = QUEUE_MAX
SOCKETS_MAX: Final = 1000
SOCKETS_A_USER: Final = 3               # section 19
UNAUTHENTICATED_AN_ADDRESS: Final = 20  # section 19, by auth.address_key()
MESSAGE_MAX: Final = 4096               # bytes, section 21
MESSAGES_PER_S: Final = 10              # a socket's rate, and its burst
TOPICS_MAX: Final = 8                   # a socket's topics
REFUSALS_MAX: Final = 8                 # refused subscriptions a socket; the next one closes it
QUERIES_AT_ONCE: Final = 4              # the hub's database queries at once: auth, ownership, re-check
CLOSE_WAIT_S: Final = 2.0               # a close frame a stuck peer never reads, waited for in real time (SLOT_WAIT_S)
ENDS_KEPT: Final = 64                   # the last session closes, kept for the auths in flight (D-240)
LOGGED_TYPES_MAX: Final = 64
ALERTS_EVERY_S: Final = 1.0
WATCHDOG_SILENT_S: Final = 15.0         # no look of the watchdog for it (docs/plans/C-1c.md, The checks)
STALLED_S: Final = 5.0                  # a tick this late: the process stood still, and every age starts again

UNAUTHORIZED: Final = 4401
SLOW: Final = 4408
REPLACED: Final = 4409                  # a newer page of the user: no retry by itself (the owner, D-238)
TOO_MANY: Final = 4429
GOING_AWAY: Final = 1001
POLICY: Final = 1008
TOO_BIG: Final = 1009
SERVER_ERROR: Final = 1011
TRY_AGAIN: Final = 1013

_MAX_ID: Final = 2**63 - 1
_PING: Final = {"type": "ping"}
_PING_KEY: Final = ("ping",)
_ALERTS_KEY: Final = ("alerts",)
_END_STATES: Final = frozenset({"completed", "failed", "cancelled"})  # a run's end: never replaced by its release

# Section 19: what each audience sees of each event type, never more; a capacity event's resources have their own list
_JOB: Final = ("type", "job_id", "state", "verdict", "sitting_id", "rejudge_of", "at")
_RESOURCE: Final = ("resource_id", "kind", "gpu_index", "total", "reserved", "allocated")
_ADMISSION: Final = ("type", "paused", "reason", "policy", "at")
_EVALUATION: Final = ("type", "lab_session_id", "kind", "at")
_SITTING: Final = ("type", "sitting_id", "kind", "at")


@dataclass(frozen=True)
class _Kind:
    """One event type: its fields for students and for staff, and whether a newer event replaces one still waiting."""
    student: tuple[str, ...]
    staff: tuple[str, ...]
    coalesce: bool


_KINDS: Final[dict[str, _Kind]] = {
    "job_state": _Kind(_JOB, (*_JOB, "user_id", "reason"), True),
    "capacity": _Kind(("type", "resources", "at"), ("type", "resources", "at"), True),
    "admission": _Kind(_ADMISSION, (*_ADMISSION, "in_doubt"), True),
    "sitting": _Kind(_SITTING, _SITTING, False),
    "evaluation": _Kind(_EVALUATION, _EVALUATION, False),
    "monitor": _Kind(_EVALUATION, _EVALUATION, False),
}

# The access every socket's caller passes, declared on the endpoint for the route walk (auth.declare)
ACCESS: Final = Access(RouteClass.ALWAYS, ANYONE)


@dataclass
class HubStats:
    """What the hub counted, for tests and the log. Written on the loop, except posted and dropped (under the inbox
    lock) and most_queries (under the queries lock)."""
    posted: int = 0                # loop wakes publish() asked for: one a batch
    drains: int = 0
    routed: int = 0                # events taken from the inbox and routed
    dropped: int = 0               # events a full inbox refused
    refused: int = 0               # sockets refused before accept
    evicted: int = 0               # idle sockets closed at a cap to let a newcomer in (D-240)
    slow_closed: int = 0
    coalesced: int = 0
    most_unauthenticated: int = 0  # unauthenticated sockets of one address at once, at most
    most_queries: int = 0          # the hub's queries at once, at most
    rechecks: int = 0              # re-checks ended (each socket's every RECHECK_S)


class _Socket:
    """One page's connection. Only the event loop touches it."""

    def __init__(self, websocket: WebSocket, address: str, now: float) -> None:
        self.websocket = websocket
        self.address = address                  # the TCP peer's, as the access query takes it
        self.key = address_key(address)         # the unauthenticated cap's key
        self.opened_at = now
        self.caller: Caller | None = None
        self.user: User | None = None
        self.auth_received = False              # the auth message came: AUTH_S no longer applies
        self.counted = True                     # counted among its address's unauthenticated sockets
        self.heard_at = now
        self.pinged_at = now
        self.checked_at = now
        self.recheck: asyncio.Task[None] | None = None
        self.topics: dict[str, int] = {}        # topic -> the seq of its last event sent
        self.queue: OrderedDict[Hashable, tuple[str | None, str, datetime | None]] = OrderedDict()
        self.controls = 0                       # the hub's own messages in the queue (topic None), CONTROL_MAX
        self.ready = asyncio.Event()
        self.done = asyncio.Event()
        self.closed = False
        self.close_code: int | None = None      # None: the peer left, no close frame is sent
        self.tokens = float(MESSAGES_PER_S)
        self.refilled_at = now
        self.refusals = 0
        self.tasks: list[asyncio.Task[None]] = []


class Hub:
    """The process's hub. load and owns are the access query and the ownership check, for tests without a database;
    close_wait_s bounds a close frame (tests shorten it). start(loop) and stop() are C-1's lifespan."""

    def __init__(self, clock: Clock, *, load: Callable[[str | None, str], Caller] | None = None,
                 owns: Callable[[User, int], bool] = owns_evaluation, close_wait_s: float = CLOSE_WAIT_S) -> None:
        self._clock = clock
        self._load = load if load is not None else ACCESS.load
        self._owns = owns
        self._close_wait_s = close_wait_s
        self.stats = HubStats()
        # publish() and the drain: the inbox lock is a leaf, held only for these fields
        self._inbox_lock = threading.Lock()
        self._inbox: deque[Mapping[str, Any]] = deque()
        self._overflowed = 0                    # events dropped since the last drain
        self._wake_pending = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = threading.Event()
        self._ticker: threading.Thread | None = None
        self._tick_pending = False
        self._limiter = anyio.CapacityLimiter(QUERIES_AT_ONCE)
        self._queries_lock = threading.Lock()
        self._queries = 0
        # The event loop's alone
        self._sockets: dict[_Socket, None] = {}             # oldest first
        self._unauthenticated: dict[str, int] = {}           # address_key -> sockets not yet authenticated
        self._authless: dict[str, dict[_Socket, None]] = {}  # address_key -> its sockets yet to send auth, oldest first
        self._authless_all: dict[_Socket, None] = {}         # every socket yet to send its auth message, oldest first
        self._users: dict[str, list[_Socket]] = {}           # user_id -> authenticated sockets, oldest first
        self._subscribers: dict[str, dict[_Socket, None]] = {}
        self._logged_types: set[str] = set()
        self._failures: dict[str, tuple[float, int]] = {}    # log line -> when last logged, failures since
        self._inflight: set[asyncio.Future[Any]] = set()     # the queries' own tasks, each until its thread returns
        self._ends: deque[Callable[[Caller], bool]] = deque(maxlen=ENDS_KEPT)  # the last session closes' tests
        self._ended = 0                                      # session closes asked (close_token, close_user)
        # The alerts: the board has its own lock, _alerts_pending is under the inbox lock, the rest is the loop's
        self.alerts = AlertBoard(clock)
        self._alerts_pending = False                         # a callback that sends the list is on its way
        self._alerts_rev = 0                                 # the list that the topic staff got last, and when
        self._alerts_sent_at: float | None = None
        self._last_look: Callable[[], float] | None = None   # the watchdog's, set by watch() from any thread
        self._ticked_at = 0.0
        self._good_tick_at = 0.0                             # the last tick whose parts all went well
        self._awake_since = 0.0                              # the start, or the last tick that came STALLED_S late
        self._silent = False                                 # watchdog_silent holds
        self._unlogged: tuple[str, float] | None = None      # its line, written one tick after the message left
        self._tick_failures: dict[str, tuple[str, str]] = {}  # part of the tick -> its last failure
        self._serving = 0
        self._idle = asyncio.Event()
        self._idle.set()

    # --- lifecycle ---------------------------------------------------------------------------------------------------

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Serve on loop, the event loop uvicorn runs, and start the ticker thread. A hub starts once."""
        with self._inbox_lock:
            if self._loop is not None or self._stopping.is_set():
                raise RuntimeError("Hub.start(): a hub starts once")
            self._loop = loop
        self._ticked_at = self._good_tick_at = self._awake_since = self._clock.monotonic()
        self._ticker = threading.Thread(target=self._tick_loop, name="hub-ticker", daemon=True)
        self._ticker.start()

    async def stop(self, wait_s: float = 5.0) -> bool:
        """On the hub's loop: from now on sockets are refused and events dropped; every socket closes 1001, and the
        sockets' ends, the queries still running and the ticker are waited for at most wait_s seconds in all (real
        time). True when all ended."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        self._stopping.set()
        with self._inbox_lock:
            self._loop = None
            self._inbox.clear()
        for sock in list(self._sockets):
            self._close(sock, GOING_AWAY)
        ended = True
        if self._serving:
            try:
                await asyncio.wait_for(self._idle.wait(), max(0.0, deadline - loop.time()))
            except TimeoutError:
                ended = False
        if self._inflight:
            _done, running = await asyncio.wait(list(self._inflight), timeout=max(0.0, deadline - loop.time()))
            ended = ended and not running
        ticker = self._ticker
        if ticker is not None:
            await anyio.to_thread.run_sync(ticker.join, max(0.0, deadline - loop.time()))
            ended = ended and not ticker.is_alive()
        return ended

    # --- publish and the drain -----------------------------------------------------------------------------------------

    def publish(self, event: Mapping[str, Any]) -> None:
        """Message 12: event for the pages, from any thread, outside a transaction (invariant 3). Returns at once: it
        never waits for the event loop or a socket, and E2 calls it under its lock. Dropped while the hub is not
        running; past INBOX_MAX waiting events dropped, and then every socket closes at the next drain. An alert, or the
        end of one, goes to the board instead, which keeps it in both cases."""
        assert_outside_tx("Hub.publish")
        if isinstance(event, Mapping) and event.get("type") in ("alert", "alert_over"):
            self._raise(event)
            return
        with self._inbox_lock:
            loop = self._loop
            if loop is None:
                return
            if len(self._inbox) >= INBOX_MAX:
                self._overflowed += 1
                self.stats.dropped += 1
                return
            self._inbox.append(event)
            if self._wake_pending:
                return
            self._wake_pending = True
            self.stats.posted += 1
        try:
            loop.call_soon_threadsafe(self._drain)  # never blocks: a full wake-up pipe is skipped, the wake still runs
        except RuntimeError:  # the loop closed after a stop: nobody is left to tell
            log.debug("hub_publish_after_stop", engine="E4")

    def _raise(self, event: Mapping[str, Any]) -> None:
        """An alert or its end to the board, and one callback a burst to the loop, which sends the list."""
        if not self.alerts.add(event):
            return
        with self._inbox_lock:
            if self._loop is None or self._alerts_pending:
                return
            self._alerts_pending = True
        self._post(self._alerts_changed)

    def _alerts_changed(self) -> None:
        with self._inbox_lock:
            self._alerts_pending = False  # before the list is read: a later change posts again
        if self._loop is not None:
            self._show_alerts(self._clock.monotonic())

    def _show_alerts(self, now: float) -> None:
        """On the loop: the list to the topic staff when it changed, at most every ALERTS_EVERY_S; the tick sends what
        came sooner."""
        if self.alerts.rev == self._alerts_rev:
            return
        if self._alerts_sent_at is not None and now - self._alerts_sent_at < ALERTS_EVERY_S:
            return
        listed = self.alerts.snapshot()
        self._alerts_rev, self._alerts_sent_at = listed["rev"], now
        subscribers = self._subscribers.get("staff")
        if subscribers:
            body = _dumps(listed)
            for sock in list(subscribers):
                self._enqueue(sock, "staff", body, _ALERTS_KEY, None)

    def _drain(self) -> None:
        """On the loop: up to DRAIN_BATCH events routed, then the loop's other work before the next batch. After an
        overflow every socket is closed instead, since each missed events: the pages reconnect and refetch."""
        loop = self._loop
        with self._inbox_lock:
            overflowed, self._overflowed = self._overflowed, 0
            if overflowed:
                waiting = len(self._inbox)
                self._inbox.clear()
                batch: list[Mapping[str, Any]] = []
            else:
                waiting = 0
                batch = [self._inbox.popleft() for _ in range(min(DRAIN_BATCH, len(self._inbox)))]
            more = bool(self._inbox) and loop is not None
            self._wake_pending = more
        self.stats.drains += 1
        if overflowed:
            log.error("hub_inbox_full", engine="E4", inbox_max=INBOX_MAX, dropped=overflowed + waiting,
                      sockets=len(self._sockets), detail="every socket closed 4408: the pages refetch")
            for sock in list(self._sockets):
                self._close(sock, SLOW)
            return
        try:
            for event in batch:
                self.stats.routed += 1
                try:
                    self._route(event)
                except Exception:  # noqa: BLE001 (one event's failure is logged; the others still go)
                    log.exception("hub_event_failed", engine="E4", type=_label(event))
        finally:
            if more and loop is not None:
                loop.call_soon(self._drain)  # after the senders this batch woke, which the loop runs first

    def _route(self, event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):  # an engine's mistake: the rest of the batch still goes
            self._drop(_label(event), "an event is a JSON object")
            return
        name = event.get("type")
        kind = _KINDS.get(name) if isinstance(name, str) else None
        if kind is None or not isinstance(name, str):
            self._drop(_label(event), "no topic takes this event type")
            return
        topic = _topic(name, event)
        if topic is None:
            self._drop(name, "the event lacks the user_id or lab_session_id its topic is named by")
            return
        subscribers = self._subscribers.get(topic)
        if not subscribers:
            return
        if not kind.coalesce:
            key: Hashable = object()
        elif name == "job_state":  # a run's end keeps its own entry: the release that follows never replaces it
            key = (name, event.get("job_id"), event.get("state") in _END_STATES)
        else:
            key = (name,)
        at = _at(event) if kind.coalesce else None
        bodies: dict[bool, str] = {}
        for sock in list(subscribers):  # a socket closed as slow leaves the dict
            caller, user = sock.caller, sock.user
            if caller is None or user is None:
                continue
            if name == "job_state" and caller.scope.lab and event.get("sitting_id") != caller.scope.sitting_id:
                continue  # section 19: a student in a lab sitting gets only the sitting's job events
            staff = user.role in STAFF
            body = bodies.get(staff)
            if body is None:
                body = bodies[staff] = _dumps(_project(event, kind.staff if staff else kind.student))
            self._enqueue(sock, topic, body, key, at)

    def _drop(self, label: str, detail: str) -> None:
        """An event no page gets: dropped, and logged once a label (at most LOGGED_TYPES_MAX labels)."""
        if label not in self._logged_types and len(self._logged_types) < LOGGED_TYPES_MAX:
            self._logged_types.add(label)
            log.warning("hub_event_dropped", engine="E4", type=label, detail=detail)

    def _enqueue(self, sock: _Socket, topic: str | None, body: str, key: Hashable, at: datetime | None) -> None:
        """Into the socket's queue: an entry with the same key still waiting is replaced, unless it is newer, and the
        replacement moves to the queue's end (arrival order). Past QUEUE_MAX events, or CONTROL_MAX of the hub's own
        messages (topic None, counted apart so that a ping never closes a socket that keeps up), the socket is closed
        as slow, never waited for."""
        if sock.closed:
            return
        queue = sock.queue
        waiting = queue.get(key)
        if waiting is not None:
            if at is None or waiting[2] is None or waiting[2] <= at:
                queue[key] = (topic, body, at)
                queue.move_to_end(key)
            self.stats.coalesced += 1
            return
        control = topic is None
        full = sock.controls >= CONTROL_MAX if control else len(queue) - sock.controls >= QUEUE_MAX
        if full:
            self.stats.slow_closed += 1
            log.info("hub_slow_client_closed", engine="E4", user_id=sock.user.user_id if sock.user else None,
                     address=sock.address, queued=len(queue))
            self._close(sock, SLOW)
            return
        queue[key] = (topic, body, at)
        if control:
            sock.controls += 1
        sock.ready.set()

    def _control(self, sock: _Socket, payload: Mapping[str, Any]) -> None:
        """A message of the hub's own (hello, subscribed, refused, ping): no topic and no seq; pings coalesce."""
        self._enqueue(sock, None, _dumps(payload), _PING_KEY if payload is _PING else object(), None)

    # --- sockets -------------------------------------------------------------------------------------------------------

    async def serve(self, websocket: WebSocket) -> None:
        """WS /ws/events: one page's socket, from the handshake to its close. Never raises for the page's doing."""
        loop = asyncio.get_running_loop()
        address = websocket.client.host if websocket.client is not None else "unknown"
        key = address_key(address)
        refusal = self._refusal(loop, websocket, key)
        if refusal is not None:
            self.stats.refused += 1
            log.debug("hub_refused", engine="E4", address=address, detail=refusal)
            await self._send_close(websocket, TRY_AGAIN)  # before accept: uvicorn answers 403
            return
        sock = _Socket(websocket, address, self._clock.monotonic())
        self._sockets[sock] = None
        self._authless_all[sock] = None
        self._authless.setdefault(key, {})[sock] = None
        count = self._unauthenticated[key] = self._unauthenticated.get(key, 0) + 1
        self.stats.most_unauthenticated = max(self.stats.most_unauthenticated, count)
        self._serving += 1
        self._idle.clear()
        try:
            await self._run(sock)
        finally:
            self._close(sock, None)  # forgotten whatever happened; nothing when already closed
            self._serving -= 1
            if not self._serving:
                self._idle.set()

    def _refusal(self, loop: asyncio.AbstractEventLoop, websocket: WebSocket, key: str) -> str | None:
        """Why a handshake is refused before accept, None when it is not: the hub not running on this loop, a page of
        another site, or a cap no idle socket can make room under. The Origin goes first, so a foreign page never
        takes an idle socket's place."""
        if self._loop is not loop:
            return "the hub is not running"
        if _foreign(websocket):
            return "a page of another site"
        if not self._room(key):
            return "a cap, every socket under it past its auth message"
        return None

    def _room(self, key: str) -> bool:
        """Room for one more socket of key. At the address cap the key's oldest socket yet to send its auth message
        closes 1013 to make it, at SOCKETS_MAX the oldest such socket of any address: a page sends its auth at once,
        so only an idle socket gives its place (the security review's finding 2, D-240). False when none can."""
        mine = self._authless.get(key)
        at_cap = self._unauthenticated.get(key, 0) >= UNAUTHENTICATED_AN_ADDRESS
        if (at_cap and not mine) or (len(self._sockets) >= SOCKETS_MAX and not self._authless_all):
            return False
        if at_cap and mine:
            self._evict(next(iter(mine)))
        if len(self._sockets) >= SOCKETS_MAX:
            self._evict(next(iter(self._authless_all)))
        return True

    def _evict(self, sock: _Socket) -> None:
        self.stats.evicted += 1
        log.debug("hub_socket_evicted", engine="E4", address=sock.address)
        self._close(sock, TRY_AGAIN)

    def _drop_authless(self, sock: _Socket) -> None:
        """The socket sent its auth message, or closed: it no longer gives its place at a cap."""
        self._authless_all.pop(sock, None)
        mine = self._authless.get(sock.key)
        if mine is not None:
            mine.pop(sock, None)
            if not mine:
                del self._authless[sock.key]

    async def _run(self, sock: _Socket) -> None:
        websocket = sock.websocket
        try:
            await websocket.accept()
        except (WebSocketDisconnect, WebSocketDisconnected, RuntimeError, OSError):
            return  # the peer left during the handshake
        tasks: list[asyncio.Task[None]] = []
        try:
            if not sock.closed:
                sock.tasks = [asyncio.create_task(self._guard(sock, self._read(sock), lasting=True)),
                              asyncio.create_task(self._guard(sock, self._send(sock), lasting=True))]
                await sock.done.wait()
        finally:
            tasks = [*sock.tasks, *([sock.recheck] if sock.recheck is not None else [])]
            for task in tasks:
                task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=self._close_wait_s)  # a query in flight ends on its own
        if sock.close_code is not None:
            await self._send_close(websocket, sock.close_code)

    async def _send_close(self, websocket: WebSocket, code: int) -> None:
        """The close frame, waited for at most the close wait: uvicorn's close, like its send, waits until the peer
        reads, which a stuck peer never does (its transport then stays until TCP gives up: C-1's caps, D-236)."""
        with contextlib.suppress(TimeoutError, WebSocketDisconnect, WebSocketDisconnected, RuntimeError, OSError):
            await asyncio.wait_for(websocket.close(code), self._close_wait_s)

    async def _guard(self, sock: _Socket, work: Coroutine[Any, Any, None], *, lasting: bool = False) -> None:
        """Runs one of a socket's tasks: the peer gone ends the socket quietly, any other error closes it 1011, and so
        does a lasting task (the reader, the sender) that ended without closing it, which nothing else would."""
        try:
            await work
        except (WebSocketDisconnect, WebSocketDisconnected):
            self._close(sock, None)
        except Exception:  # noqa: BLE001 (logged with its traceback; the socket closes 1011 and the hub goes on)
            log.exception("hub_socket_failed", engine="E4", address=sock.address)
            self._close(sock, SERVER_ERROR)
        else:
            if lasting and not sock.closed:
                log.error("hub_socket_failed", engine="E4", address=sock.address,
                          detail="a socket's task ended without closing it")
                self._close(sock, SERVER_ERROR)

    def _close(self, sock: _Socket, code: int | None) -> None:
        """Ends a socket: forgotten at once (its caps, topics and queue freed); serve() then stops its tasks and sends
        the close frame with code, none when code is None (the peer left)."""
        if sock.closed:
            return
        sock.closed = True
        sock.close_code = code
        sock.queue.clear()
        sock.controls = 0
        self._sockets.pop(sock, None)
        self._drop_authless(sock)
        self._release(sock)
        if sock.user is not None:
            mine = self._users.get(sock.user.user_id)
            if mine is not None and sock in mine:
                mine.remove(sock)
                if not mine:
                    del self._users[sock.user.user_id]
        for topic in sock.topics:
            subscribers = self._subscribers.get(topic)
            if subscribers is not None:
                subscribers.pop(sock, None)
                if not subscribers:
                    del self._subscribers[topic]
        sock.done.set()

    def _release(self, sock: _Socket) -> None:
        """The socket no longer counts among its address's unauthenticated sockets."""
        if sock.counted:
            sock.counted = False
            left = self._unauthenticated.get(sock.key, 1) - 1
            if left > 0:
                self._unauthenticated[sock.key] = left
            else:
                self._unauthenticated.pop(sock.key, None)

    async def _send(self, sock: _Socket) -> None:
        """The socket's one writer: each entry with its topic, its seq and sent_at, in queue order. A send uvicorn
        refuses with RuntimeError (it closed the connection itself: its keepalive ping went unanswered, a second line
        beside the hub's own) ends the socket as the peer gone, not as an error."""
        while True:
            await sock.ready.wait()
            while sock.queue:
                _key, (topic, body, _at) = sock.queue.popitem(last=False)
                if topic is None:
                    sock.controls -= 1
                try:
                    await sock.websocket.send_text(self._envelope(sock, topic, body))
                except RuntimeError:
                    self._close(sock, None)
                    return
            sock.ready.clear()

    def _envelope(self, sock: _Socket, topic: str | None, body: str) -> str:
        sent_at = datetime.fromtimestamp(self._clock.time(), UTC).isoformat()
        if topic is None:
            return f'{{"sent_at":"{sent_at}",{body[1:]}'
        seq = sock.topics.get(topic, 0) + 1
        sock.topics[topic] = seq
        return f'{{"topic":{json.dumps(topic)},"seq":{seq},"sent_at":"{sent_at}",{body[1:]}'

    async def _read(self, sock: _Socket) -> None:
        """The page's messages, one at a time: the rate first, then the size, then the parse, so each costs O(1) until
        it is known to be small."""
        while True:
            message = await sock.websocket.receive()
            if message["type"] == "websocket.disconnect":
                self._close(sock, None)
                return
            now = self._clock.monotonic()
            sock.heard_at = now
            if not _take(sock, now):
                log.info("hub_rate_closed", engine="E4", address=sock.address)
                self._close(sock, TOO_MANY)
                return
            text = message.get("text")
            if not isinstance(text, str):  # a binary frame
                self._close(sock, POLICY)
                return
            if len(text) > MESSAGE_MAX or len(text.encode("utf-8", "surrogatepass")) > MESSAGE_MAX:
                self._close(sock, TOO_BIG)
                return
            data = _parse(text)
            if data is None:
                self._close(sock, POLICY)
                return
            handled = await (self._authenticate(sock, data) if sock.caller is None else self._handle(sock, data))
            if not handled:
                return

    async def _authenticate(self, sock: _Socket, data: dict[str, Any]) -> bool:
        if data.get("type") != "auth" or data.keys() != {"type", "token"}:
            self._close(sock, POLICY)
            return False
        token = data["token"]
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            self._close(sock, UNAUTHORIZED)
            return False
        sock.auth_received = True  # AUTH_S ends here, not when the query returns: a slow database never closes 4401
        self._drop_authless(sock)
        ended = self._ended
        try:
            caller = await self._query(partial(self._load, token_hash(token), sock.address))
        except ApiError:
            log.debug("hub_auth_refused", engine="E4", address=sock.address)
            self._close(sock, UNAUTHORIZED)
            return False
        except Exception:  # noqa: BLE001 (a database error: logged, and the socket closes 1011, which the page retries)
            self._failed("hub_auth_failed", address=sock.address)
            self._close(sock, SERVER_ERROR)
            return False
        if sock.closed:
            return False
        if self._ended_since(caller, self._ended - ended):  # its close found no caller here while the query ran
            log.debug("hub_auth_raced", engine="E4", address=sock.address)
            self._close(sock, TRY_AGAIN)
            return False
        if caller.user is None:  # the access query names a user for ANYONE: the server's fault, not the page's
            log.error("hub_auth_failed", engine="E4", address=sock.address, detail="the access query named no user")
            self._close(sock, SERVER_ERROR)
            return False
        self._admit(sock, caller, caller.user)
        return True

    def _ended_since(self, caller: Caller, count: int) -> bool:
        """One of the last count session closes names caller's token or user, or count reaches past the ENDS_KEPT the
        hub keeps, so it cannot tell (the security review's finding 4, D-240): at most ENDS_KEPT tests an auth."""
        if count > len(self._ends):
            return True
        return any(test(caller) for test in itertools.islice(reversed(self._ends), count))

    def _admit(self, sock: _Socket, caller: Caller, user: User) -> None:
        """An authenticated socket: its address's count released, the user's oldest socket closed 4409 when this is a
        fourth (that page waits for its user to come back to it, D-238), its topics given and the hello queued before
        any event; for staff the list of alerts right after it."""
        self._release(sock)
        sock.caller, sock.user = caller, user
        sock.heard_at = sock.pinged_at = sock.checked_at = self._clock.monotonic()
        mine = self._users.get(user.user_id, [])
        for oldest in mine[:max(0, len(mine) - SOCKETS_A_USER + 1)]:
            log.info("hub_socket_replaced", engine="E4", user_id=user.user_id, address=oldest.address)
            self._close(oldest, REPLACED)
        self._users.setdefault(user.user_id, []).append(sock)
        topics = [f"user:{user.user_id}"]
        if user.role in STAFF:
            topics.append("staff")
        scope = caller.scope
        if scope.sitting_id is not None and scope.lab_session_id is not None:
            topics.append(f"evaluation:{scope.lab_session_id}")
        for topic in topics:
            self._join(sock, topic)
        self._control(sock, {"type": "hello", "user_id": user.user_id, "role": user.role, "topics": topics})
        if user.role in STAFF:
            self._enqueue(sock, "staff", _dumps(self.alerts.snapshot()), _ALERTS_KEY, None)

    def _join(self, sock: _Socket, topic: str) -> None:
        sock.topics[topic] = 0
        self._subscribers.setdefault(topic, {})[sock] = None

    async def _handle(self, sock: _Socket, data: dict[str, Any]) -> bool:
        kind = data["type"]
        if kind == "pong" and data.keys() == {"type"}:
            return True
        if kind == "subscribe" and data.keys() <= {"type", "topic", "id"}:
            return await self._subscribe(sock, data.get("topic"), data.get("id"))
        self._close(sock, POLICY)
        return False

    async def _subscribe(self, sock: _Socket, name: object, ident: object) -> bool:
        topic = _topic_of(name, ident)
        if topic is None or not isinstance(name, str):
            self._close(sock, POLICY)
            return False
        answer = {"topic": name, "id": ident}
        if topic in sock.topics:
            self._control(sock, {"type": "subscribed", **answer})
            return True
        try:
            allowed = len(sock.topics) < TOPICS_MAX and await self._may(sock, name, ident)
        except Exception:  # noqa: BLE001 (a database error: logged; 1011, which the page retries, tells nothing)
            self._failed("hub_subscribe_failed", user_id=sock.user.user_id if sock.user else None, topic=name)
            self._close(sock, SERVER_ERROR)
            return False
        if sock.closed:
            return False
        if allowed:
            self._join(sock, topic)
            self._control(sock, {"type": "subscribed", **answer})
            return True
        sock.refusals += 1
        if sock.refusals > REFUSALS_MAX:
            log.info("hub_refusals_closed", engine="E4", user_id=sock.user.user_id if sock.user else None,
                     address=sock.address)
            self._close(sock, POLICY)
            return False
        self._control(sock, {"type": "refused", **answer})
        return True

    async def _may(self, sock: _Socket, name: str, ident: object) -> bool:
        """Section 19's check of one topic. A refusal tells nothing: a student's costs no query, and a staff member's
        evaluation or monitor costs one, whether the evaluation exists or not. A database error raises: not a refusal,
        which the page could not tell from a real one (the caller closes 1011)."""
        caller, user = sock.caller, sock.user
        if caller is None or user is None:
            return False
        staff = user.role in STAFF
        if name == "user":
            return ident == user.user_id
        if name == "staff":
            return staff
        if name == "system":
            return not caller.scope.lab  # a student in a lab sitting gets only its evaluation
        if not staff:
            return (name == "evaluation" and caller.scope.sitting_id is not None
                    and caller.scope.lab_session_id == ident)
        return await self._query(partial(self._owns, user, cast(int, ident)))

    async def _query(self, fn: Callable[[], T]) -> T:
        """fn in a worker thread, at most QUERIES_AT_ONCE at once. The work runs in a task of its own that keeps its
        slot until the thread returns: a caller cancelled meanwhile (its socket closed) stops waiting at once, and
        the slot is not freed early, as anyio frees it on a native cancel while the thread still runs (D-239)."""
        def counted() -> T:
            with self._queries_lock:
                self._queries += 1
                self.stats.most_queries = max(self.stats.most_queries, self._queries)
            try:
                return fn()
            finally:
                with self._queries_lock:
                    self._queries -= 1

        work = asyncio.ensure_future(anyio.to_thread.run_sync(counted, limiter=self._limiter))
        self._inflight.add(work)
        work.add_done_callback(self._query_done)
        return await asyncio.shield(work)

    def _query_done(self, work: asyncio.Future[Any]) -> None:
        self._inflight.discard(work)
        if not work.cancelled():
            work.exception()  # retrieved: a caller that stopped waiting no longer takes it

    def _failed(self, event: str, **fields: Any) -> None:
        """A failed query, logged with its traceback at most once a RECHECK_S a log line, with the failures since
        the last line: in an outage every socket's query fails, and 300 pages retrying would flood the log."""
        now = self._clock.monotonic()
        last = self._failures.get(event)
        if last is not None and now - last[0] < RECHECK_S:
            self._failures[event] = (last[0], last[1] + 1)
            return
        self._failures[event] = (now, 0)
        log.exception(event, engine="E4", failures=(last[1] if last is not None else 0) + 1, **fields)

    # --- the ticker ------------------------------------------------------------------------------------------------------

    def _tick_loop(self) -> None:
        """The ticker thread: a tick posted to the loop every TICK_S on the Clock, one at a time."""
        while not self._clock.wait(self._stopping, TICK_S):
            loop = self._loop
            if loop is None:
                return
            if self._tick_pending:
                continue
            self._tick_pending = True
            try:
                loop.call_soon_threadsafe(self._tick)
            except RuntimeError:  # the loop closed
                return

    def _tick(self) -> None:
        self._tick_pending = False
        if self._loop is None:
            return
        now = self._clock.monotonic()
        if now - self._ticked_at >= STALLED_S:
            self._awake_since = now
        self._ticked_at = now
        parts = (("watchdog", self._check_watchdog), ("alerts", self._show_alerts), ("timers", self._timers))
        for part, run in parts:  # the alerts first: a broken timer never keeps them back
            try:
                run(now)
            except Exception as exc:  # noqa: BLE001 (logged when its failure starts or changes; the next tick runs)
                failure = failure_key(exc)
                if self._tick_failures.get(part) != failure:
                    self._tick_failures[part] = failure
                    log.exception("hub_tick_failed", engine="E4", part=part)
            else:
                self._tick_failures.pop(part, None)
        if not self._tick_failures:
            self._good_tick_at = now

    def _check_watchdog(self, now: float) -> None:
        """Who watches the watchdog (docs/plans/C-1c.md, question a): watchdog_silent holds while it has not looked for
        WATCHDOG_SILENT_S, counted anew from a tick that came late, since after a sleep both threads wake up in any
        order. Its line is written one tick after the message left: a log that blocks must not keep it back."""
        unlogged, self._unlogged = self._unlogged, None
        if unlogged is not None:
            event, age = unlogged
            write = log.error if event == "watchdog_silent" else log.info
            write(event, engine="E4", age_s=round(age, 1))
        last_look = self._last_look
        if last_look is None:
            return
        looked_at = last_look()
        counted_from = looked_at if self._silent else max(looked_at, self._awake_since)  # only a look ends it
        silent = now - counted_from >= WATCHDOG_SILENT_S
        if silent == self._silent:
            return
        self._silent = silent
        if silent:
            self.alerts.add({"type": "alert", "kind": "watchdog_silent",
                             "detail": f"the last look ended {now - looked_at:.0f} s ago"})
            self._unlogged = ("watchdog_silent", now - looked_at)
        else:
            self.alerts.add({"type": "alert_over", "kind": "watchdog_silent"})
            self._unlogged = ("watchdog_looks_again", now - looked_at)

    def _timers(self, now: float) -> None:
        for sock in list(self._sockets):
            if sock.closed:
                continue
            if sock.caller is None or sock.user is None:
                if not sock.auth_received and now - sock.opened_at >= AUTH_S:
                    log.debug("hub_auth_timeout", engine="E4", address=sock.address)
                    self._close(sock, UNAUTHORIZED)
                continue
            if now - sock.heard_at >= SILENT_S:
                log.info("hub_silent_closed", engine="E4", user_id=sock.user.user_id, address=sock.address)
                self._close(sock, SLOW)
                continue
            if now - sock.pinged_at >= PING_EVERY_S:
                sock.pinged_at = now
                self._control(sock, _PING)
            if sock.recheck is None and now - sock.checked_at >= RECHECK_S and not sock.closed:
                sock.recheck = asyncio.get_running_loop().create_task(self._guard(sock, self._recheck(sock)))

    async def _recheck(self, sock: _Socket) -> None:
        """The access query again: a token ended, or a user whose role or sitting changed, closes 4401; a database
        error closes nothing (logged at most once every RECHECK_S)."""
        caller = sock.caller
        if caller is None or caller.user is None:
            return
        try:
            fresh = await self._query(partial(self._load, caller.token_hash, sock.address))
        except ApiError:
            fresh = None
        except Exception:  # noqa: BLE001 (the socket stays; logged at most once a period)
            self._failed("hub_recheck_failed", user_id=caller.user.user_id)
            return
        finally:
            sock.checked_at = self._clock.monotonic()
            sock.recheck = None
            self.stats.rechecks += 1
        if fresh is None or fresh.user != caller.user or fresh.scope != caller.scope:
            log.info("hub_recheck_closed", engine="E4", user_id=caller.user.user_id, address=sock.address)
            self._close(sock, UNAUTHORIZED)

    # --- the watchdog: from any thread -----------------------------------------------------------------------------------

    def watch(self, last_look: Callable[[], float] | None) -> None:
        """When the watchdog's last look ended, on the hub's clock; None once it is told to stop, so that a slow stop
        raises nothing."""
        self._last_look = last_look

    def watchdog_age(self) -> float | None:
        """Seconds since the watchdog's last look ended; None while none runs."""
        last_look = self._last_look
        return None if last_look is None else max(0.0, self._clock.monotonic() - last_look())

    def last_tick(self) -> float:
        """When the hub last ticked with every part of it done, the start before the first: a hub that ticks and no longer
        checks its pages is silent too (C-1c)."""
        return self._good_tick_at

    def users(self) -> dict[str, int]:
        """The authenticated sockets of each user; read on the loop."""
        return {user_id: len(mine) for user_id, mine in self._users.items()}

    def queries(self) -> tuple[int, int]:
        """The hub's queries holding one of the QUERIES_AT_ONCE slots, and those waiting for one; read on the loop."""
        held = self._limiter.statistics()
        return held.borrowed_tokens, held.tasks_waiting

    # --- other engines' calls: from any thread -------------------------------------------------------------------------

    def close_token(self, hashed: str) -> None:
        """A session ended (logout): the token's sockets close 4401. Returns at once, from any thread."""
        self._post(partial(self._close_where, lambda caller: caller.token_hash == hashed))

    def close_user(self, user_id: str) -> None:
        """The user's role or account changed: their sockets close 4401. Returns at once, from any thread."""
        self.close_users((user_id,))

    def close_users(self, user_ids: Collection[str]) -> None:
        """As close_user() for all of them (the sittings of an exam that has ended, E2-8): one callback and one pass over the
        sockets, and one of the ENDS_KEPT ends, whatever their number."""
        ended = frozenset(user_ids)
        if ended:
            self._post(partial(self._close_where, lambda caller: caller.user is not None and caller.user.user_id in ended))

    def _post(self, fn: Callable[[], None]) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(fn)
        except RuntimeError:  # the loop closed after a stop
            log.debug("hub_post_after_stop", engine="E4")

    def _close_where(self, test: Callable[[Caller], bool]) -> None:
        self._ended += 1  # a socket whose auth query runs now has no caller to test: its auth tests it once it has one
        self._ends.append(test)
        for sock in list(self._sockets):
            if sock.caller is not None and not sock.closed and test(sock.caller):
                log.info("hub_session_closed", engine="E4", user_id=sock.user.user_id if sock.user else None,
                         address=sock.address)
                self._close(sock, UNAUTHORIZED)


def _topic(name: str, event: Mapping[str, Any]) -> str | None:
    """The section 15 topic of an event of a known type; None when the event lacks the user or evaluation that names
    it (never user:None, which a user named None would get)."""
    if name in ("job_state", "sitting"):
        user_id = event.get("user_id")
        return f"user:{user_id}" if isinstance(user_id, str) else None
    if name in ("capacity", "admission"):
        return "system"
    ident = event.get("lab_session_id")
    return f"{name}:{ident}" if type(ident) is int else None


def _foreign(websocket: WebSocket) -> bool:
    """A browser's page of another site: its Origin names another host than the Host it asked (the security review's
    finding 3, D-240). No Origin (a client that is not a browser; the Windows client sends one, D-241) is not
    foreign; its token is checked as any page's. A reverse proxy in front of uvicorn must pass the Host on (C-1).
    Linear in the header, which uvicorn caps."""
    origin = websocket.headers.get("origin")
    if origin is None:
        return False
    host = websocket.headers.get("host", "")
    try:
        netloc = urlsplit(origin).netloc
    except ValueError:  # a malformed Origin, as "http://[x"
        return True
    return not host or netloc.lower() != host.lower()


def _label(event: object) -> str:
    """An event's type for the log, whatever the event is."""
    if isinstance(event, Mapping):
        return str(cast(Mapping[str, Any], event).get("type"))[:64]
    return f"<{type(event).__name__}>"


def _topic_of(name: object, ident: object) -> str | None:
    """The topic a subscribe message names, None when it is malformed: system and staff take no id, user a user_id,
    evaluation and monitor an evaluation's id."""
    if name in ("system", "staff"):
        return str(name) if ident is None else None
    if name == "user":
        return f"user:{ident}" if isinstance(ident, str) and USER_ID.fullmatch(ident) else None
    if name in ("evaluation", "monitor"):
        return f"{name}:{ident}" if type(ident) is int and 1 <= ident <= _MAX_ID else None
    return None


def _project(event: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """The allow-listed fields of event, every one present (null when the event lacks it, or carries anything but a
    plain value): what a page may see, never more."""
    out = {key: _plain(event.get(key)) for key in keys if key != "resources"}
    if "resources" in keys:
        items = event.get("resources")
        out["resources"] = ([{key: _plain(item.get(key)) for key in _RESOURCE} for item in items
                             if isinstance(item, Mapping)] if isinstance(items, list) else [])
    return out


def _plain(value: object) -> object:
    return value if value is None or isinstance(value, (str, int, float, bool)) else None


def _dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), allow_nan=False)


def _at(event: Mapping[str, Any]) -> datetime | None:
    """The event's at as an aware time, None when it has none."""
    value = event.get("at")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _parse(text: str) -> dict[str, Any] | None:
    """A message as a JSON object with a text type, None for anything else (deep nesting included)."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        return None
    return cast(dict[str, Any], data)


def _take(sock: _Socket, now: float) -> bool:
    """One message off the socket's token bucket: MESSAGES_PER_S a second, a burst of as many."""
    sock.tokens = min(float(MESSAGES_PER_S), sock.tokens + (now - sock.refilled_at) * MESSAGES_PER_S)
    sock.refilled_at = now
    if sock.tokens < 1.0:
        return False
    sock.tokens -= 1.0
    return True


router = APIRouter()


@router.websocket(PATH)
async def events(websocket: WebSocket) -> None:
    """WS /ws/events (section 17): the app's hub serves the socket."""
    hub = cast(Hub, websocket.app.state.hub)
    await hub.serve(websocket)


declare(events, ACCESS)
