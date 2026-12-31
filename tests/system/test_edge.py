"""The edge under the real uvicorn (slice C-1a, docs/plans/C-1a.md, tasks 2 to 5): a small ASGI app without a database, raw
sockets for clients, and limits short enough to wait for. The numbers in the docstrings are the plan's test numbers.
tests/system/test_edge_storm.py runs the whole server at the shipped numbers.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import re
import socket
import struct
import sys
import threading
import time
import tracemalloc
from collections import Counter, deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any, TypeVar, cast

import httptools
import pytest
import uvicorn
from starlette.types import Message, Receive, Scope, Send

from app.connections import EdgeStats, Limits, Place
from app.edge import PYTHON_ON_WINDOWS, CappedHttp, CappedWebSockets, Edge, EdgeTransport, uvicorn_config
from tests.helpers import ROOT
from tests.system.support import HOST, Peer, handshake, wait_for

T = TypeVar("T")
OTHER_HOST = "127.0.0.2"  # a second address of this machine: the edge counts it apart
GET = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
KIB, MIB = 1024, 1024 * 1024


# --- the app, the server and a client ----------------------------------------------------------------------------------

@dataclass
class App:
    """What stands behind the edge: each path answers in its own way, and the app writes down what reached it."""
    loop: asyncio.AbstractEventLoop | None = None
    release: threading.Event = field(default_factory=threading.Event)  # ends /held and the held sockets
    paths: list[str] = field(default_factory=list)
    scopes: list[Scope] = field(default_factory=list)
    cut_off: threading.Event = field(default_factory=threading.Event)  # a body ended by a disconnect
    messages: list[Message] = field(default_factory=list)
    closed: threading.Event = field(default_factory=threading.Event)  # a socket's disconnect reached the app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            self.loop = asyncio.get_running_loop()
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        self.paths.append(scope["path"])
        self.scopes.append(scope)
        if scope["type"] == "websocket":
            await self._socket(scope, receive, send)
        else:
            await self._answer(scope, receive, send)

    async def _socket(self, scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        if scope["path"] == "/ws/late":
            await asyncio.to_thread(self.release.wait)
        await send({"type": "websocket.accept"})
        if scope["path"] == "/ws/held":
            await asyncio.to_thread(self.release.wait)
        elif scope["path"] == "/ws/bye":
            await send({"type": "websocket.send", "text": "x" * 8 * KIB})
            await send({"type": "websocket.close", "code": 4401})
        elif scope["path"] == "/ws/burst":  # more than the socket's cap, to a page that may not read
            for _ in range(8):
                await send({"type": "websocket.send", "bytes": big(64 * KIB)})
        elif scope["path"] == "/ws/slow":  # as the hub ends a page that does not read: it waits a little, then leaves
            with contextlib.suppress(TimeoutError):
                while True:
                    await asyncio.wait_for(send({"type": "websocket.send", "bytes": big(64 * KIB)}), 0.3)
            return
        while (message := await receive())["type"] != "websocket.disconnect":
            self.messages.append(message)
        self.messages.append(message)
        self.closed.set()

    async def _answer(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope["path"]
        if path == "/early":
            await answer(send, b"too large", 413, close=True)
        elif path == "/early-open":
            await answer(send, b"no need for the rest")
        elif path == "/held":
            await asyncio.to_thread(self.release.wait)
            await answer(send, b"held")
        elif path.startswith("/size/"):
            await answer(send, big(int(path.removeprefix("/size/"))))
        elif path.startswith("/file/"):
            await self._file(send, int(path.removeprefix("/file/")))
        elif path == "/chunked":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for size in (3, 0, 200 * KIB, 1):
                await send({"type": "http.response.body", "body": big(size), "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        elif path == "/unchanged":
            await send({"type": "http.response.start", "status": 304, "headers": [(b"etag", b"1")]})
            await asyncio.sleep(0.02)
            await send({"type": "http.response.body", "body": b""})
        else:
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    self.cut_off.set()
                    return
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            await answer(send, b"%d" % size)


    async def _file(self, send: Send, size: int) -> None:
        """A file as Starlette sends one: chunks of 64 KiB until one is shorter, so a file of just 64 KiB ends with an
        empty message, and each chunk is read by a thread, during which the loop goes on."""
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"%d" % size)]})
        chunk = b"-" * (64 * KIB)
        while len(chunk) == 64 * KIB:
            await asyncio.sleep(0.002)
            chunk, size = big(min(size, 64 * KIB)), size - min(size, 64 * KIB)
            await send({"type": "http.response.body", "body": chunk, "more_body": len(chunk) == 64 * KIB})


@functools.cache
def big(size: int) -> bytes:
    """A body of size bytes in which each KiB differs from the next, the same object for every request."""
    return b"".join(b"%-1024d" % k for k in range(size // KIB + 1))[:size]


async def answer(send: Send, body: bytes, status: int = 200, *, close: bool = False) -> None:
    headers = [(b"content-length", b"%d" % len(body)), *([(b"connection", b"close")] if close else [])]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class Edged:
    """The app under uvicorn_config() with these limits, on a loopback port."""

    def __init__(self, limits: Limits, complaints: list[str] | None = None) -> None:
        self.app = App()
        self.complaints = [] if complaints is None else complaints  # what asyncio has logged
        self.config = uvicorn_config(self.app, host=HOST, port=0, limits=limits)
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, name="uvicorn", daemon=True)
        self.thread.start()
        wait_for(lambda: self.server.started or not self.thread.is_alive(), 30, "the server's startup")
        assert self.server.started
        self.port: int = self.server.servers[0].sockets[0].getsockname()[1]

    @property
    def stats(self) -> EdgeStats:
        return self.config.edge.stats

    def on_loop(self, call: Callable[[], T]) -> T:
        """call's result, run on the event loop's thread in one step."""
        done: Future[T] = Future()

        def run() -> None:
            try:
                done.set_result(call())
            except BaseException as exc:  # noqa: BLE001 (handed to the test)
                done.set_exception(exc)

        assert self.app.loop is not None
        self.app.loop.call_soon_threadsafe(run)
        return done.result(30)

    def protocol(self) -> CappedHttp:
        """The protocol of the only connection."""
        wait_for(lambda: len(self.server.server_state.connections) == 1, 10, "the connection")
        return cast(CappedHttp, next(iter(self.server.server_state.connections)))

    def stop(self) -> float:
        """The server's stop, and how long it took."""
        self.app.release.set()
        begun = time.monotonic()
        self.server.should_exit = True
        self.thread.join(30)
        assert not self.thread.is_alive(), "the server did not stop"
        return time.monotonic() - begun


def left(edged: Edged) -> list[Place]:
    """Every place still in one of the registry's orders."""
    places = edged.config.edge.places
    return [*places._line._all, *places._paused, *places._refused]


class Complaints(logging.Handler):
    """What asyncio logs: an exception in a callback above all."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@contextmanager
def serving(**limits: float) -> Iterator[Edged]:
    """The edge with these limits until the block ends. After the stop nothing of any connection is left, and no callback
    has failed: a test that makes one fail clears edged.complaints."""
    complaints = Complaints()
    logging.getLogger("asyncio").addHandler(complaints)
    try:
        edged = Edged(Limits(**cast(Any, limits)), complaints.lines)
        try:
            yield edged
        finally:
            edged.stop()
    finally:
        logging.getLogger("asyncio").removeHandler(complaints)
    assert (edged.stats.open, edged.stats.held) == (0, 0)
    assert left(edged) == []
    assert complaints.lines == []


def post(path: str, length: int, body: bytes = b"") -> bytes:
    return b"POST %s HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s" % (path.encode(), length, body)


def trickle(peer: Peer, data: bytes, every: float, seconds: float) -> float:
    """data one byte at a time until the server ends the connection: how long that took from the first byte."""
    begun = time.monotonic()
    peer.sock.settimeout(every)
    for k in range(int(seconds / every)):
        with contextlib.suppress(TimeoutError):
            try:
                peer.send(data[k:k + 1] or b"x")
                if peer.sock.recv(1) == b"":
                    return time.monotonic() - begun
            except ConnectionError:
                return time.monotonic() - begun
    raise AssertionError(f"not cut in {seconds} s")


# --- deadlines (tests 1 to 4, 6, 21, 22) ----------------------------------------------------------------------------------

def test_a_silent_connection_is_cut_at_its_deadline_without_a_warning(caplog: pytest.LogCaptureFixture):
    """1 and 22. Catches a connection that sends nothing held for ever, and a WARNING for it: browsers open spare
    connections and never use them."""
    with serving(head_s=0.6) as edged, caplog.at_level(logging.WARNING):
        begun = time.monotonic()
        with Peer(edged) as spare:
            assert spare.ended()
        assert 0.5 < time.monotonic() - begun < 5
        assert (edged.stats.silent, edged.stats.head_timeouts) == (1, 0)
        assert caplog.records == []


def test_a_trickled_head_is_cut_at_the_deadline_of_its_open():
    """2. Catches a head deadline ended, or begun again, by a byte: one byte now and then would hold a connection."""
    with serving(head_s=0.8) as edged, Peer(edged) as peer:
        assert trickle(peer, GET, 0.1, 6) < 3
        assert (edged.stats.head_timeouts, edged.stats.silent) == (1, 0)
        assert edged.app.paths == []


def test_a_trickled_second_head_is_cut_too():
    """3. Catches the deadline armed once a connection: the next request on a kept-alive one had none."""
    with serving(head_s=0.8, keepalive_s=20) as edged, Peer(edged) as peer:
        assert peer.send(GET).reply()[0] == 200
        assert trickle(peer, GET, 0.1, 6) < 3
        assert edged.stats.head_timeouts == 1
        assert edged.app.paths == ["/ok"]


def test_a_slow_answer_is_not_cut():
    """4. Catches a deadline left running while the app works: a request may wait for a lock or a login's turn."""
    with serving(head_s=0.3, body_s=0.3, keepalive_s=0.3) as edged, Peer(edged) as peer:
        peer.send(b"GET /held HTTP/1.1\r\nHost: x\r\n\r\n")
        wait_for(lambda: edged.app.paths == ["/held"], 10, "the request")
        assert not edged.app.release.wait(1.2)  # four deadlines long
        edged.app.release.set()
        assert peer.reply()[2] == b"held"


