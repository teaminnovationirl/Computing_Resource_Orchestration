"""The edge under the real uvicorn (slice C-1a, docs/plans/C-1a.md, tasks 2 to 5): a small ASGI app without a database, raw
sockets for clients, and limits short enough to wait for. The numbers in the docstrings are the plan's test numbers.
tests/system/test_edge_storm.py runs the whole server at the shipped numbers.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

import httptools
import pytest
import uvicorn
from starlette.types import Message, Receive, Scope, Send

from app.connections import EdgeStats, Limits, Place
from app.edge import CappedHttp, uvicorn_config
from tests.system.support import wait_for

T = TypeVar("T")
HOST = "127.0.0.1"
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
        await send({"type": "websocket.accept"})
        if scope["path"] == "/ws/held":
            await asyncio.to_thread(self.release.wait)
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
            await answer(send, b"x" * int(path.removeprefix("/size/")))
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


async def answer(send: Send, body: bytes, status: int = 200, *, close: bool = False) -> None:
    headers = [(b"content-length", b"%d" % len(body)), *([(b"connection", b"close")] if close else [])]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class Edged:
    """The app under uvicorn_config() with these limits, on a loopback port."""

    def __init__(self, limits: Limits) -> None:
        self.app = App()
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
    return [*places._waiting._all, *places._paused._all, *places._refused]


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
    has failed."""
    complaints = Complaints()
    logging.getLogger("asyncio").addHandler(complaints)
    try:
        edged = Edged(Limits(**cast(Any, limits)))
        try:
            yield edged
        finally:
            edged.stop()
    finally:
        logging.getLogger("asyncio").removeHandler(complaints)
    assert (edged.stats.open, edged.stats.held) == (0, 0)
    assert left(edged) == []
    assert complaints.lines == []


class Peer:
    """A client on a raw socket, from host's address."""

    def __init__(self, edged: Edged, host: str = HOST) -> None:
        self.sock = socket.create_connection((HOST, edged.port), timeout=20, source_address=(host, 0))
        self._read = b""

    def __enter__(self) -> Peer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sock.close()

    def send(self, data: bytes) -> Peer:
        self.sock.sendall(data)
        return self

    def _more(self) -> bool:
        data = self.sock.recv(256 * KIB)
        self._read += data
        return bool(data)

    def reply(self) -> tuple[int, dict[str, str], bytes]:
        """The next answer: its status, headers and body."""
        while b"\r\n\r\n" not in self._read:
            assert self._more(), f"the connection ended before an answer: {self._read[:100]!r}"
        head, _, rest = self._read.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
        self._read, size = rest, int(headers.get("content-length", "0"))
        while len(self._read) < size:
            assert self._more(), f"the answer was cut at {len(self._read)} of {size} bytes"
        body, self._read = self._read[:size], self._read[size:]
        return int(lines[0].split()[1]), headers, body

    def rest(self) -> bytes:
        """What still comes until the server ends the connection; ConnectionError when it resets it."""
        while self._more():
            pass
        data, self._read = self._read, b""
        return data

    def ended(self) -> bool:
        """Whether the server has ended the connection: an end or a reset, with nothing before it."""
        try:
            return self.rest() == b""
        except ConnectionError:
            return True

    def upgrade(self, path: str = "/ws") -> Peer:
        """The WebSocket handshake; what comes after it is left to be read."""
        self.send(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                  "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode())
        status, _, _ = self.reply()
        assert status == 101, status
        return self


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
        assert "silent" not in fields or fields["silent"] >= 1
