"""The edge (PRODUCT_SPEC section 19, plan 12.1): uvicorn's options in one place, and the bounds on every connection
(slice C-1a, docs/plans/C-1a.md; D-254, D-255, D-346). main() and every test that runs the real server build uvicorn only
through uvicorn_config(), so what the tests check is what the lab PC runs.

uvicorn keeps parsing and serving. EdgeTransport stands between each connection's transport and its protocol from the
open to the end, an upgrade to a WebSocket included: it holds the connection's place in the registry
(app/connections.py), its deadlines and its write checks. CappedHttp and CappedWebSockets are thin subclasses of
uvicorn's two protocol classes that tell it where a request stands. Everything runs on the event loop's thread, so there
is no lock; the timers are the loop's own, real time, as D-195 reads bounds on real waits.

What a connection may do:
- HTTP: a head within HEAD_S and HEAD_MAX, a JSON body within BODY_S, an upload's within its own bound, no trailers, one
  request at a time (a second one before the first answer's end closes the connection after that answer), and KEEPALIVE_S
  of silence between two requests. While the app works on a whole request there is no deadline: the app has its own.
- An answer leaves in pieces of PIECE (InPieces), and its reader must take each within PAUSED_S.
- An early answer, a refusal above all, reaches a client that is still sending: the answer, the end of our side, then
  what still arrives is read and dropped for up to BODY_S. An instant close would reset the connection, and the client
  would lose the answer with it.
- A live socket: WS_WAITING_MAX messages, or pieces of one, that the app has not taken, WS_FRAMES_PER_S frames of any
  kind, and WS_BUFFER_MAX bytes that its page has not read. The hub has its own rules, and sees messages only. Once the
  app has closed it, its page has BODY_S to answer, and its place can be taken.

On Windows the connections are also accepted here (AcceptLoop), since asyncio's own accept loop ends for good at the
first client that resets too early.

What relies on uvicorn's and asyncio's internals is listed in docs/plans/C-1a.md, question 5, with the tests that hold it,
and in docs/plans/C-1a-log.md, step 8.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import struct
import sys
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, Final, cast

import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from websockets.frames import CloseCode, Frame

from app.common.logging import log
from app.connections import Connections, Limits, Place
from app.e4_monitoring.api import NO_STORE, SECURITY_HEADERS, UPLOADS_BUSY, UPLOADS_RETRY_AFTER_S
from app.e4_monitoring.auth import address_key
from app.e4_monitoring.uploads import is_upload

LOOP: Final = "asyncio"            # the standard library's ("auto" picks uvloop on Linux): a proposal, C-1b's review
PYTHON_ON_WINDOWS: Final = (3, 13)  # AcceptLoop was checked with its asyncio alone; main() refuses another (D-347)
ACCEPT_AGAIN_S: Final = 1.0        # before the next try when an accept cannot start: Windows is out of sockets
LINUX: Final = sys.platform == "linux"
TCP_USER_TIMEOUT: Final = 18       # linux/tcp.h's number: the socket module has the name on Linux only
WS_MAX_SIZE: Final = 8192          # a frame past 8 KiB closes the socket before the hub's 4 KiB check (D-237)
WS_PING_S: Final = 20.0            # uvicorn pings each socket every 20 s and drops it without a pong in 20 s more
WS_PING_TIMEOUT_S: Final = 20.0
GRACEFUL_S: Final = 10             # requests still running at a stop get 10 s, then the lifespan's shutdown runs
LIMITS: Final = Limits()
WIRE: Final = "app.edge"           # the name of a request's EdgeTransport among its scope's extensions
SUMMARY_S: Final = 60.0            # edge_summary at most this often
# The counts that make edge_summary worth a line; it also gives the others that changed. A browser's spare connection
# (silent) and an early answer during an upload (drained) are ordinary.
_NOTED: Final = frozenset({"taken", "refused", "head_timeouts", "body_timeouts", "heads_too_large", "pipelined",
                           "trailers", "paused_cut", "closing_cut", "buffer_cut", "ws_floods", "accept_failures"})
_NOW: Final = frozenset({"open", "open_max", "admitted", "held", "held_max"})  # not counts of something that went wrong
_BUSY: Final = json.dumps({"error": UPLOADS_BUSY}).encode()
_BUSY_HEADERS: Final = [(name.encode(), value.encode()) for name, value in (
    ("content-type", "application/json"), ("content-length", str(len(_BUSY))), ("connection", "close"),
    ("retry-after", str(UPLOADS_RETRY_AFTER_S)), NO_STORE, *SECURITY_HEADERS)]


async def busy(scope: Scope, receive: Receive, send: Send) -> None:
    """The app of a refused connection: 503, or no handshake. The pages retry both by themselves."""
    if scope["type"] == "websocket":
        await send({"type": "websocket.close"})  # before an accept: uvicorn answers 403
        return
    await send({"type": "http.response.start", "status": 503, "headers": _BUSY_HEADERS})
    await send({"type": "http.response.body", "body": _BUSY})


class InPieces:
    """The app, its answers sent in pieces of at most `piece` bytes, each written once the one before has left. Written
    at once, Windows takes 10 MiB whole for a client that never reads: the connection would never count as paused, and
    nothing would bound what waits (check 3). What has not left yet counts in the budget of unread answers, and behind an
    answer that nobody reads the app is not started: the next one would be built whole and wait where nothing counts it.

    An answer is over with its last byte, which its Content-Length tells, not with the app's last message: a file of just
    64 KiB ends with an empty one, sent after the browser has the whole file and may have asked for the next."""

    def __init__(self, app: ASGIApp, piece: int) -> None:
        self.app = app
        self.piece = piece

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        wire: EdgeTransport | None = scope.get("extensions", {}).get(WIRE) if scope["type"] == "http" else None
        if wire is not None:
            if not await wire.read_up():
                return
            send = _Answer(scope["method"] == "HEAD", wire, send, self.piece)
        await self.app(scope, receive, send)


class _Answer:
    """One answer on its way out: the send() its app gets."""

    def __init__(self, head_only: bool, wire: EdgeTransport, send: Send, piece: int) -> None:
        self._head_only = head_only
        self._wire = wire
        self._send = send
        self._piece = piece
        self._left: int | None = None  # bytes of its Content-Length not yet sent, None without one
        self._over = False

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            await self._send(message)
            self._left = 0 if self._head_only or message["status"] in (204, 304) else _declared(message)
            if self._left == 0:
                self._over = True
                await self._send({"type": "http.response.body", "body": b""})
        elif message["type"] != "http.response.body":
            await self._send(message)
        elif not self._over:
            await self._body(message.get("body", b""), message.get("more_body", False))
        elif message.get("body") and not self._head_only:
            await self._send(message)  # more than its Content-Length: uvicorn's to refuse

    async def _body(self, body: bytes, more: bool) -> None:
        if self._left is not None:
            self._left -= len(body)
            more = more and self._left != 0
        self._over = not more
        wire, at = self._wire, 0
        wire.holds(len(body))  # whole until its last piece is written: so long the app keeps all of it
        try:
            while True:
                piece = body[at:at + self._piece]
                at += len(piece)
                await self._send({"type": "http.response.body", "body": piece, "more_body": more or at < len(body)})
                if at >= len(body):  # not when the connection has ended either: uvicorn would log an answer cut short
                    return
        finally:
            wire.holds(0)


def _declared(message: Message) -> int | None:
    for name, value in message.get("headers", []):
        if name.lower() == b"content-length":
            return int(value) if value.isdigit() else None
    return None


class Edge:
    """One server's connections: the limits, the places, the counts, and edge_summary."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.places = Connections(limits)
        self.stats = self.places.stats
        self._told: dict[str, int] = asdict(self.stats)
        self._next = 0.0
        self._timer: asyncio.TimerHandle | None = None

    def noticed(self) -> None:
        """Something was taken, refused or cut: edge_summary is written now, or once SUMMARY_S since the last one have
        passed."""
        if self._timer is None:
            loop = asyncio.get_running_loop()
            self._timer = loop.call_later(max(0.0, self._next - loop.time()), self._summary, loop)

    def _summary(self, loop: asyncio.AbstractEventLoop) -> None:
        self._timer, self._next = None, loop.time() + SUMMARY_S
        counts = asdict(self.stats)
        since = {name: count - self._told[name] for name, count in counts.items() if name not in _NOW}
        self._told = counts
        if any(since[name] for name in _NOTED):
            busiest, most = self.places.busiest() or (None, 0)
            log.warning("edge_summary", **{name: count for name, count in since.items() if count}, open=self.stats.open,
                        held=self.stats.held, held_max=self.stats.held_max, busiest=busiest, busiest_open=most)


