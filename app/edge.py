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
- Its reader must take a piece of what waits for it within PAUSED_S.
- An early answer, a refusal above all, reaches a client that is still sending: the answer, the end of our side, then
  what still arrives is read and dropped for up to BODY_S. An instant close would reset the connection, and the client
  would lose the answer with it.

What relies on uvicorn's internals is listed in docs/plans/C-1a.md, question 5, with the tests that hold it.
"""
from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, Final, cast

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
from uvicorn.protocols.utils import get_remote_addr
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from app.common.logging import log
from app.connections import Connections, Limits, Place
from app.e4_monitoring.api import NO_STORE, SECURITY_HEADERS, UPLOADS_BUSY, UPLOADS_RETRY_AFTER_S
from app.e4_monitoring.auth import address_key
from app.e4_monitoring.uploads import is_upload

LOOP: Final = "asyncio"            # the standard library's ("auto" picks uvloop on Linux): a proposal, C-1b's review
WS_MAX_SIZE: Final = 8192          # a frame past 8 KiB closes the socket before the hub's 4 KiB check (D-237)
WS_PING_S: Final = 20.0            # uvicorn pings each socket every 20 s and drops it without a pong in 20 s more
WS_PING_TIMEOUT_S: Final = 20.0
GRACEFUL_S: Final = 10             # requests still running at a stop get 10 s, then the lifespan's shutdown runs
LIMITS: Final = Limits()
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


class EdgeTransport(asyncio.Transport):
    """A connection's transport as its protocol sees it. Everything passes through; on the way it keeps the place in the
    registry, one read deadline (due()) and one write deadline (a pause without a piece read, PAUSED_S), and it decides
    how the connection ends: close() lets what waits leave, cut() and end() do not.

    asyncio's own limits are set to 0, so it says when the buffer is empty; what counts as a pause is decided at each
    write, past WRITE_HIGH."""

    def __init__(self, transport: asyncio.Transport, protocol: CappedHttp, edge: Edge,
                 loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self._transport = transport
        self._protocol: CappedHttp | CappedWebSockets = protocol
        self._edge = edge
        self._loop = loop
        peer = get_remote_addr(transport)
        self.place = Place(address_key(peer[0]) if peer is not None else "", self._taken)
        self.unread = False    # the peer may still be sending what the app will not read
        self.deaf = False      # what arrives is dropped
        self.stopping = False  # the server stops: no connection is read on after its answer
        self.ended = False     # cut, or lost
        self._closing = False
        self._paused = False
        self._read_timer: asyncio.TimerHandle | None = None
        self._write_timer: asyncio.TimerHandle | None = None
        transport.set_write_buffer_limits(high=0)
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
        if self._closing:
            return
        self._transport.write(data)
        waiting = self._transport.get_write_buffer_size()
        if waiting > self._edge.limits.write_high:
            if not self._paused:
                self._protocol.stall()
            self._pause(waiting)

    def close(self) -> None:
        """No more is written; what waits still leaves, within PAUSED_S. While the peer may still be sending, our side
        ends and what arrives is read and dropped for up to BODY_S, so that it can read the answer."""
        if self._closing:
            return
        self._closing = self.deaf = True
        self.due(None, None)
        waiting = self._transport.get_write_buffer_size()
        if waiting:
            self._pause(waiting)
        if self.unread and not self.stopping:
            self._edge.stats.drained += 1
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
            self._protocol.flow_on()
        if self._closing and not self.ended and not self._transport.is_closing():
            self._end_our_side()

    def _end_our_side(self) -> None:
        """The end of what we send, while we read on: the socket's own shutdown(), since write_eof() closes the whole
        transport on Windows."""
        try:
            self._transport.get_extra_info("socket").shutdown(socket.SHUT_WR)
        except OSError:  # the peer has gone
            self.end()
            return
        self.due(self._edge.limits.body_s, None)

    # --- the end ---

    def cut(self, reason: str) -> None:
        """Ended at once, and counted under reason (a field of EdgeStats)."""
        if not self.ended:
            stats = self._edge.stats
            setattr(stats, reason, getattr(stats, reason) + 1)
            if reason in _NOTED:
                self._edge.noticed()
            self.end()

    def _taken(self, _reason: str) -> None:
        """The registry took the place, and has counted it."""
        self._edge.noticed()
        self.end()

    def end(self) -> None:
        """Ended at once: nothing that waits is sent. connection_lost() follows in the loop's next step."""
        if not self.ended:
            self.gone()
            self._transport.abort()

    def gone(self) -> None:
        """The connection has ended: its place is free and nothing of it is left to run."""
        self.ended = self._closing = self.deaf = True
        self.due(None, None)
        if self._write_timer is not None:
            self._write_timer.cancel()
            self._write_timer = None
        self._edge.places.freed(self.place)

    def upgraded(self, protocol: CappedWebSockets) -> None:
        """The connection is a live socket from now on: no read deadline of the edge's, and it is never taken."""
        self._protocol = protocol
        self.due(None, None)
        self._edge.places.upgraded(self.place)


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
        self.limits, self.places, self.stats = edge.limits, edge.places, edge.stats
        self._noticed = edge.noticed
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
        while at < len(data) and not self.wire.deaf and not self.wire.place.live:
            room = self.limits.head_max - self._head_bytes
            if room <= 0:
                self.wire.cut("heads_too_large")
                return
            piece = data[at:at + room]
            at += len(piece)
            self._began, self._body_bytes = False, 0
            super().data_received(piece)
            self._count(len(piece))
        if not self.wire.place.live:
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
            self.stats.pipelined += 1
            self._noticed()
            raise _Stop
        if self.cycle is not None:
            self._head_by = self.loop.time() + self.limits.head_s
        self._heading = self._began = True
        self._whole = False
        self.wire.unread = True
        super().on_message_begin()

    def on_header(self, name: bytes, value: bytes) -> None:
        if not self._heading:
            self.wire.cut("trailers")
            raise _Stop
        super().on_header(name, value)

    def on_headers_complete(self) -> None:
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
    """uvicorn's WebSocket protocol on the same EdgeTransport as the HTTP connection it was."""

    wire: EdgeTransport

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.wire = cast(EdgeTransport, transport)
        self.wire.upgraded(self)
        if self.wire.place.refused:
            self.app = busy
        super().connection_made(transport)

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


