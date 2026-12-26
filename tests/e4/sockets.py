"""An in-process WebSocket client for the hub's tests (slice E4-4).

The app runs as under uvicorn: one event loop, each socket's ASGI messages in order. A socket's sends and its close can
be held, as uvicorn holds them while the peer does not read (both wait until the transport is writable); a close before
accept is a refused handshake (uvicorn's 403), and a send after the peer left raises OSError as uvicorn's does. Socket
runs on the caller's loop (the storm test's); Driver runs a loop on a thread of its own for a synchronous test, with
Page as a socket's synchronous face. Tokens, no_owner(), hub_app() and page_of() serve the tests that need no
database; tick() moves the FakeClock and waits for the hub's tick.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import secrets
import threading
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar, cast

from fastapi import FastAPI
from starlette.types import ASGIApp, Message

from app.common.clock import FakeClock
from app.common.errors import ApiError
from app.common.types import User
from app.e4_monitoring.auth import LOGIN_REQUIRED, Caller, Scope, token_hash
from app.e4_monitoring.hub import PATH, Hub
from app.e4_monitoring.hub import router as hub_router

T = TypeVar("T")
ADDRESS = "10.0.0.1"


class Socket:
    """One page's socket on the running loop: open() runs the handshake (False when refused), send() and receive()
    carry JSON, and hold() keeps the app's sends and close waiting until release()."""

    def __init__(self, app: ASGIApp, client: tuple[str, int], origin: str | None = None) -> None:
        self.app = app
        self.client = client
        self.origin = origin                   # the page's Origin header; None sends none (the Windows client)
        self.accepted = False
        self.refused = False
        self.close_code: int | None = None
        self.error: BaseException | None = None
        self.task: asyncio.Task[None] | None = None
        self.writable = asyncio.Event()
        self.writable.set()
        self.ended = asyncio.Event()           # a close frame came, or the app returned
        self._decided = asyncio.Event()        # accepted, or ended
        self._inbound: asyncio.Queue[Message] = asyncio.Queue()
        self._messages: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._left = False
        self._close_sent = False

    async def open(self) -> bool:
        headers = [(b"host", b"testserver")]
        if self.origin is not None:
            headers.append((b"origin", self.origin.encode("latin-1")))
        scope = {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
                 "scheme": "ws", "server": ("testserver", 80), "client": self.client, "root_path": "", "path": PATH,
                 "raw_path": PATH.encode(), "query_string": b"", "headers": headers,
                 "subprotocols": [], "state": {}, "extensions": {}}
        self._inbound.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.get_running_loop().create_task(self._serve(scope))
        await self._decided.wait()
        return self.accepted

    async def _serve(self, scope: dict[str, Any]) -> None:
        try:
            await self.app(scope, self._receive, self._send)
        except Exception as error:  # noqa: BLE001 (kept for the test to see; uvicorn would log it and close 1011)
            self.error = error
        finally:
            self._end()

    def _end(self) -> None:
        self.ended.set()
        self._decided.set()
        self._messages.put_nowait(None)

    async def _receive(self) -> Message:
        return await self._inbound.get()

    async def _send(self, message: Message) -> None:
        if message["type"] == "websocket.accept":
            self.accepted = True
            self._decided.set()
            return
        await self.writable.wait()
        if self._left:
            raise OSError("the peer left")  # uvicorn's ClientDisconnected is an OSError
        if self._close_sent:  # uvicorn 0.54's websockets-sansio protocol, word for word
            raise RuntimeError(f"Unexpected ASGI message '{message['type']}', after sending 'websocket.close'.")
        if message["type"] == "websocket.send":
            self._messages.put_nowait(json.loads(message["text"]))
        elif message["type"] == "websocket.close":
            self.close_code = message.get("code", 1000)
            self.refused = not self.accepted
            self._left = True
            self._end()

    async def send(self, payload: object) -> None:
        """A text frame: payload as it is when a str, else as JSON."""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        self._inbound.put_nowait({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        self._inbound.put_nowait({"type": "websocket.receive", "bytes": data})

    async def receive(self, wait_s: float = 5.0) -> dict[str, Any] | None:
        """The next message the app sent; None once the socket ended."""
        message = await asyncio.wait_for(self._messages.get(), wait_s)
        if message is None:
            self._messages.put_nowait(None)  # every later receive sees the end too
        return message

    async def receive_many(self, count: int, wait_s: float = 10.0) -> list[dict[str, Any]]:
        """The next count messages; AssertionError when the socket ends first."""
        found: list[dict[str, Any]] = []
        for _ in range(count):
            message = await self.receive(wait_s)
            assert message is not None, f"the socket ended after {len(found)} of {count} messages"
            found.append(message)
        return found

    def waiting(self) -> list[dict[str, Any]]:
        """The messages received and not yet read, without waiting; the end marker is kept."""
        found: list[dict[str, Any]] = []
        while not self._messages.empty():
            message = self._messages.get_nowait()
            if message is None:
                self._messages.put_nowait(None)
                break
            found.append(message)
        return found

    async def leave(self) -> None:
        """The peer goes away without a close frame, as a page whose PC is switched off."""
        self._left = True
        self.writable.set()
        self._inbound.put_nowait({"type": "websocket.disconnect", "code": 1006})

    def hold(self) -> None:
        self.writable.clear()

    def release(self) -> None:
        self.writable.set()

    def fail_sends(self) -> None:
        """uvicorn closed the connection itself (its keepalive ping timed out): it has sent its close frame and
        set close_sent, and until the connection is lost each later send or close of the app raises RuntimeError."""
        self._close_sent = True


class Driver:
    """A loop on a thread of its own, the hub started on it unless start is False, for a synchronous test; connect()
    opens a Page. close() stops the hub and asserts it stopped, then the loop."""

    def __init__(self, app: ASGIApp, hub: Hub, *, start: bool = True) -> None:
        self.app, self.hub = app, hub
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="test-loop", daemon=True)
        self._thread.start()
        self._ports = itertools.count(40000)
        self.started = start
        if start:
            hub.start(self.loop)

    def run(self, work: Coroutine[Any, Any, T], wait_s: float = 15.0) -> T:
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(wait_s)

    def call(self, fn: Callable[[], T], wait_s: float = 15.0) -> T:
        async def call() -> T:
            return fn()

        return self.run(call(), wait_s)

    def settle(self) -> None:
        """Every callback posted to the loop before this call has run (the loop runs them in order)."""
        self.call(lambda: None)

    def connect(self, address: str = ADDRESS, *, origin: str | None = None) -> Page:
        socket = self.call(lambda: Socket(self.app, (address, next(self._ports)), origin))
        self.run(socket.open())
        return Page(self, socket)

    def hold_loop(self) -> threading.Event:
        """Blocks the loop, as a slow callback would, until the returned event is set."""
        release, held = threading.Event(), threading.Event()

        def block() -> None:
            held.set()
            release.wait(60)

        self.loop.call_soon_threadsafe(block)
        assert held.wait(5), "the loop never ran the blocking callback"
        return release

    def users(self) -> dict[str, int]:
        """The hub's authenticated sockets by user, read on the loop."""
        return self.call(self.hub.users)

    def close(self) -> None:
        if self.started:
            assert self.run(self.hub.stop(5.0), 30), "the hub did not stop in time"

        async def cancel_rest() -> None:
            rest = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in rest:
                task.cancel()
            await asyncio.gather(*rest, return_exceptions=True)

        self.run(cancel_rest(), 30)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(30)
        self.loop.close()


class Page:
    """A Socket's synchronous face, for a test on another thread than the loop's."""

    def __init__(self, driver: Driver, socket: Socket) -> None:
        self.driver, self.socket = driver, socket
        self.alerts: dict[str, Any] | None = None  # the list a staff page gets right after its hello (C-1c)

    @property
    def accepted(self) -> bool:
        return self.socket.accepted

    @property
    def refused(self) -> bool:
        return self.socket.refused

    @property
    def close_code(self) -> int | None:
        return self.socket.close_code

    @property
    def ended(self) -> bool:
        return self.socket.ended.is_set()

    def send(self, payload: object) -> None:
        self.driver.run(self.socket.send(payload))

    def send_bytes(self, data: bytes) -> None:
        self.driver.run(self.socket.send_bytes(data))

    def receive(self, wait_s: float = 5.0) -> dict[str, Any] | None:
        return self.driver.run(self.socket.receive(wait_s), wait_s + 5)

    def receive_many(self, count: int, wait_s: float = 10.0) -> list[dict[str, Any]]:
        return self.driver.run(self.socket.receive_many(count, wait_s), wait_s * count + 5)

    def waiting(self) -> list[dict[str, Any]]:
        return self.driver.call(self.socket.waiting)

    def hold(self) -> None:
        self.driver.call(self.socket.hold)

    def release(self) -> None:
        self.driver.call(self.socket.release)

    def fail_sends(self) -> None:
        self.driver.call(self.socket.fail_sends)

    def leave(self) -> None:
        self.driver.run(self.socket.leave())

    def closed(self, wait_s: float = 5.0) -> int | None:
        """Waits for the socket's end and gives its close code (None when it ended without a close frame)."""
        self.driver.run(asyncio.wait_for(self.socket.ended.wait(), wait_s), wait_s + 5)
        return self.socket.close_code

    def auth(self, token: str) -> dict[str, Any]:
        """Sends the auth message and gives the hello; a staff page's list of alerts, which must follow it at once, is
        kept in alerts."""
        self.send({"type": "auth", "token": token})
        hello = self.receive()
        assert hello is not None and hello["type"] == "hello", hello
        if "staff" in hello["topics"]:
            self.alerts = self.receive()
            assert self.alerts is not None, "the socket ended"
            assert (self.alerts["type"], self.alerts["topic"], self.alerts["seq"]) == ("alerts", "staff", 1), self.alerts
        return hello

    def subscribe(self, topic: str, ident: object = None) -> dict[str, Any]:
        """Sends a subscribe message and gives the answer."""
        self.send({"type": "subscribe", "topic": topic} | ({} if ident is None else {"id": ident}))
        answer = self.receive()
        assert answer is not None, "the socket ended"
        return answer


class Tokens:
    """The access query of a hub without a database: a token an account, refused 401 when unknown or ended; counts
    its calls."""

    def __init__(self) -> None:
        self._callers: dict[str, tuple[User, Scope]] = {}
        self._lock = threading.Lock()
        self.calls = 0

    def add(self, user_id: str, role: str = "student", scope: Scope | None = None) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._callers[token_hash(token)] = (User(user_id, cast(Any, role)), scope or Scope())
        return token

    def end(self, token: str) -> None:
        with self._lock:
            self._callers.pop(token_hash(token), None)

    def load(self, hashed: str | None, address: str) -> Caller:
        with self._lock:
            self.calls += 1
            found = None if hashed is None else self._callers.get(hashed)
        if found is None:
            raise ApiError(401, LOGIN_REQUIRED)
        return Caller(found[0], address, hashed, None, found[1])


def hub_app(hub: Hub) -> FastAPI:
    """Only the hub's route, as install() adds it, for tests without a database."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub = hub
    app.include_router(hub_router)
    return app


def no_owner(_user: User, _lab_session_id: int) -> bool:
    """The ownership check of a hub without a database: nobody owns an evaluation."""
    return False


def page_of(driver: Driver, tokens: Tokens, user_id: str, role: str = "student", scope: Scope | None = None,
            *, system: bool = False) -> Page:
    """A page authenticated as user_id, subscribed to system when asked."""
    page = driver.connect()
    page.auth(tokens.add(user_id, role, scope))
    if system:
        assert page.subscribe("system")["type"] == "subscribed"
    return page


def tick(driver: Driver, clock: FakeClock, seconds: float) -> None:
    """Moves the fake time, then waits until the ticker has seen it and its tick has run on the loop."""
    clock.advance(seconds)
    clock.wait_for_waiters(1)
    driver.settle()
