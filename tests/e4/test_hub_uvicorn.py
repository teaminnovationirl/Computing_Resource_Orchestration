"""The hub under a real uvicorn on loopback (slice E4-4): the in-process driver's assumptions checked once against the
server C-1 runs. The hub starts and stops in the app's lifespan as C-1's will; a close code reaches the client; a socket
refused before accept is an HTTP 403; the Origin and Host headers reach the hub as uvicorn passes them (D-240)."""
from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest
import uvicorn
from fastapi import FastAPI
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect
from websockets.typing import Origin

from app.common.clock import RealClock
from app.config import Config
from app.e4_monitoring import hub as hub_module
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import Auth
from app.e4_monitoring.hub import PATH, UNAUTHORIZED
from tests.e4.support import CHEAP_DUMMY, Checks, make_account, session_for, until


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """As C-1's main.py will: the hub serves on uvicorn's loop while the app runs."""
    app.state.hub.start(asyncio.get_running_loop())
    yield
    await app.state.hub.stop()


@pytest.fixture
def served(db, config: Config) -> Iterator[tuple[FastAPI, str]]:
    """The app under uvicorn on a free loopback port; its ws:// URL."""
    clock = RealClock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    install(app, config, clock, auth=Auth(config, clock, dummy_hash=CHEAP_DUMMY, check=Checks()))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on",
                                           ws_max_size=8192,  # section 21's frame cap, as C-1 runs it
                                           ws_per_message_deflate=False))  # no zlib state a socket (D-240), as C-1
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    until(lambda: server.started, 15)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield app, f"ws://127.0.0.1:{port}{PATH}"
    server.should_exit = True
    thread.join(15)
    assert not thread.is_alive()


def test_the_hub_under_uvicorn(served: tuple[FastAPI, str], monkeypatch: pytest.MonkeyPatch):
    """Catches a driver that differs from uvicorn where the hub depends on it: the auth, hello and an event over a
    real socket from a page of the server's own site, a refused token's 4401 reaching the client, a refusal before
    accept seen as HTTP 403, and a page of another site refused so (the security review's finding 3, D-240)."""
    app, url = served
    user_id = make_account()[0]
    own = Origin(f"http://{urlsplit(url).netloc}")
    with connect(url, origin=own, open_timeout=10) as socket:
        socket.send(json.dumps({"type": "auth", "token": session_for(user_id)}))
        hello = json.loads(socket.recv(timeout=10))
        assert (hello["type"], hello["user_id"]) == ("hello", user_id)
        app.state.hub.publish({"type": "job_state", "job_id": 1, "user_id": user_id, "state": "queued", "at": None})
        event = json.loads(socket.recv(timeout=10))
        assert (event["topic"], event["seq"], event["job_id"]) == (f"user:{user_id}", 1, 1)
    with connect(url, open_timeout=10) as socket:
        socket.send(json.dumps({"type": "auth", "token": "A" * 43}))
        with pytest.raises(ConnectionClosed) as closed:
            socket.recv(timeout=10)
    assert closed.value.rcvd is not None and closed.value.rcvd.code == UNAUTHORIZED
    with pytest.raises(InvalidStatus) as foreign:
        connect(url, origin=Origin("http://evil.example"), open_timeout=10)
    assert foreign.value.response.status_code == 403
    monkeypatch.setattr(hub_module, "SOCKETS_MAX", 0)
    with pytest.raises(InvalidStatus) as refused:
        connect(url, open_timeout=10)
    assert refused.value.response.status_code == 403