def test_a_trickled_json_body_is_cut_and_an_upload_gets_longer():
    """6. Catches a body without a deadline, and an upload held to a JSON body's."""
    with serving(body_s=0.6, upload_body_s=2.0) as edged:
        with Peer(edged) as login:
            login.send(post("/api/auth/login", 1000, b"{"))
            assert trickle(login, b"", 0.1, 6) < 1.8
        with Peer(edged) as upload:
            upload.send(post("/api/jobs", 1000, b"-"))
            assert 1.8 < trickle(upload, b"", 0.1, 8) < 6
        assert edged.stats.body_timeouts == 2


def test_an_answered_uploads_body_gets_no_longer_than_a_json_body(monkeypatch: pytest.MonkeyPatch):
    """6. Catches a refused upload that holds its place for the upload's long bound (change j)."""
    real = App._answer

    async def refuse(self: App, scope: Scope, receive: Receive, send: Send) -> None:
        await (answer(send, b"no login", 401) if scope["path"] == "/api/jobs" else real(self, scope, receive, send))

    monkeypatch.setattr(App, "_answer", refuse)
    with serving(body_s=0.6, upload_body_s=30, keepalive_s=20) as edged, Peer(edged) as peer:
        assert peer.send(post("/api/jobs", 1000)).reply()[0] == 401
        assert trickle(peer, b"", 0.1, 8) < 3
        assert edged.stats.body_timeouts == 1


def test_a_body_that_ends_after_its_answer_leaves_a_deadline():
    """21. Catches a connection with no deadline at all: uvicorn's timer is armed once, at the answer, and the rest of
    the body turns it off (change i)."""
    with serving(keepalive_s=0.6, body_s=20) as edged, Peer(edged) as peer:
        assert peer.send(post("/early-open", 10)).reply()[0] == 200
        begun = time.monotonic()
        peer.send(b"0123456789")
        assert peer.ended()
        assert time.monotonic() - begun < 4


def test_an_idle_connection_closes_and_stray_line_ends_keep_none_open():
    """Catches uvicorn's idle timer turned off by bytes that begin no request."""
    with serving(keepalive_s=0.6, head_s=20) as edged, Peer(edged) as peer:
        assert peer.send(GET).reply()[0] == 200
        assert trickle(peer, b"\r\n" * 100, 0.1, 8) < 3
        assert edged.stats.head_timeouts == 0


# --- what the parser is given (tests 5, 18, 20) ----------------------------------------------------------------------------

@pytest.fixture
def fed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The bytes given to each connection's HTTP parser."""
    counts: list[int] = []
    real = httptools.HttpRequestParser

    class Counting:
        def __init__(self, protocol: object) -> None:
            self._parser = real(protocol)
            self._k = len(counts)
            counts.append(0)

        def feed_data(self, data: bytes) -> None:
            counts[self._k] += len(data)
            self._parser.feed_data(data)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._parser, name)

    monkeypatch.setattr(httptools, "HttpRequestParser", Counting)
    return counts


def test_a_head_past_its_cap_is_cut_before_more_of_it_is_parsed(fed: list[int]):
    """5. Catches a head given to the parser whole, which keeps every byte of it."""
    with serving(head_max=16 * KIB) as edged, Peer(edged) as peer:
        with contextlib.suppress(ConnectionError):
            peer.send(b"GET /ok HTTP/1.1\r\nX: " + b"a" * MIB)
        assert peer.ended()
        assert edged.stats.heads_too_large == 1
        assert fed == [16 * KIB]
        assert edged.app.paths == []


def test_a_head_of_just_its_cap_is_served(fed: list[int]):
    """Catches a cap one byte short, and a second request's head counted together with the first's."""
    head = b"GET /ok HTTP/1.1\r\nX: " + b"a" * (2 * KIB - 25) + b"\r\n\r\n"
    assert len(head) == 2 * KIB
    with serving(head_max=2 * KIB) as edged, Peer(edged) as peer:
        for _ in range(3):
            assert peer.send(head).reply()[0] == 200
        assert edged.stats.heads_too_large == 0
        assert fed == [6 * KIB]