def tune(sock: Any, limits: Limits) -> None:
    """On Linux: a peer that vanished is given up after TCP_USER_TIMEOUT_S, not 15 minutes, and what the kernel holds for a
    reader stays small, where it would grow to 4 MiB a connection outside every budget here. Windows does both by itself."""
    if LINUX:
        with contextlib.suppress(OSError):  # already reset: its end is on the way
            sock.setsockopt(socket.IPPROTO_TCP, TCP_USER_TIMEOUT, limits.tcp_user_timeout_s * 1000)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, limits.send_buffer)


def drop_unsent(sock: Any) -> None:
    """On Linux: the socket's close resets the connection, so the kernel does not keep, and send, what a reader left
    unread."""
    if LINUX:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


class EdgeTransport(asyncio.Transport):
    """A connection's transport as its protocol sees it. Everything passes through; on the way it keeps the place in the
    registry, one read deadline (due()) and one write deadline (a pause without a piece read, PAUSED_S), and it decides
    how the connection ends: close() lets what waits leave, cut() and end() do not.

    A connection is paused while one byte waits: its answer would be lost if it were taken as an idle one, and on Windows
    each answer's last bytes wait for a step of the loop. So asyncio's own limits are set to 0, and it says when the buffer
    is empty; the app is made to wait past WRITE_HIGH."""

    def __init__(self, transport: asyncio.Transport, protocol: CappedHttp, edge: Edge,
                 loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self._transport = transport
        self._protocol: CappedHttp | CappedWebSockets = protocol
        self._edge = edge
        self._loop = loop
        peer = transport.get_extra_info("peername")  # as the accept gave it: a socket already reset knows none (Linux)
        self.place = Place(address_key(peer[0]) if peer else "", self._taken)
        self.unread = False    # the peer may still be sending what the app will not read
        self.deaf = False      # what arrives is dropped
        self.stopping = False  # the server stops: no connection is read on after its answer
        self.ended = False     # cut, or lost
        self.handed_over = False  # its HTTP protocol has given it to the WebSocket one
        self._closing = False
        self._paused = False   # bytes wait for the reader
        self._stalled = False  # so many that the app waits too
        self._read_timer: asyncio.TimerHandle | None = None
        self._write_timer: asyncio.TimerHandle | None = None
        transport.set_write_buffer_limits(high=0)
        tune(transport.get_extra_info("socket"), edge.limits)
        edge.places.admit(self.place)
        if self.place.refused:
            edge.noticed()

    # --- what uvicorn uses ---

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return self._transport.get_extra_info(name, default)

    def set_protocol(self, protocol: asyncio.BaseProtocol) -> None:
        self._transport.set_protocol(protocol)

    def get_protocol(self) -> asyncio.BaseProtocol:
        return self._transport.get_protocol()

    def is_closing(self) -> bool:
        return self._closing or self._transport.is_closing()

    def is_reading(self) -> bool:
        return self._transport.is_reading()

    def pause_reading(self) -> None:
        self._transport.pause_reading()

    def resume_reading(self) -> None:
        self._transport.resume_reading()

    def get_write_buffer_size(self) -> int:
        return self._transport.get_write_buffer_size()

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self.is_closing():  # asyncio's transport too: written to once it is lost, it logs a line each time
            return
        self._transport.write(data)
        waiting = self._transport.get_write_buffer_size()
        if self.handed_over and waiting > self._edge.limits.ws_buffer_max:
            self.cut("buffer_cut")  # pongs above all: uvicorn writes one for each ping, and waits for no reader
            return
        if waiting > self._edge.limits.write_high and not self._stalled:
            self._stalled = True
            self._protocol.stall()
        if waiting:
            self._pause(waiting)

    def holds(self, rest: int) -> None:
        """The app keeps rest bytes of an answer on its way."""
        self._edge.places.holds(self.place, rest)

    async def read_up(self) -> bool:
        """Waits until the answer before has been read, all but what no app waits for; False when the connection has ended
        meanwhile. A client asks again once it has read all, so an honest one never waits."""
        if not self._stalled:
            return True
        protocol = cast(CappedHttp, self._protocol)
        protocol.flow.pause_reading()  # until the app asks for its body: what has come of it counts meanwhile
        self.holds(len(protocol.cycle.body))
        try:
            await protocol.flow.drain()
        finally:
            self.holds(0)
        return not protocol.cycle.disconnected  # uvicorn's own word, without which it takes the return for a fault

    def close(self) -> None:
        """No more is written; what waits still leaves, within PAUSED_S. While the peer may still be sending, our side
        ends and what arrives is read and dropped for up to BODY_S, so that it can read the answer. A live socket whose
        reader has already made the app wait is cut at once: the hub waited for it as long as it does."""
        if self._closing:
            return
        if self.handed_over and self._stalled:
            self.cut("closing_cut")
            return
        self._closing = self.deaf = True
        self._edge.places.closing(self.place)
        self.due(None, None)
        waiting = self._transport.get_write_buffer_size()
        if waiting:
            self._pause(waiting)
        if self.unread and not self.stopping:
            self.count("drained")
            self._edge.places.arriving(self.place)
            self._transport.resume_reading()
            if not waiting:
                self._end_our_side()
        else:
            self._transport.close()

    def abort(self) -> None:
        self.end()

    # --- the deadlines ---

    def due(self, seconds: float | None, reason: str | None) -> None:
        """The read deadline, in place of the one before; None ends it. Past it the connection is cut and counted under
        reason, or closed when reason is None."""
        if self._read_timer is not None:
            self._read_timer.cancel()
        self._read_timer = None if seconds is None else self._loop.call_later(seconds, self._overdue, reason)

    def _overdue(self, reason: str | None) -> None:
        self._read_timer = None
        if self._closing:
            self.end()  # read on for BODY_S after an early answer: that is enough
        elif reason is None:
            self.close()
        else:
            self.cut(reason)

    def _pause(self, waiting: int) -> None:
        """Bytes wait for the reader: the pause that began first counts until all of them have left."""
        if not self._paused:
            self._paused = True
            self._write_timer = self._loop.call_later(self._edge.limits.paused_s, self._stuck)
        self._edge.places.paused(self.place, waiting)

    def _stuck(self) -> None:
        self._write_timer = None
        self.cut("closing_cut" if self._closing else "paused_cut")

    def emptied(self) -> None:
        """All that waited has left (asyncio's resume_writing())."""
        if self._paused:
            self._paused = False
            if self._write_timer is not None:
                self._write_timer.cancel()
                self._write_timer = None
            self._edge.places.resumed(self.place)
        if self._stalled:
            self._stalled = False
            self._protocol.flow_on()
        if self._closing and not self.ended and not self._transport.is_closing():
            self._end_our_side()

    def _end_our_side(self) -> None:
        """The end of what we send, while we read on: the socket's own shutdown(), since write_eof() closes the whole
        transport on Windows."""
        try:
            self._transport.get_extra_info("socket").shutdown(socket.SHUT_WR)
        except OSError:  # the peer has gone. On Windows _Accepted says nothing of it: the next read does, or BODY_S
            self._loop.call_soon(self.end)  # not now: asyncio's own write step may be under way, and would end it again
            return
        self.due(self._edge.limits.body_s, None)

    # --- the end ---

    def count(self, reason: str) -> None:
        """One more under reason, a field of EdgeStats."""
        stats = self._edge.stats
        setattr(stats, reason, getattr(stats, reason) + 1)
        if reason in _NOTED:
            self._edge.noticed()

    def cut(self, reason: str) -> None:
        """Ended at once, and counted under reason."""
        if not self.ended:
            self.count(reason)
            self.end()

    def _taken(self, _reason: str) -> None:
        """The registry took the place, and has counted it."""
        self._edge.noticed()
        self.end()

    def end(self) -> None:
        """Ended at once: nothing that waits is sent. connection_lost() follows in the loop's next step."""
        if not self.ended:
            self.gone()
            if self._paused:
                drop_unsent(self._transport.get_extra_info("socket"))
            self._transport.abort()

    def gone(self) -> None:
        """The connection has ended: its place is free and nothing of it is left to run."""
        self.ended = self._closing = self.deaf = True
        self.due(None, None)
        if self._write_timer is not None:
            self._write_timer.cancel()
            self._write_timer = None
        self._edge.places.freed(self.place)

    # --- the upgrade ---

    def hand_over(self, protocol: CappedWebSockets) -> None:
        """A WebSocket handshake has arrived, for the app to accept: until it has, the connection is still one whose
        request is under way, with a head's deadline, and it can be taken."""
        self._protocol = protocol
        self.handed_over = True
        if self._stalled:  # by the answer before
            protocol.stall()
        self.due(self._edge.limits.head_s, "head_timeouts")

    def live(self) -> None:
        """The app has accepted: no read deadline of the edge's from now on (the hub has its own), and never taken."""
        self.due(None, None)
        self._edge.places.upgraded(self.place)

    def over(self) -> None:
        """The app has closed the live socket, and its page has BODY_S to answer. The hub counts it no more, so from now on
        it can be taken: a client that only opens sockets and never answers would fill the cap with them."""
        if self.is_closing():
            return
        self._edge.places.closing(self.place)
        self._edge.places.arriving(self.place)
        self.due(self._edge.limits.body_s, None)


class _Stop(Exception):
    """Raised in a parser's callback: not one byte more is parsed. What happens to the connection is already decided."""


class CappedHttp(HttpToolsProtocol):
    """uvicorn's HTTP protocol, with a deadline for whatever the client owes and no second request before the first
    answer's end.

    _settle() looks at where the request stands after each read and each answer, and moves the connection's deadline and
    its turn in the registry when that has changed."""

    wire: EdgeTransport

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        edge = cast("EdgeConfig", self.config).edge
        self.limits, self.places = edge.limits, edge.places
        self.wire = EdgeTransport(transport, self, edge, self.loop)
        super().connection_made(self.wire)
        if self.wire.place.refused:
            self.app = busy
        self._stand = "silent"
        self._heading = False   # a head has begun and is not whole
        self._whole = True      # no request is on its way
        self._upload = False
        self._began = False     # a head began in the bytes just parsed
        self._head_bytes = 0    # the parsed part of the head on its way
        self._body_bytes = 0    # the body found in the bytes just parsed
        self._quiet = 0         # bytes of a body on its way that held none of it, in a row
        self._head_by = self.loop.time() + self.limits.head_s
        self.wire.due(self.limits.head_s, "silent")

    def connection_lost(self, exc: Exception | None) -> None:
        self.wire.gone()
        super().connection_lost(exc)
        self._unset_keepalive_if_required()  # uvicorn leaves it running after an error

    def eof_received(self) -> None:
        """The client sends no more. asyncio closes the transport next: closed here first, its last bytes have their
        deadline too."""
        self.wire.unread = False
        self.wire.close()

    # --- what arrives ---

    def data_received(self, data: bytes) -> None:
        """Parsed in slices of at most HEAD_MAX, so that a head is given to the parser up to HEAD_MAX and no further."""
        at = 0
        while at < len(data) and not self.wire.deaf and not self.wire.handed_over:
            room = self.limits.head_max - self._head_bytes
            if room <= 0:
                self.wire.cut("heads_too_large")
                return
            piece = data[at:at + room]
            at += len(piece)
            self._began, self._body_bytes = False, 0
            super().data_received(piece)
            self._count(len(piece))
        if not self.wire.handed_over:
            self._settle()

    def _count(self, size: int) -> None:
        """size more bytes were parsed. A head on its way has a cap. So has a body on its way that brings no body: a
        trailer or a chunk extension whose line never ends makes no callback, and the parser keeps every byte of it."""
        if self._heading:
            self._head_bytes = size - self._body_bytes if self._began else self._head_bytes + size
            return
        self._head_bytes = 0
        self._quiet = 0 if self._whole or self._body_bytes else self._quiet + size
        if self._quiet > self.limits.head_max:
            self.wire.cut("trailers")

    def _in_flight(self) -> bool:
        return self.cycle is not None and not self.cycle.response_complete

    def _settle(self) -> None:
        """The deadline and the turn that go with where the request stands now (the plan's table "Where a connection
        stands")."""
        if self.wire.is_closing():
            return
        if self._stand == "silent" and self._whole and self.cycle is None:
            return  # nothing has begun
        stand = ("head" if self._heading else ("working" if self._whole else "upload" if self._upload else "body")
                 if self._in_flight() else "idle" if self._whole else "answered")
        if stand == self._stand:
            return
        self._stand = stand
        limits, wire = self.limits, self.wire
        if stand == "head":
            wire.due(self._head_by - self.loop.time(), "head_timeouts")
        elif stand in ("body", "answered"):
            wire.due(limits.body_s, "body_timeouts")
        elif stand == "upload":
            wire.due(limits.upload_body_s, "body_timeouts")
        elif stand == "idle":
            wire.due(limits.keepalive_s, None)
        else:
            wire.due(None, None)
        if stand in ("working", "upload"):
            self.places.working(wire.place)
        else:
            self.places.arriving(wire.place)

    # --- the parser's callbacks ---

    def on_message_begin(self) -> None:
        if self._in_flight():
            # uvicorn would queue it, and one read holds 14,000 of them. A 400 would be written before the first answer,
            # and be read as that answer: so the first one ends the connection instead (D-346).
            self.cycle.keep_alive = False
            self.wire.unread = self.wire.deaf = True
            self.wire.count("pipelined")
            raise _Stop
        if self.cycle is not None:
            self._head_by = self.loop.time() + self.limits.head_s
        self._heading = self._began = True
        self._whole = False
        self.wire.unread = True
        super().on_message_begin()

    def _unsupported_upgrade_warning(self) -> None:
        """An Upgrade that uvicorn does not know. The parser has left the request's body to the new protocol, and would
        take what comes for the next requests: so this answer is the connection's last, and what comes is dropped."""
        super()._unsupported_upgrade_warning()
        self.cycle.keep_alive = False
        self.wire.unread = self.wire.deaf = True

    def on_header(self, name: bytes, value: bytes) -> None:
        if not self._heading:
            self.wire.cut("trailers")
            raise _Stop
        super().on_header(name, value)

    def on_headers_complete(self) -> None:
        cast(Scope, self.scope)["extensions"] = {WIRE: self.wire}
        super().on_headers_complete()
        self._heading = False
        self._upload = "path" in self.scope and is_upload(cast(Scope, self.scope))  # an upgrade's scope has no path here

    def on_body(self, body: bytes) -> None:
        self._body_bytes += len(body)
        super().on_body(body)

    def on_message_complete(self) -> None:
        self._whole = True
        self.wire.unread = False
        super().on_message_complete()

    def send_400_response(self, msg: str) -> None:
        """uvicorn's answer to bytes that are no HTTP. Not after _Stop; and an app that reads the broken body gets its
        disconnect at once, since the edge reads on after an early answer and the connection's end comes later."""
        if self.wire.deaf:
            return
        if self._in_flight():
            self.cycle.disconnected = True
            self.cycle.message_event.set()
            if self.cycle.response_started:  # a second head in the middle of an answer helps no one
                self.wire.close()
                return
        super().send_400_response(msg)

    # --- what leaves ---

    def on_response_complete(self) -> None:
        super().on_response_complete()
        self._settle()

    def pause_writing(self) -> None:
        """asyncio's: bytes wait, which EdgeTransport.write() has seen already."""

    def resume_writing(self) -> None:
        self.wire.emptied()

    def stall(self) -> None:
        super().pause_writing()

    def flow_on(self) -> None:
        super().resume_writing()

    def timeout_keep_alive_handler(self) -> None:
        """uvicorn's own idle timer, beside the edge's. A request whose body still arrives after its answer is not idle:
        that has the edge's deadline."""
        if self._whole:
            super().timeout_keep_alive_handler()

    def shutdown(self) -> None:
        """The server stops. A connection that is only read on after its answer ends now: it would hold the stop up."""
        self.wire.stopping = True
        if self.wire.is_closing() and self.wire.unread:
            self.wire.end()
        else:
            super().shutdown()


class CappedWebSockets(WebSocketsSansIOProtocol):
    """uvicorn's WebSocket protocol on the same EdgeTransport as the HTTP connection it was, with a limit on what one page
    may send. The library parses all the frames of a read before anyone looks, 43,690 of them in 256 KiB, so it is given
    slices of WS_SLICE, and nothing more after the slice that passes a limit."""

    wire: EdgeTransport

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.wire = cast(EdgeTransport, transport)
        self.limits = cast("EdgeConfig", self.config).edge.limits
        self._second = self.loop.time()  # when the second that _frames counts began
        self._frames = 0
        self.wire.hand_over(self)
        if self.wire.place.refused:
            self.app = busy
        super().connection_made(transport)

    # --- what arrives ---

    def data_received(self, data: bytes) -> None:
        for at in range(0, len(data), self.limits.ws_slice):
            if self.wire.deaf:
                return
            if self.handshake_initiated and not self.handshake_complete:
                self.wire.cut("ws_floods")  # no browser sends before the answer, and no close code can be sent yet
                return
            super().data_received(data[at:at + self.limits.ws_slice])
            if self.conn.handshake_exc is not None and not self.handshake_initiated:
                # A handshake the library cannot read (too many headers, a line too long, a body): it has noted that, with
                # an answer for some, and uvicorn does not look. Nothing would ever answer or end the connection.
                self.transport.write(b"".join(self.conn.data_to_send()))
                self.transport.close()

    def handle_events(self) -> None:
        now = self.loop.time()
        if now - self._second >= 1:
            self._second, self._frames = now, 0
        self._frames += len(self.conn.events)
        if self._frames > self.limits.ws_frames_per_s:
            self.conn.events_received()
            self._flooded()
        else:
            super().handle_events()

    def handle_cont(self, event: Frame) -> None:
        if len(self.frames) >= self.limits.ws_waiting_max:
            self._flooded()
        if not self.wire.deaf:
            super().handle_cont(event)

    def send_receive_event_to_app(self) -> None:
        if self.queue.qsize() >= self.limits.ws_waiting_max:
            self._flooded()
        if not self.wire.deaf:  # the rest of a slice that passed a limit is dropped
            super().send_receive_event_to_app()

    def _flooded(self) -> None:
        """More than a page ever sends: closed with 1008, and the app is told at once, before what still waits for it. Read
        on, as after an early answer, or a page still sending would lose the code."""
        if self.wire.deaf:
            return
        while not self.queue.empty():
            self.queue.get_nowait()
        self.frames = []
        self.wire.count("ws_floods")
        self.queue.put_nowait({"type": "websocket.disconnect", "code": CloseCode.POLICY_VIOLATION, "reason": ""})
        self.conn.fail(CloseCode.POLICY_VIOLATION)
        self.transport.write(b"".join(self.conn.data_to_send()))
        self.wire.unread = True
        self.transport.close()

    # --- what leaves ---

    async def send(self, message: Any) -> None:
        await super().send(message)
        if message["type"] == "websocket.accept" and self.handshake_complete:
            self.wire.live()
        elif message["type"] == "websocket.close":
            self.wire.over()

    def connection_lost(self, exc: Exception | None) -> None:
        self.wire.gone()
        super().connection_lost(exc)

    def eof_received(self) -> None:
        self.wire.close()

    def pause_writing(self) -> None:
        """asyncio's: bytes wait, which EdgeTransport.write() has seen already."""

    def resume_writing(self) -> None:
        self.wire.emptied()

    def stall(self) -> None:
        super().pause_writing()

    def flow_on(self) -> None:
        super().resume_writing()

    def shutdown(self) -> None:
        """The server stops. A socket that is closing already is left to it, or ended if it is only read on: uvicorn would
        send it a second close frame, which the library refuses with an exception that ends the stop half done."""
        self.wire.stopping = True
        if not self.wire.is_closing():
            super().shutdown()
        elif self.wire.unread:
            self.wire.end()


class _Accepted(socket.socket):
    """An accepted connection's socket whose shutdown() never raises. asyncio calls it just before the close, and an error
    there, which Windows documents for a connection that its client has reset, would skip the close: the socket would stay
    open, and its server wait for it at the stop."""

    def shutdown(self, how: int, /) -> None:
        with contextlib.suppress(OSError):
            super().shutdown(how)


if sys.platform == "win32":
    class AcceptLoop(asyncio.ProactorEventLoop):
        """The Proactor loop with an accept loop of its own. asyncio's has two faults here: at the first accept that fails,
        which any client causes by a reset before its turn, it closes the listening socket for good; and it takes one
        connection a turn, so that 200 waiting ones fill Windows' queue. This one has `accepts` of them waiting at a time,
        and each goes on whatever happens to a connection."""

        def __init__(self, edge: Edge) -> None:
            super().__init__()
            self._edge = edge

        def _start_serving(self, protocol_factory: Callable[[], asyncio.BaseProtocol], sock: socket.socket,
                           sslcontext: Any = None, server: Any = None, *args: Any, **kwargs: Any) -> None:
            if sslcontext is not None:  # HTTPS: asyncio's own loop, with both faults (a note for X-5, D-348)
                cast(Any, super())._start_serving(protocol_factory, sock, sslcontext, server, *args, **kwargs)
                return
            cast(Any, self)._accept_futures[sock.fileno()] = _Accepts(
                [self.create_task(self._accepting(protocol_factory, sock, server))
                 for _ in range(self._edge.limits.accepts)])

        async def _accepting(self, protocol_factory: Callable[[], asyncio.BaseProtocol], sock: socket.socket,
                             server: Any) -> None:
            loop = cast(Any, self)
            while True:
                wait = 0.0  # one connection for each turn of the loop, or a flood of them would be all that it does
                try:
                    accepted = loop._proactor.accept(sock)
                except OSError as exc:
                    if not isinstance(exc, ConnectionError):  # a reset is one client's, and must not cost the others
                        wait = ACCEPT_AGAIN_S
                    self._failed()
                else:
                    try:
                        taken, address = await accepted
                        conn = _Accepted(taken.family, taken.type, taken.proto, fileno=taken.detach())
                        try:
                            conn.setblocking(False)
                            loop._make_socket_transport(conn, protocol_factory(), extra={"peername": address},
                                                        server=server)
                        except BaseException:
                            conn.close()
                            raise
                    except OSError:
                        self._failed()
                    except Exception as exc:  # noqa: BLE001 (logged; the next connection is served)
                        self.call_exception_handler({"message": "A connection could not be served", "exception": exc})
                await asyncio.sleep(wait)
                if sock.fileno() == -1:
                    return

        def _failed(self) -> None:
            self._edge.stats.accept_failures += 1
            self._edge.noticed()

        def call_exception_handler(self, context: dict[str, Any]) -> None:
            """Without asyncio's line for a failed accept, whose exception has been counted here: any client can cause it."""
            task = context.get("future")
            if isinstance(task, asyncio.Task) and isinstance(context.get("exception"), OSError) and (
                    getattr(task.get_coro(), "__name__", "") == "accept_coro"):
                return
            super().call_exception_handler(context)


class _Accepts:
    """The accepts that wait on one listening socket, where asyncio keeps the single future of its own: it only ever
    cancels that."""

    def __init__(self, tasks: list[asyncio.Task[None]]) -> None:
        self._tasks = tasks

    def cancel(self) -> None:
        for task in self._tasks:
            task.cancel()


class EdgeConfig(uvicorn.Config):
    """uvicorn's configuration with the edge that its connections share, which the app finds at app.state.edge."""

    def __init__(self, app: ASGIApp | Callable[..., Any], *, edge: Edge, **options: Any) -> None:
        super().__init__(app, http=CappedHttp, ws=CappedWebSockets, **options)
        self.edge = edge

    def get_loop_factory(self) -> Callable[[], asyncio.AbstractEventLoop] | None:
        if sys.platform == "win32":
            return lambda: AcceptLoop(self.edge)
        return super().get_loop_factory()


def uvicorn_config(app: ASGIApp, *, host: str, port: int, limits: Limits = LIMITS) -> EdgeConfig:
    """Section 19's options. No proxy stands in front (C-1's guidance 1), so forwarded headers are never trusted: the
    TCP peer is the address that the edge, the login throttle and the hub count by. No compression of WebSocket frames
    (D-237), no access log (a request is logged by the app when it matters), no Server header. log_config None leaves
    logging to app.common.logging.configure(), which the lifespan's startup calls; lifespan "on" makes a failed startup
    stop the server, with exit code 3, before the port is bound.

    The event loop is the standard library's on every OS, never uvloop, which uvicorn[standard] installs on Linux: the
    tests run Windows' Proactor loop and the lab PC Linux's selector loop, whose transports C-4 checks on Linux.

    app.state.edge is set, for an app that has a state: C-1c's watchdog reads its counts there."""
    edge = Edge(limits)
    if (state := getattr(app, "state", None)) is not None:
        state.edge = edge
    return EdgeConfig(InPieces(app, limits.piece), edge=edge, host=host, port=port, loop=LOOP, lifespan="on",
                      log_config=None, access_log=False, server_header=False, proxy_headers=False,
                      ws_max_size=WS_MAX_SIZE, ws_per_message_deflate=False, ws_ping_interval=WS_PING_S,
                      ws_ping_timeout=WS_PING_TIMEOUT_S, timeout_keep_alive=limits.keepalive_s,
                      timeout_graceful_shutdown=GRACEFUL_S)
