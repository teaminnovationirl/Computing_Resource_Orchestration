"""Section 19's uvicorn options (slice C-1b): uvicorn_config() is the one way main() and the tests build the server.
The options as uvicorn loads them, then the ones the edge relies on, on the real uvicorn: a forwarded address is never
trusted (the login throttle and the hub count by the TCP peer), and no Server header names the software."""
from __future__ import annotations

import threading
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from app.edge import uvicorn_config
from tests.system.support import wait_for


def _peer(request: Request) -> PlainTextResponse:
    return PlainTextResponse(request.client.host if request.client is not None else "")


@pytest.fixture
def peer_url() -> Iterator[str]:
    """A one-route app that answers the address it sees, under uvicorn_config() on a loopback port."""
    server = uvicorn.Server(uvicorn_config(Starlette(routes=[Route("/peer", _peer)]), host="127.0.0.1", port=0))
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    wait_for(lambda: server.started or not thread.is_alive(), 30, "the server's startup")
    assert server.started
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/peer"
    server.should_exit = True
    thread.join(30)
    assert not thread.is_alive()


def test_the_options_as_uvicorn_loads_them():
    """Catches a changed option: the standard library's event loop (on Linux "auto" is uvloop, which no test here
    runs), uvicorn's protocol classes named (C-1a swaps its own in), no forwarded headers, the 8 KiB frame cap without
    compression, the lifespan on, logging left to the app, no access log and no Server header, keepalive 5 s, pings
    every 20 s and 10 s of grace at a stop."""
    config = uvicorn_config(Starlette(), host="127.0.0.1", port=0)
    config.load()
    assert config.loop == "asyncio"
    factory = config.get_loop_factory()
    assert factory is not None
    loop = factory()
    try:
        assert type(loop).__module__.partition(".")[0] == "asyncio", type(loop)
    finally:
        loop.close()
    assert config.http_protocol_class is HttpToolsProtocol
    assert config.ws_protocol_class is WebSocketsSansIOProtocol
    assert (config.proxy_headers, config.ws_max_size, config.ws_per_message_deflate) == (False, 8192, False)
    assert (config.lifespan, config.log_config, config.access_log, config.server_header) == ("on", None, False, False)
    assert (config.timeout_keep_alive, config.ws_ping_interval, config.ws_ping_timeout) == (5, 20.0, 20.0)
    assert config.timeout_graceful_shutdown == 10


def test_a_forwarded_address_from_loopback_is_not_trusted(peer_url: str):
    """Catches proxy headers left on: uvicorn trusts them from 127.0.0.1 by default, so one script on the server
    could give every request another address and pass the per-address limits (section 19)."""
    reply = httpx.get(peer_url, headers={"X-Forwarded-For": "10.9.9.9", "X-Forwarded-Proto": "https"})
    assert reply.status_code == 200
    assert reply.text == "127.0.0.1"
    assert "server" not in reply.headers