def test_one_read_of_many_requests_begins_two_and_queues_none(monkeypatch: pytest.MonkeyPatch):
    """18. Catches a pipelined request served or queued (14,563 in one read of 256 KiB before), and a refusal written
    where the client takes it for its first answer: that one comes whole, then the end."""
    begun: list[None] = []
    real = CappedHttp.on_message_begin

    def counted(self: CappedHttp) -> None:
        begun.append(None)
        real(self)

    monkeypatch.setattr(CappedHttp, "on_message_begin", counted)
    with serving() as edged, Peer(edged) as peer:
        protocol = edged.protocol()
        many = GET * (256 * KIB // len(GET))

        def one_read() -> int:
            protocol.data_received(many)
            return len(protocol.pipeline)

        assert edged.on_loop(one_read) == 0
        status, headers, body = peer.reply()
        assert (status, body, headers["connection"]) == (200, b"0", "close")
        assert peer.rest() == b""
        assert len(begun) == 2
        assert edged.app.paths == ["/ok"]
        assert edged.stats.pipelined == 1


def test_a_second_request_after_the_first_answer_is_served():
    """Catches a kept-alive connection closed after one answer: a browser sends its requests one after the other."""
    with serving() as edged, Peer(edged) as peer:
        for _ in range(50):
            assert peer.send(GET).reply()[0] == 200
        assert (edged.stats.pipelined, edged.stats.admitted) == (0, 1)


CHUNKED = b"POST /echo HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n"


def test_the_body_after_an_unknown_upgrade_is_never_taken_for_a_request():
    """Catches a request hidden in a body: after an Upgrade the parser leaves the body to the new protocol, and uvicorn,
    which knows none, parsed what came next as requests (review 2, finding 5). The answer is the connection's last."""
    head = b"POST /ok HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: other\r\nContent-Length: 20000\r\n\r\n"
    for hidden_at in (16 * KIB, 16 * KIB + len(head)):  # just past the first slice given to the parser, and later
        with serving() as edged, Peer(edged) as peer:
            peer.send(head + b"x" * (hidden_at - len(head)))
            time.sleep(0.05)
            with contextlib.suppress(ConnectionError):
                peer.send(ask("/hidden"))
            status, headers, _ = peer.reply()
            assert (status, headers["connection"]) == (200, "close")
            assert peer.rest() == b""
            assert edged.app.paths == ["/ok"]


def test_trailers_are_refused_and_none_is_kept():
    """20. Catches the header pairs that a chunked body may carry after its end: 4 MiB of them were 838,849 pairs in
    memory, without a login and without a limit (check 5)."""
    with serving() as edged, Peer(edged) as peer:
        with contextlib.suppress(ConnectionError):
            peer.send(CHUNKED + b"A:\r\n" * MIB)
        assert peer.ended()
        assert edged.stats.trailers == 1
        assert [len(scope["headers"]) for scope in edged.app.scopes] == [2]
        assert edged.app.cut_off.wait(5)


@pytest.mark.parametrize("start", [CHUNKED + b"A: ", CHUNKED[:-len(b"5\r\nhello\r\n0\r\n")] + b"5;ext="],
                         ids=["trailer", "chunk extension"])
def test_one_endless_line_in_a_chunked_body_is_cut(fed: list[int], start: bytes):
    """Catches a trailer that never ends its line: the parser reports nothing and keeps every byte of it."""
    with serving(head_max=4 * KIB) as edged, Peer(edged) as peer:
        with contextlib.suppress(ConnectionError):
            peer.send(start + b"a" * 4 * MIB)
        assert peer.ended()
        assert edged.stats.trailers == 1
        assert fed[0] <= len(start) + 3 * 4 * KIB


def test_an_honest_chunked_body_arrives_whole_in_any_pieces():
    """Catches an honest chunked body cut by the two rules above."""
    body = b"".join(b"%x\r\n%s\r\n" % (n, b"b" * n) for n in (1, 700, 5000, 3)) + b"0\r\n\r\n"
    with serving(head_max=1 * KIB) as edged, Peer(edged) as peer:
        head = CHUNKED.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        assert peer.send(head + body).reply()[2] == b"5704"
        for k in range(0, len(head + body), 97):
            peer.send((head + body)[k:k + 97])
        assert peer.reply()[2] == b"5704"
        assert edged.stats.trailers == 0


def test_a_broken_body_ends_its_request_at_once():
    """Catches an app that waits for the rest of a body the parser has given up: the edge reads on after its answer,
    so the connection's end alone would free the upload's place only seconds later."""
    with serving(body_s=10) as edged, Peer(edged) as peer:
        peer.send(CHUNKED.partition(b"0\r\n")[0])
        wait_for(lambda: edged.app.paths == ["/echo"], 10, "the request")
        peer.send(b"no chunk size\r\n")
        assert edged.app.cut_off.wait(3)
        assert peer.reply()[0] == 400


# --- the caps (tests 7, 8, 25) --------------------------------------------------------------------------------------------

@contextmanager
def churning(edged: Edged, first: bytes, keep: int) -> Iterator[None]:
    """A client that opens connection after connection, sends first and then a byte now and then, and keeps the last
    `keep` of them open."""
    stop = threading.Event()

    def run() -> None:
        held: deque[Peer] = deque()
        while not stop.is_set():
            with contextlib.suppress(OSError):
                held.append(Peer(edged))
                held[-1].send(first)
                held[0].send(b"x")
            while len(held) > keep:
                held.popleft().sock.close()
        for peer in held:
            peer.sock.close()

    attacker = threading.Thread(target=run, name="attacker", daemon=True)
    attacker.start()
    try:
        yield
    finally:
        stop.set()
        attacker.join(20)
        assert not attacker.is_alive()


@pytest.mark.parametrize("first", [b"", post("/api/auth/login", 1000, b"{")], ids=["idle", "trickled login"])
def test_a_client_that_fills_the_address_cap_keeps_no_one_out(first: bytes):
    """7. Catches a cap that refuses, or that takes the newest: one PC behind the lab's address would lock out the
    rest. All of the second client's requests are answered."""
    with serving(connections_an_address=150, connections_max=1000) as edged, churning(edged, first, 200):
        wait_for(lambda: edged.stats.taken > 50, 20, "the attack to fill the cap")
        for _ in range(100):
            with Peer(edged) as student:
                assert student.send(GET).reply()[0] == 200
        assert edged.stats.refused == 0
        assert edged.stats.open_max <= 150


def test_at_the_total_cap_only_what_can_be_taken_is():
    """8. Catches a request being handled, an upload's body or a live socket cut to make room, and a refusal while an
    idle connection of another address could go."""
    with serving(connections_an_address=4, connections_max=4) as edged:
        with Peer(edged) as busy, Peer(edged) as upload, Peer(edged) as live, Peer(edged) as idle:
            busy.send(b"GET /held HTTP/1.1\r\nHost: x\r\n\r\n")
            upload.send(post("/api/jobs", 10, b"01234"))
            live.upgrade()
            assert idle.send(GET).reply()[0] == 200
            wait_for(lambda: len(edged.app.paths) == 4, 10, "every request")
            with Peer(edged, OTHER_HOST) as newcomer:
                assert newcomer.send(GET).reply()[0] == 200
                assert idle.ended()
                newcomer.send(b"GET /held HTTP/1.1\r\nHost: x\r\n\r\n")
                wait_for(lambda: edged.app.paths.count("/held") == 2, 10, "the newcomer's request")
                with Peer(edged) as refused:
                    assert refused.send(GET).reply()[0] == 503
                assert (edged.stats.taken, edged.stats.refused) == (1, 1)
                edged.app.release.set()
                assert busy.reply()[2] == newcomer.reply()[2] == b"held"
                assert upload.send(b"56789").reply()[2] == b"10"


@pytest.mark.parametrize("body", [b"", b"b" * 300], ids=["get", "post"])
def test_a_refusal_reaches_the_client(body: bytes):
    """25. Catches a 503 written before the request has been read (lost 47 times of 72, check 6): the head is read
    first, and the answer says when to try again, with the usual headers."""
    with serving(connections_an_address=1) as edged, Peer(edged) as busy:
        busy.send(b"GET /held HTTP/1.1\r\nHost: x\r\n\r\n")
        wait_for(lambda: edged.app.paths == ["/held"], 10, "the request")
        for _ in range(20):
            with Peer(edged) as student:
                student.send(post("/api/jobs", 300) if body else GET)
                if body:
                    student.send(body)
                status, headers, text = student.reply()
                assert (status, headers["retry-after"], headers["connection"]) == (503, "1", "close")
                assert json.loads(text) == {"error": "the server is busy: try again"}
                assert headers["x-content-type-options"] == "nosniff"
                assert headers["cache-control"] == "no-store"
                assert student.rest() == b""
        assert edged.stats.refused == 20
        assert edged.app.paths == ["/held"]


def test_a_refused_live_connection_gets_no_handshake():
    """Catches a refused connection whose upgrade reaches the app: the page sees a refused handshake and tries again."""
    with serving(connections_an_address=1) as edged, Peer(edged) as busy:
        busy.send(b"GET /held HTTP/1.1\r\nHost: x\r\n\r\n")
        wait_for(lambda: edged.app.paths == ["/held"], 10, "the request")
        with Peer(edged) as page, pytest.raises(AssertionError, match="403"):
            page.upgrade()
        assert edged.app.paths == ["/held"]


@pytest.mark.parametrize("request_bytes", [
    handshake(more=b"X: 1\r\n" * 140), handshake("/" + "a" * 9000), handshake(more=b"X: " + b"a" * 9000 + b"\r\n"),
    handshake(more=b"Content-Length: 5\r\n", body=b"hello"),
    handshake(more=b"Transfer-Encoding: chunked\r\n", body=b"0\r\n\r\n"),
], ids=["140 headers", "a long address", "a long header", "a body", "a chunked body"])
def test_a_handshake_the_library_cannot_read_ends_its_connection(request_bytes: bytes):
    """Catches a connection with no deadline that is never taken, without a login (the security review of step 2): the
    WebSocket library notes such a handshake as failed, uvicorn looks for no failure there, and nobody answers."""
    with serving(head_s=20) as edged, Peer(edged) as peer:
        peer.send(request_bytes)
        with contextlib.suppress(ConnectionError):
            assert b" 101 " not in peer.rest()
        wait_for(lambda: edged.stats.open == 0, 5, "the place to be freed")
        assert edged.app.paths == []


def test_a_handshake_the_app_does_not_answer_is_cut():
    """Catches a connection counted as a live socket before it is one: until the app has accepted it, it has the head's
    deadline and can be taken."""
    with serving(head_s=0.5, connections_an_address=1) as edged:
        with Peer(edged) as waiting:
            waiting.send(handshake("/ws/late"))
            assert waiting.ended()
            assert edged.stats.head_timeouts == 1
        with Peer(edged) as waiting:
            waiting.send(handshake("/ws/late"))
            wait_for(lambda: edged.app.paths == ["/ws/late"] * 2, 5, "the handshake")
            with Peer(edged) as newcomer:
                assert newcomer.send(GET).reply()[0] == 200
            assert edged.stats.taken == 1


def test_a_live_socket_counts_once_and_is_freed_at_its_end():
    """10. Catches a place lost, or counted twice, across the upgrade."""
    with serving(connections_an_address=2, head_s=0.4, keepalive_s=0.4, body_s=0.4) as edged:
        with Peer(edged) as page:
            page.upgrade()
            assert (edged.stats.open, edged.stats.admitted) == (1, 1)
            assert not edged.app.closed.wait(1.2)  # no deadline of the edge's: the hub has its own
            assert edged.stats.open == 1
        assert edged.app.closed.wait(5)
        wait_for(lambda: edged.stats.open == 0, 5, "the place to be freed")


# --- answers (tests 9, 14, 19, 26, 27, 30, 31) -----------------------------------------------------------------------------

def ask(path: str, method: str = "GET") -> bytes:
    return f"{method} {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()


@pytest.mark.parametrize("size", [64 * KIB, 0])
def test_the_next_request_may_come_with_the_answers_last_byte(size: int):
    """19. Catches a browser taken for a pipelining client: it asks for the next file the moment the last one has arrived,
    while the app still has an empty message to send (93 of 300 before, check 7)."""
    with serving() as edged, Peer(edged) as peer:
        for _ in range(200):
            status, _, body = peer.send(ask(f"/file/{size}")).reply()
            assert (status, len(body)) == (200, size)
        assert edged.stats.pipelined == 0
        assert len(edged.app.paths) == 200


@pytest.mark.parametrize("asked", [b"GET /unchanged", b"HEAD /file/200000"], ids=["304", "head"])
def test_the_next_request_may_come_with_the_head_of_an_answer_without_a_body(asked: bytes):
    """19. Catches such an answer counted as under way until the app's last message: the browser has all of it with its
    head, and asks for the next file."""
    with serving() as edged, Peer(edged) as browser:
        for _ in range(10):
            browser.send(asked + b" HTTP/1.1\r\nHost: x\r\n\r\n")
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                head += browser.sock.recv(4 * KIB)
            assert browser.send(GET).reply()[0] == 200
        assert edged.stats.pipelined == 0


def test_a_slow_reader_gets_every_byte():
    """26 and 14. Catches a pause counted over the whole answer: each piece that leaves starts a new one, so a download
    that takes several times PAUSED_S arrives whole."""
    with serving(paused_s=0.6) as edged, Peer(edged, window=64 * KIB) as peer:
        begun = time.monotonic()
        peer.send(ask(f"/size/{3 * MIB}"))
        got = bytearray()
        while len(got) < 3 * MIB:
            time.sleep(0.03)
            data = peer.sock.recv(64 * KIB)
            assert data, f"cut after {len(got)} bytes"
            got += data
        assert time.monotonic() - begun > 2 * 0.6
        assert bytes(got).partition(b"\r\n\r\n")[2] + peer.sock.recv(KIB) == big(3 * MIB)
        assert edged.stats.paused_cut == 0


def test_a_reader_that_never_reads_is_cut():
    """26 and 14. Catches an answer that waits for ever, and one written whole, which Windows takes whole and which then
    never counts as unread (check 3)."""
    with serving(paused_s=0.6) as edged, Peer(edged) as peer:
        peer.send(ask(f"/size/{4 * MIB}"))
        wait_for(lambda: edged.stats.held > 2 * MIB, 5, "the answer to wait")
        wait_for(lambda: edged.stats.paused_cut == 1, 5, "the cut")
        wait_for(lambda: edged.stats.held == 0, 5, "its bytes to be forgotten")


def test_a_client_that_leaves_halfway_holds_nothing_more():
    """26. Catches a closed tab whose download is held until PAUSED_S."""
    with serving(paused_s=30) as edged:
        with Peer(edged) as peer:
            peer.send(ask(f"/size/{4 * MIB}"))
            wait_for(lambda: edged.stats.held > 2 * MIB, 5, "the answer to wait")
        wait_for(lambda: (edged.stats.held, edged.stats.open) == (0, 0), 3, "the end")
        assert edged.stats.paused_cut == 0


def all_stuck(edged: Edged, paused_s: float) -> bool:
    """Whether every open connection's answer has waited 0.1 s for the same piece to be read: a pause begins anew with each
    piece, and so does its deadline."""
    def look() -> bool:
        assert edged.app.loop is not None
        begun = edged.app.loop.time() - 0.1 + paused_s
        ends = [cast(EdgeTransport, cast(CappedHttp, peer).transport) for peer in edged.server.server_state.connections]
        return all(end._write_timer is not None and end._write_timer.when() <= begun for end in ends)

    return edged.on_loop(look)


def test_unread_answers_stay_within_their_budget():
    """14. Catches a budget that counts the transports' buffers alone, or is not checked: 12 clients that never read hold
    12 answers of 2 MiB. An honest reader among them gets its whole answer.

    Each asks once the answers before it are stuck. Until the kernel is full an answer is between two pieces now and then,
    waits for no one and cannot be cut: on a busy machine three were at once when the next one came, 64 KiB too many."""
    with serving(paused_max=6 * MIB, paused_s=30) as edged:
        stuck = []
        for _ in range(12):
            stuck.append(Peer(edged).send(ask(f"/size/{2 * MIB}")))
            wait_for(lambda: len(edged.app.paths) == len(stuck) and all_stuck(edged, 30), 10, "the answer to be stuck")
        with Peer(edged) as honest:
            assert honest.send(ask(f"/size/{2 * MIB}")).reply()[2] == big(2 * MIB)
        assert edged.stats.buffer_cut >= 8
        assert 4 * MIB < edged.stats.held_max <= 8 * MIB
        for peer in stuck:
            peer.sock.close()


def test_an_answer_counts_whole_until_its_last_piece_leaves():
    """14. Catches a budget that counts what is still to be sent: the app keeps the whole answer until its last piece, so
    clients that read down to the end and stop held 30 times what was counted (review 1, finding 2)."""
    with serving(paused_s=30) as edged, Peer(edged, window=64 * KIB) as almost:
        almost.send(ask(f"/size/{8 * MIB}"))
        got = 0
        while got < 6 * MIB:
            got += len(almost.sock.recv(64 * KIB))
        wait_for(lambda: edged.stats.held > 0, 5, "the rest to wait")
        assert edged.stats.held >= 8 * MIB
        while got < 8 * MIB:
            got += len(almost.sock.recv(64 * KIB))
        wait_for(lambda: edged.stats.held == 0, 5, "the end of the answer")


def unread(edged: Edged, peer: Peer) -> int:
    """Asks for whole answers of 64 KiB, one after the other, and reads none, until the last one waits in the transport:
    how many. Its request is over then, so the next one is no pipelining."""
    protocol = edged.protocol()
    for k in range(1, 60):
        peer.send(ask(f"/size/{64 * KIB}"))
        wait_for(lambda k=k: len(edged.app.paths) == k and protocol.cycle.response_complete, 5, "the answer")
        time.sleep(0.05)  # on Windows a write in flight counts as waiting too, for a step of the loop
        if edged.stats.held:
            return k
    raise AssertionError("the kernel took every answer")


def test_a_request_behind_an_unread_answer_waits_for_it():
    """14. Catches an answer built behind one that nobody reads: it waits for its turn in the app, where nothing counts
    it, 4 MiB for each connection (review 1, finding 3). A client that reads on gets both."""
    with serving(paused_s=30) as edged, Peer(edged, window=8 * KIB) as peer:
        asked = unread(edged, peer)
        peer.send(ask(f"/size/{4 * MIB}"))
        time.sleep(0.3)
        assert len(edged.app.paths) == asked
        for _ in range(asked):
            assert peer.reply()[2] == big(64 * KIB)
        assert peer.reply()[2] == big(4 * MIB)
        assert edged.stats.pipelined == 0


def test_a_body_behind_an_unread_answer_counts():
    """14. Catches a body that waits for an app not yet started and that nothing counts, 128 KiB for each connection (review
    2, finding 3). Reading stops, so it is what one read brings, or two on Windows, where the next is under way already.
    Once the client reads on, the app gets all of it."""
    with serving(paused_s=30, body_s=30) as edged, Peer(edged, window=8 * KIB) as peer:
        asked = unread(edged, peer)
        before = edged.stats.held
        sender = threading.Thread(target=peer.send, args=(post("/ok", 300 * KIB) + bytes(300 * KIB),), daemon=True)
        sender.start()
        time.sleep(0.4)
        kept, held = edged.on_loop(lambda: (len(edged.protocol().cycle.body), edged.stats.held))
        assert 0 < kept <= 256 * KIB
        assert held >= before + kept
        for _ in range(asked):
            assert peer.reply()[2] == big(64 * KIB)
        assert peer.reply()[2] == b"%d" % (300 * KIB)
        sender.join(5)


def test_a_request_behind_an_answer_nobody_reads_never_reaches_the_app():
    """14. Catches the app started for a client that was cut meanwhile: its work would be for no one."""
    with serving(paused_s=0.8) as edged, Peer(edged, window=8 * KIB) as peer:
        asked = unread(edged, peer)
        peer.send(ask(f"/size/{4 * MIB}"))
        wait_for(lambda: edged.stats.paused_cut == 1 and edged.stats.open == 0, 5, "the cut")
        time.sleep(0.1)
        assert len(edged.app.paths) == asked


def test_a_client_that_holds_unread_answers_keeps_no_one_out():
    """9. Catches paused connections that are never taken (at a cap full of them everyone else got a 503), or taken only
    when nothing waits: the student's own connection was then the only one that waited, and 3 % of its requests were lost
    (D-351).

    The cap is what the attacker has to go through before the student's connection is the oldest. At 40 that took it as
    little as 7 ms, and on a busy machine the student's thread, which shares this process with the server and the attacker,
    is now and then that late between its connect and its request. At 300 it takes the attacker 0.4 s and more."""
    with (serving(connections_an_address=300, connections_max=1000, paused_s=30) as edged,
          churning(edged, ask(f"/size/{MIB // 2}"), 450)):
        wait_for(lambda: edged.stats.taken > 30, 20, "the attack to fill the cap")
        for _ in range(400):
            with Peer(edged) as student:
                assert student.send(GET).reply()[0] == 200
        assert edged.stats.refused == 0


def test_at_a_cap_full_of_downloads_the_longest_paused_goes():
    """9. Catches the most recently paused taken instead of the longest, and a refusal while one is paused."""
    with serving(connections_an_address=2, paused_s=30) as edged, Peer(edged) as longest, Peer(edged) as later:
        for k, peer in enumerate((longest, later), 1):
            peer.send(ask(f"/size/{2 * MIB}"))
            wait_for(lambda k=k: edged.stats.held > k * MIB, 5, "the answer to wait")
        with Peer(edged) as newcomer:
            assert newcomer.send(GET).reply()[0] == 200
        with pytest.raises((ConnectionError, AssertionError)):
            longest.reply()
        assert later.reply()[2] == big(2 * MIB)


@pytest.mark.parametrize("size", [300, MIB, 8 * MIB])
@pytest.mark.parametrize("refused", [False, True], ids=["413", "503"])
def test_an_early_answer_reaches_a_client_that_is_still_sending(size: int, refused: bool):
    """27. Catches a connection closed with the request unread: the reset takes the answer with it, and the page says
    "the server did not answer" (3 of 3 at 1 MiB before, C-2's note)."""
    limits = {"connections_an_address": 1} if refused else {}
    with serving(**limits) as edged, Peer(edged) as busy:
        if refused:
            busy.send(ask("/held"))
            wait_for(lambda: edged.app.paths == ["/held"], 10, "the request")
        for _ in range(20):
            with Peer(edged) as page:
                page.send(post("/early", size))
                page.send(bytes(size))
                assert page.reply()[0] == (503 if refused else 413)
                assert page.rest() == b""
        wait_for(lambda: edged.stats.open == 1, 5, "the places to be freed")


def test_what_comes_after_an_early_answer_is_dropped_for_a_bounded_time():
    """27. Catches a drain without an end: a client that never stops sending holds its connection."""
    with serving(body_s=0.6) as edged, Peer(edged) as peer:
        assert peer.send(post("/early", 10**9)).reply()[0] == 413
        assert trickle_on(peer, 5) < 3
        assert edged.stats.drained == 1


def trickle_on(peer: Peer, seconds: float) -> float:
    """Bytes sent after the server's side has ended, until it resets the connection: how long that took."""
    begun = time.monotonic()
    while time.monotonic() - begun < seconds:
        try:
            peer.send(b"x" * KIB)
        except ConnectionError:
            return time.monotonic() - begun
        time.sleep(0.02)
    raise AssertionError(f"not cut in {seconds} s")


def test_a_stop_does_not_wait_for_a_connection_that_is_read_on():
    """30. Catches a stop held up for as long as a refused upload still arrives (9.9 s, check 9)."""
    with serving(body_s=20) as edged, Peer(edged) as drained, Peer(edged) as half_sent, Peer(edged) as idle:
        assert drained.send(post("/early", 10**9, b"some")).reply()[0] == 413
        half_sent.send(b"GET /ok HT")
        assert idle.send(GET).reply()[0] == 200
        assert edged.stop() < 2


@pytest.mark.parametrize("request_line", [ask("/unchanged"), ask("/size/70000", "HEAD"), ask("/size/0"),
                                          ask("/chunked"), ask("/size/200000"), ask("/file/65536")],
                         ids=["304", "head", "empty", "chunked", "large", "file"])
def test_an_answer_passes_unchanged(request_line: bytes):
    """31. Catches an answer changed by being sent in pieces: byte for byte what uvicorn alone sends, a chunked body's
    framing apart. A 304 comes at every load of a page that has not changed."""
    with serving() as edged, Peer(edged) as peer:
        ours = raw(peer, request_line)
        assert peer.send(GET).reply()[0] == 200  # and the connection goes on
        assert edged.stats.pipelined == 0
    plain = uvicorn.Server(uvicorn.Config(App(), host=HOST, port=0, http="httptools", ws="none", log_config=None,
                                          access_log=False, server_header=False))
    thread = threading.Thread(target=plain.run, daemon=True)
    thread.start()
    wait_for(lambda: plain.started, 30, "the plain server")
    with socket.create_connection(plain.servers[0].sockets[0].getsockname(), timeout=20) as sock:
        sock.sendall(request_line)
        theirs = until_quiet(sock)
    plain.should_exit = True
    thread.join(30)
    assert unframed(ours) == unframed(theirs)


def raw(peer: Peer, request: bytes) -> bytes:
    peer.send(request)
    return until_quiet(peer.sock)


def until_quiet(sock: socket.socket) -> bytes:
    """What comes until nothing has come for 0.3 s."""
    got = sock.recv(256 * KIB)
    sock.settimeout(0.3)
    with contextlib.suppress(TimeoutError):
        while data := sock.recv(256 * KIB):
            got += data
    sock.settimeout(20)
    return got


def unframed(answer: bytes) -> tuple[list[bytes], bytes]:
    """An answer's head without its date, and its body without a chunked body's framing."""
    head, _, body = answer.partition(b"\r\n\r\n")
    lines = [line for line in head.split(b"\r\n") if not line.lower().startswith(b"date:")]
    if b"transfer-encoding: chunked" in lines:
        whole = b""
        while body:
            size, _, rest = body.partition(b"\r\n")
            whole, body = whole + rest[:int(size, 16)], rest[int(size, 16) + 2:]
        body = whole
    return lines, body


# --- memory (test 17) ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["silent", "idle", "live"])
def test_a_connection_costs_at_most_100_kib(kind: str):
    """17. Catches a connection that grows: 4,064 of them are the memory budget's largest line. Most of it is asyncio's read
    buffer on Windows, 64 KiB each."""
    with serving(head_s=60, keepalive_s=60) as edged:
        with Peer(edged) as first:  # what the first connection of a process imports and caches
            first.send(GET).reply()
        peers: list[Peer] = []
        tracemalloc.start()
        try:
            before = edged.on_loop(lambda: tracemalloc.get_traced_memory()[0])
            for _ in range(200):
                peer = Peer(edged)
                if kind == "idle":
                    peer.send(GET).reply()
                elif kind == "live":
                    peer.upgrade()
                peers.append(peer)
            wait_for(lambda: edged.stats.open == 200, 10, "every connection")
            each = edged.on_loop(lambda: tracemalloc.get_traced_memory()[0] - before) / 200
        finally:
            tracemalloc.stop()
            for peer in peers:
                peer.sock.close()
        print(f"{kind}: {each / KIB:.0f} KiB a connection")
        assert each <= 100 * KIB


# --- live sockets (tests 12, 13, 23, 24) ----------------------------------------------------------------------------------

TEXT, MORE, FIRST, PING, PONG = 0x81, 0x00, 0x01, 0x89, 0x8A  # a frame's first byte; FIRST and MORE leave it unfinished
CLOSED_1008 = b"\x88\x02\x03\xf0"


def frame(kind: int, payload: bytes = b"") -> bytes:
    """A client's frame, masked with zeros."""
    assert len(payload) < 126
    return bytes((kind, 0x80 | len(payload), 0, 0, 0, 0)) + payload


BROKEN = b"\xf1\x80\x00\x00\x00\x00"  # a frame with reserved bits that no extension has asked for


@dataclass
class Seen:
    """What the WebSocket protocol was given and kept, looked at after each slice."""
    frames: int = 0
    queued: int = 0
    pieces: int = 0


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> Seen:
    seen = Seen()
    real = CappedWebSockets.handle_events

    def counted(self: CappedWebSockets) -> None:
        seen.frames += len(self.conn.events)
        real(self)
        seen.queued = max(seen.queued, self.queue.qsize())
        seen.pieces = max(seen.pieces, len(self.frames))

    monkeypatch.setattr(CappedWebSockets, "handle_events", counted)
    return seen


def flood(edged: Edged, frames: bytes) -> int:
    """frames in one read, as Linux gives 256 KiB, to the only connection: the messages that wait for the app after it."""
    protocol = cast(CappedWebSockets, edged.protocol())

    def read() -> int:
        protocol.data_received(frames)
        return protocol.queue.qsize()

    return edged.on_loop(read)


def test_one_read_of_messages_queues_sixteen(seen: Seen):
    """23. Catches a read whose messages all wait for the app (43,690 before), and a queue kept after the close. The limit
    on frames is lifted here: this one must hold by itself."""
    with serving(ws_frames_per_s=10**9) as edged, Peer(edged) as page:
        page.upgrade("/ws/held")
        seen.frames = 0
        assert flood(edged, frame(TEXT) * (256 * KIB // 6)) == 1  # the disconnect alone
        assert seen.queued <= 16
        assert seen.frames <= 16 + 4 * KIB // 6
        assert page.rest() == CLOSED_1008
        assert edged.stats.ws_floods == 1


@pytest.mark.parametrize(("first", "each", "limits"), [
    (FIRST, MORE, {"ws_frames_per_s": 10**9}),  # the limit on pieces must hold by itself
    (PING, PING, {}), (PONG, PONG, {})], ids=["pieces", "pings", "pongs"])
def test_one_read_of_small_frames_is_cut_within_a_slice(seen: Seen, first: int, each: int, limits: dict[str, int]):
    """24. Catches the frames the hub never sees, so its limit of 10 messages a second does not either: the pieces of one
    unfinished message, kept one by one, and pings and pongs."""
    with serving(**limits) as edged, Peer(edged) as page:
        page.upgrade()
        seen.frames = 0
        flood(edged, frame(first) + frame(each) * (256 * KIB // 6 - 1))
        assert seen.pieces <= 16
        assert seen.frames <= 100 + 4 * KIB // 6
        assert page.rest().endswith(CLOSED_1008)
        assert edged.stats.ws_floods == 1
        assert edged.app.closed.wait(5)
        assert [message["type"] for message in edged.app.messages] == ["websocket.disconnect"]


def test_an_honest_page_is_never_cut(seen: Seen):
    """Catches a limit that counts the frames of a whole connection, or a page's own rate: the hub allows it 10 messages a
    second, and it answers a ping now and then."""
    with serving(ws_frames_per_s=40) as edged, Peer(edged) as page:
        page.upgrade()
        for k in range(1, 61):
            page.send(frame(TEXT, b"message %d" % k) + (frame(PONG) if k % 10 == 0 else b""))
            if k % 10 == 0:  # ten at once at the most: read in one go, more than 16 would be a flood
                wait_for(lambda k=k: len(edged.app.messages) == k, 5, "the messages")
            if k % 30 == 0:
                time.sleep(1.05)
        page.send(frame(FIRST, b"in ") + frame(MORE, b"three ") + frame(0x80, b"pieces"))
        wait_for(lambda: len(edged.app.messages) == 61, 5, "every message")
        assert edged.app.messages[-1]["text"] == "in three pieces"
        assert edged.stats.ws_floods == 0


def test_frames_before_the_handshake_is_answered_are_bounded_too(seen: Seen):
    """Catches a flood sent with the handshake: no close frame may be written then, and the limits must not fail on it."""
    with serving(head_s=20) as edged, Peer(edged) as page:
        page.send(handshake("/ws/late"))
        wait_for(lambda: edged.app.paths == ["/ws/late"], 5, "the handshake")
        page.send(frame(TEXT) * 5000)
        with contextlib.suppress(ConnectionError):
            assert page.rest() == b""
        assert seen.queued <= 17  # and the handshake's own message
        assert edged.stats.ws_floods == 1


@pytest.mark.parametrize("early", [BROKEN, frame(TEXT, b"\xff\xfe"), frame(TEXT, b"hello"), b"\x81"],
                         ids=["broken", "no utf-8", "a message", "a byte"])
def test_a_frame_before_the_handshake_is_answered_ends_the_connection(early: bytes):
    """Catches what a client sends before the app has accepted: no close code can be sent yet, and uvicorn raised for a
    frame that is none and for a text that is no UTF-8, so that on Windows the socket went live with a parser that was over
    (review 1, finding 6; review 2, finding 10). No browser sends before the answer."""
    with serving() as edged, Peer(edged) as page:
        page.send(handshake("/ws/late"))
        wait_for(lambda: edged.app.paths == ["/ws/late"], 5, "the handshake")
        page.send(early)
        assert page.ended()
        assert edged.stats.open == 0


def test_the_app_waits_for_an_unread_answer_after_an_upgrade_too():
    """Catches a stall that began before the upgrade and is forgotten by it: the app would write on, up to the socket's
    cap (review 1, finding 7)."""
    with serving(paused_s=30) as edged, Peer(edged, window=8 * KIB) as page:
        asked = unread(edged, page)
        page.send(handshake("/ws/burst"))
        wait_for(lambda: edged.app.paths[-1] == "/ws/burst", 5, "the handshake")
        time.sleep(0.3)
        assert edged.stats.buffer_cut == 0
        for _ in range(asked):
            page.reply()
        assert page.reply()[0] == 101


def test_a_ping_flood_that_reads_nothing_is_cut_at_the_sockets_cap(monkeypatch: pytest.MonkeyPatch):
    """12. Catches the pongs that uvicorn writes straight to the transport, 31 MiB of them in 3.8 s before (D-240). The
    limit on frames is lifted here: this one must hold by itself."""
    peak = 0
    real = EdgeTransport.write

    def measured(self: EdgeTransport, data: bytes) -> None:
        nonlocal peak
        real(self, data)
        peak = max(peak, self.get_write_buffer_size())

    monkeypatch.setattr(EdgeTransport, "write", measured)
    with serving(ws_frames_per_s=10**9, paused_s=30) as edged, Peer(edged) as attacker:
        attacker.upgrade()
        with pytest.raises(ConnectionError):
            for _ in range(400):
                attacker.send(frame(PING, b"p" * 125) * 500)
        wait_for(lambda: edged.stats.open == 0, 5, "the place to be freed")
        assert edged.stats.buffer_cut == 1
    assert 128 * KIB < peak <= 256 * KIB + 4 * KIB


def test_a_socket_ended_while_its_reader_is_stuck_is_cut_at_once():
    """13. Catches a socket the hub closed as slow whose transport waits for its reader: until the pause's end it would
    hold a place that cannot be taken."""
    with serving(paused_s=30) as edged, Peer(edged) as page:
        page.upgrade("/ws/slow")
        wait_for(lambda: edged.stats.open == 0, 8, "the place to be freed")
        assert edged.stats.closing_cut == 1


def test_a_healthy_close_is_not_cut():
    """Catches the rule above taken for any waiting byte: on Windows a write still in flight counts as waiting, and the
    close code that sends a page to its login would be lost (D-253)."""
    with serving() as edged:
        for _ in range(20):
            with Peer(edged) as page:
                page.upgrade("/ws/bye").send(frame(0x88, b"\x11\x31"))  # the page's own close, on its way at the same time
                assert page.rest().endswith(b"\x88\x02\x11\x31")  # 4401
        assert edged.stats.closing_cut == 0


def test_a_socket_whose_page_does_not_answer_the_close_can_be_taken():
    """Catches a socket that the app has closed held as live until its page answers or uvicorn's 10 s end: the hub closes
    the oldest for each handshake past 20, so one client that only made handshakes filled the cap of its address, and no
    one else got in (review 1, finding 1)."""
    with serving(connections_an_address=2, body_s=20) as edged, Peer(edged) as one, Peer(edged) as two:
        for page in (one, two):
            edged.app.closed.clear()
            page.upgrade("/ws/bye")
            assert edged.app.closed.wait(5)  # the app has closed it; the page says nothing
        with Peer(edged) as student:
            assert student.send(GET).reply()[0] == 200
        assert (edged.stats.taken, edged.stats.refused) == (1, 0)


def test_a_socket_whose_page_does_not_answer_the_close_is_ended():
    """Its deadline is the edge's, BODY_S, whatever uvicorn's timer says; the code has arrived."""
    with serving(body_s=0.6) as edged, Peer(edged) as page:
        page.upgrade("/ws/bye")
        begun = time.monotonic()
        assert page.rest().endswith(b"\x88\x02\x11\x31")  # 4401
        assert 0.4 < time.monotonic() - begun < 3
        assert edged.stats.closing_cut == 0


def test_a_flooded_socket_that_is_read_on_can_be_taken():
    """Catches a closing socket that still counts as live: read on for BODY_S each, they would fill the cap and no
    newcomer could take one."""
    with serving(connections_an_address=2, body_s=20) as edged, Peer(edged) as one, Peer(edged) as two:
        for page in (one, two):
            page.upgrade().send(frame(TEXT) * 5000)
            assert page.rest().endswith(CLOSED_1008)
        with Peer(edged) as student:
            assert student.send(GET).reply()[0] == 200
        assert (edged.stats.taken, edged.stats.refused) == (1, 0)


def test_a_stop_does_not_wait_for_a_flooded_socket():
    """30. Catches the stop held up by a socket that is only read on."""
    with serving(body_s=20) as edged, Peer(edged) as page:
        page.upgrade().send(frame(TEXT) * 5000)
        assert page.rest().endswith(CLOSED_1008)
        assert edged.stop() < 2


def test_a_stop_beside_a_socket_that_is_closing():
    """Catches uvicorn's stop, which sends a second close frame to a socket its page has just closed: the library raises
    then, and the rest of the stop is left out."""
    with serving() as edged, Peer(edged) as page:
        page.upgrade()
        protocol = edged.protocol()

        def closed_and_stopped() -> None:
            protocol.data_received(frame(0x88, b"\x03\xe8"))
            protocol.shutdown()

        edged.on_loop(closed_and_stopped)
        assert page.rest() == b"\x88\x02\x03\xe8"


# --- the operating system (tests 16, 28, 29, 32) --------------------------------------------------------------------------

def reset(sock: socket.socket) -> None:
    """The connection ended by a reset, as a client that breaks off, or an attacker, ends it."""
    windows = sys.platform == "win32"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if windows else "ii", 1, 0))
    sock.close()


@pytest.mark.parametrize("accepts", [1, 64])
def test_resets_before_the_accept_do_not_end_the_server(accepts: int):
    """28. Catches asyncio's accept loop on Windows, which closes the listening socket at the first accept that fails: one
    client that connects and resets while the event loop is busy ends the service until a restart. And its line for each
    of them, which any client could fill server.log with."""
    with serving(accepts=accepts) as edged:
        assert edged.app.loop is not None
        for _ in range(5):
            edged.app.loop.call_soon_threadsafe(time.sleep, 0.05)
            for _ in range(10):
                reset(socket.create_connection((HOST, edged.port), 6))
        for _ in range(50):
            with Peer(edged) as student:
                assert student.send(GET).reply()[0] == 200
        if accepts == 1 and sys.platform == "win32":  # with 64 Windows had accepted these before their reset
            assert edged.stats.accept_failures > 0


def test_waiting_connections_are_accepted_many_at_a_time():
    """29. Catches one accept for each turn of the loop on Windows: 200 connections fill its queue, and the students of a
    lab that opens the page together would wait seconds for a turn, or be refused."""
    with serving() as edged:
        loop, turns = edged.app.loop, 0
        assert loop is not None
        held, counted = threading.Event(), threading.Event()

        def turn() -> None:
            nonlocal turns
            if edged.stats.admitted == 150:
                counted.set()
            else:
                turns += 1
                loop.call_soon(turn)

        def hold() -> None:
            held.wait(20)
            turn()

        loop.call_soon_threadsafe(hold)
        students = [socket.create_connection((HOST, edged.port), 6) for _ in range(150)]
        assert edged.stats.admitted == 0
        held.set()
        assert counted.wait(20)
        for student in students:
            student.close()
        assert turns <= 10


@pytest.mark.skipif(sys.platform != "win32", reason="the accept loop is the edge's own on Windows only")
def test_an_accept_that_cannot_start_is_tried_again_after_a_while(monkeypatch: pytest.MonkeyPatch):
    """Catches a server that is out of sockets for a moment and never accepts again, or that tries again at once and for
    ever: its loop would do nothing else."""
    failed = 0
    proactor = cast(Any, asyncio).IocpProactor
    real = proactor._get_accept_socket

    def out_of_buffers(self: Any, family: int) -> socket.socket:
        nonlocal failed
        if failed < 3:
            failed += 1
            raise OSError(10055, "no buffer space")
        return real(self, family)

    monkeypatch.setattr("app.edge.ACCEPT_AGAIN_S", 0.2)
    monkeypatch.setattr(proactor, "_get_accept_socket", out_of_buffers)
    begun = time.monotonic()
    with serving(accepts=1) as edged, Peer(edged) as student:
        assert student.send(GET).reply()[0] == 200
        assert time.monotonic() - begun >= 0.6
        assert edged.stats.accept_failures == 3


@pytest.mark.skipif(sys.platform != "win32", reason="the accept loop is the edge's own on Windows only")
def test_accepts_that_fail_at_once_for_resets_do_not_wait(monkeypatch: pytest.MonkeyPatch):
    """Catches a client that puts the accepts to sleep: Windows may answer an accept at once with the reset of the client
    that was next, and with every accept waiting a second no one gets in (review 2, finding 4)."""
    failed = 0
    proactor = cast(Any, asyncio).IocpProactor
    real = proactor._get_accept_socket

    def reset_first(self: Any, family: int) -> socket.socket:
        nonlocal failed
        if failed < 40:
            failed += 1
            raise ConnectionResetError(10054, "reset before its accept")
        return real(self, family)

    monkeypatch.setattr(proactor, "_get_accept_socket", reset_first)
    with serving(accepts=8) as edged:
        begun = time.monotonic()
        with Peer(edged) as student:
            assert student.send(GET).reply()[0] == 200
        assert time.monotonic() - begun < 1
        assert edged.stats.accept_failures == 40


def test_a_connection_that_cannot_be_served_costs_no_accept(monkeypatch: pytest.MonkeyPatch):
    """Catches an accept ended by an error that is no OSError: each would take one of the 64 with it."""
    real, failures = CappedHttp.__init__, 0

    def failing(self: CappedHttp, *args: Any, **kwargs: Any) -> None:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise MemoryError("planted")
        real(self, *args, **kwargs)

    monkeypatch.setattr(CappedHttp, "__init__", failing)
    with serving(accepts=1) as edged:
        with Peer(edged) as unlucky:
            assert unlucky.ended()
        with Peer(edged) as student:
            assert student.send(GET).reply()[0] == 200
        if sys.platform == "win32":  # asyncio's own loop, on Linux, reports it in its debug mode only
            assert len(edged.complaints) == 1 and "planted" in edged.complaints[0]
        edged.complaints.clear()


@pytest.mark.skipif(sys.platform != "win32", reason="asyncio shuts a connection down before its close on Windows only")
def test_an_error_at_the_shutdown_of_a_reset_connection_does_no_harm(monkeypatch: pytest.MonkeyPatch):
    """Catches asyncio's last step on a connection its client has just reset: Windows documents an error there, and asyncio
    then skips the close. The socket stays open, its server waits for it at the stop, and each one is a traceback in
    server.log."""
    def refused(self: socket.socket, how: int) -> None:
        raise ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")

    with serving(keepalive_s=1) as edged:
        monkeypatch.setattr(socket.socket, "shutdown", refused, raising=False)
        with Peer(edged) as peer:
            assert peer.send(GET).reply()[0] == 200
            assert peer.ended()  # closed at the end of its idle time
        assert edged.stop() < 2
        assert edged.complaints == []


def test_an_error_in_a_callback_reaches_server_log(monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """Catches asyncio's logger left out of server.log: a fault in the edge itself would reach only the console."""
    def failing(self: CappedHttp) -> None:
        raise RuntimeError("planted")

    with serving(head_s=1) as edged:
        monkeypatch.setattr(CappedHttp, "_settle", failing)
        with Peer(edged) as peer:
            peer.send(b"GET")
            wait_for(lambda: edged.complaints != [], 5, "asyncio's line")
        edged.complaints.clear()
    [line] = [line for line in map(json.loads, json_log.read_text(encoding="utf-8").splitlines())
              if "planted" in line.get("traceback", "")]
    assert line["level"] == "ERROR"


def test_what_clients_send_writes_few_lines(json_log: Path):
    """Catches a line, or a traceback, for each handshake or broken message of a client without a login: server.log keeps
    300 MiB, and what it says of the logins would be pushed out of it."""
    requests = [GET, b"nonsense\r\n\r\n", GET + GET, handshake("/ws/bye"), handshake("/ws", b"X: y\r\n" * 200),
                handshake("/ws").replace(b"Version: 13", b"Version: 12"), handshake("/ws").replace(b"dGhl", b"!!!!"),
                GET.replace(b"Host: x", b"Host: x\r\nConnection: Upgrade\r\nUpgrade: h2c")]
    frames = [b"", frame(TEXT, b"hello"), frame(TEXT, b"\xff\xfe"), BROKEN, frame(TEXT) * 200, frame(0x88, b"\x00\x01"),
              bytes((0x82, 0xff)) + (2**62).to_bytes(8) + bytes(4)]  # the last one claims 4 EiB
    with serving(connections_an_address=8, keepalive_s=0.3, body_s=0.3) as edged:
        for _ in range(12):
            for data in requests + frames:
                with Peer(edged) as peer:
                    if data in frames:
                        peer.upgrade()
                    peer.send(data)
                    peer.sock.settimeout(0.05)
                    with contextlib.suppress(OSError):
                        peer.rest()
        said = Counter(json.loads(line)["event"] for line in json_log.read_text(encoding="utf-8").splitlines())
    assert {event: count for event, count in said.items() if count > 1} == {}


class Recorded(asyncio.Transport):
    """A transport that writes down the socket options set on it and its end; what is written to it waits."""

    def __init__(self) -> None:
        super().__init__()
        self.did: list[object] = []
        self.waiting = 0

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return {"socket": self, "peername": (HOST, 50000)}.get(name, default)

    def getpeername(self) -> tuple[str, int]:
        return HOST, 50000

    def setsockopt(self, *option: object) -> None:
        self.did.append(option)

    def set_write_buffer_limits(self, high: int | None = None, low: int | None = None) -> None:
        pass

    def get_write_buffer_size(self) -> int:
        return self.waiting

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.waiting += len(data)

    def is_closing(self) -> bool:
        return False

    def abort(self) -> None:
        self.did.append("abort")


@pytest.mark.parametrize("linux", [True, False])
def test_the_socket_options_linux_needs(monkeypatch: pytest.MonkeyPatch, linux: bool):
    """16. Catches a peer that vanished held for 15 minutes, a send buffer of up to 4 MiB a connection that no budget here
    sees, and the bytes of a reader that was cut for not reading, kept by the kernel after the cut. The three are Linux's:
    on Windows the same numbers name other options."""
    monkeypatch.setattr("app.edge.LINUX", linux)

    async def played() -> list[list[object]]:
        did = []
        for unread in (b"", b"x"):
            edge, transport = Edge(Limits()), Recorded()
            wire = EdgeTransport(transport, cast(Any, None), edge, asyncio.get_running_loop())
            if unread:
                wire.write(unread)
            wire.end()
            did.append(transport.did)
        return did

    read, not_read = asyncio.run(played())
    timeout, buffer = (socket.IPPROTO_TCP, 18, 75_000), (socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * KIB)
    linger = (socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    assert read == ([timeout, buffer, "abort"] if linux else ["abort"])
    assert not_read == ([timeout, buffer, linger, "abort"] if linux else ["abort"])


class Gone(socket.socket):
    """A connection whose client has reset it: shutdown() fails."""

    def shutdown(self, how: int, /) -> None:
        raise ConnectionResetError


def test_a_peer_gone_at_the_end_of_an_early_answer_ends_its_connection_once():
    """Catches a connection ended twice on Linux's loop: the buffer runs empty inside asyncio's own write step, the end of
    our side fails there, and asyncio's step and the edge both ended it, an ERROR line that any client can cause (review 1,
    finding 4)."""
    failed: list[object] = []
    ended: list[Exception | None] = []

    class Waiting(asyncio.Protocol):
        wire: EdgeTransport

        def resume_writing(self) -> None:
            self.wire.emptied()

        def stall(self) -> None:
            pass

        def flow_on(self) -> None:
            pass

        def connection_lost(self, exc: Exception | None) -> None:
            ended.append(exc)

    async def played() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: failed.append(context))
        near, far = socket.socketpair()
        far.setblocking(False)
        with far:
            ours = Gone(near.family, near.type, near.proto, fileno=near.detach())
            transport, protocol = await loop.connect_accepted_socket(Waiting, ours)
            wire = protocol.wire = EdgeTransport(transport, cast(Any, protocol), Edge(Limits()), loop)
            wire.unread = True
            wire.write(bytes(8 * MIB))
            wire.close()
            assert not wire.ended
            while not ended:
                await asyncio.wait_for(loop.sock_recv(far, MIB), 5)
            await asyncio.sleep(0.05)

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:  # Linux's, which runs here too
        runner.run(played())
    assert failed == []
    assert ended == [None]


def test_a_connection_reset_at_once_counts_for_its_address(monkeypatch: pytest.MonkeyPatch):
    """Catches a connection whose socket no longer knows its peer counted under no address (Linux; review 1, finding
    11)."""
    def gone(_self: Recorded) -> tuple[str, int]:
        raise OSError(107, "Transport endpoint is not connected")

    async def played() -> str:
        return EdgeTransport(Recorded(), cast(Any, None), Edge(Limits()), asyncio.get_running_loop()).place.key

    monkeypatch.setattr(Recorded, "getpeername", gone)
    assert asyncio.run(played()) == HOST


def test_the_versions_the_edge_was_checked_with():
    """32. The edge relies on the insides of these. Before a number here changes, read the table "What breaks if uvicorn
    is upgraded" in docs/plans/C-1a.md, question 5, and run tests/system/test_edge.py, test_edge_storm.py,
    test_server_options.py and tests/e4/test_hub_uvicorn.py with the new version, on Windows and on Linux."""
    checked = {"uvicorn": "0.54.0", "websockets": "17.4", "httptools": "0.9.0"}
    why = "read this test's docstring before changing a version"
    assert {name: version(name) for name in checked} == checked, why
    pinned = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert dict(re.findall(r"^(uvicorn|websockets|httptools)(?:\[\w+\])?==([\d.]+)", pinned, re.MULTILINE)) == checked, why
    if sys.platform == "win32":
        assert sys.version_info[:2] == PYTHON_ON_WINDOWS == (3, 13), why


# --- what staff read ------------------------------------------------------------------------------------------------------

def test_the_summary_names_the_address_once_a_minute(caplog: pytest.LogCaptureFixture):
    """Catches an attack that leaves no line, a line for each connection of it, and a summary without the address."""
    with serving(connections_an_address=3) as edged, caplog.at_level(logging.WARNING, logger="orch"):
        peers = [Peer(edged) for _ in range(30)]
        wait_for(lambda: edged.stats.taken == 27, 10, "the cap")
        wait_for(lambda: len(caplog.records) >= 1, 10, "the line")
        for peer in peers:
            peer.sock.close()
        assert [record.getMessage() for record in caplog.records] == ["edge_summary"]
        fields: dict[str, Any] = caplog.records[0].__dict__["fields"]
        assert fields["taken"] >= 1
        assert (fields["busiest"], fields["busiest_open"]) == (HOST, 3)
        assert "silent" not in fields  # what did not happen is left out


def test_the_next_summary_waits_and_says_only_what_is_new(caplog: pytest.LogCaptureFixture,
                                                          monkeypatch: pytest.MonkeyPatch):
    """Catches a second attack that leaves no line, or one that comes at once, or that counts the first attack again."""
    monkeypatch.setattr("app.edge.SUMMARY_S", 1.0)
    with serving(connections_an_address=1) as edged, caplog.at_level(logging.WARNING, logger="orch"):
        peers = [Peer(edged) for _ in range(6)]
        wait_for(lambda: len(caplog.records) == 1, 10, "the first line")
        wait_for(lambda: edged.stats.taken == 5, 10, "the first attack")
        peers += [Peer(edged) for _ in range(3)]
        wait_for(lambda: edged.stats.taken == 8, 10, "the second")
        assert len(caplog.records) == 1
        wait_for(lambda: len(caplog.records) == 2, 5, "the second line")
        for peer in peers:
            peer.sock.close()
        first, second = caplog.records
        assert second.created - first.created >= 0.9
        assert cast(Any, first).fields["taken"] + cast(Any, second).fields["taken"] == 8


def test_a_client_that_leaves_in_the_middle_of_an_answer_is_no_error(caplog: pytest.LogCaptureFixture):
    """Catches a line at ERROR that any client can cause at will: uvicorn's "returned without completing response", for an
    answer given up in the middle."""
    with serving() as edged, caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        for path in ("/size/3000000", "/file/3000000", "/chunked"):
            for _ in range(10):
                with Peer(edged, window=4 * KIB) as leaver:
                    leaver.send(b"GET %s HTTP/1.1\r\nHost: x\r\n\r\n" % path.encode())
                    assert leaver.sock.recv(100)
        wait_for(lambda: edged.stats.open == 0, 5, "every end")
        assert [record.getMessage() for record in caplog.records] == []