class EdgeConfig(uvicorn.Config):
    """uvicorn's configuration with the edge that its connections share."""

    def __init__(self, app: ASGIApp | Callable[..., Any], *, edge: Edge, **options: Any) -> None:
        super().__init__(app, http=CappedHttp, ws=CappedWebSockets, **options)
        self.edge = edge


def uvicorn_config(app: ASGIApp, *, host: str, port: int, limits: Limits = LIMITS) -> EdgeConfig:
    """Section 19's options. No proxy stands in front (C-1's guidance 1), so forwarded headers are never trusted: the
    TCP peer is the address that the edge, the login throttle and the hub count by. No compression of WebSocket frames
    (D-237), no access log (a request is logged by the app when it matters), no Server header. log_config None leaves
    logging to app.common.logging.configure(), which the lifespan's startup calls; lifespan "on" makes a failed startup
    stop the server, with exit code 3, before the port is bound.

    The event loop is the standard library's on every OS, never uvloop, which uvicorn[standard] installs on Linux: the
    tests run Windows' Proactor loop and the lab PC Linux's selector loop, whose transports C-4 checks on Linux."""
    return EdgeConfig(app, edge=Edge(limits), host=host, port=port, loop=LOOP, lifespan="on", log_config=None,
                      access_log=False, server_header=False, proxy_headers=False, ws_max_size=WS_MAX_SIZE,
                      ws_per_message_deflate=False, ws_ping_interval=WS_PING_S, ws_ping_timeout=WS_PING_TIMEOUT_S,
                      timeout_keep_alive=limits.keepalive_s, timeout_graceful_shutdown=GRACEFUL_S)
