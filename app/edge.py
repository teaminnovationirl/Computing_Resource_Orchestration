"""The edge (PRODUCT_SPEC section 19, plan 12.1): uvicorn's options in one place. main() and every test that runs the
real server build uvicorn only through uvicorn_config(), so the options the tests check are the ones the lab PC runs.
The event loop is the standard library's on every OS, never uvloop, which uvicorn[standard] installs on Linux: the tests
run Windows' Proactor loop and the lab PC Linux's selector loop, whose transports C-4 checks on Linux.

C-1b names uvicorn's own protocol classes; C-1a swaps its bounded subclasses in at HTTP and WS (D-253, D-255). Until
then slow connections, a WebSocket ping flood and answers a peer never reads have no bound at the edge (D-253's known
gaps).
"""
from __future__ import annotations

from typing import Final

import uvicorn
from starlette.types import ASGIApp

LOOP: Final = "asyncio"            # the standard library's ("auto" picks uvloop on Linux): a proposal, C-1b's review
HTTP: Final = "httptools"          # uvicorn's HttpToolsProtocol (what "auto" picks); C-1a: its CappedHttp
WS: Final = "websockets-sansio"    # uvicorn's WebSocketsSansIOProtocol (what "auto" picks); C-1a: its CappedWebSockets
WS_MAX_SIZE: Final = 8192          # a frame past 8 KiB closes the socket before the hub's 4 KiB check (D-237)
KEEPALIVE_S: Final = 5             # an idle kept-alive connection closes after 5 s (uvicorn's default, named)
WS_PING_S: Final = 20.0            # uvicorn pings each socket every 20 s and drops it without a pong in 20 s more
WS_PING_TIMEOUT_S: Final = 20.0
GRACEFUL_S: Final = 10             # requests still running at a stop get 10 s, then the lifespan's shutdown runs


def uvicorn_config(app: ASGIApp, *, host: str, port: int) -> uvicorn.Config:
    """Section 19's options. No proxy stands in front (C-1's guidance 1), so forwarded headers are never trusted: the
    TCP peer is the address that the login throttle and the hub count by. No compression of WebSocket frames (D-237),
    no access log (a request is logged by the app when it matters), no Server header. log_config None leaves logging
    to app.common.logging.configure(), which the lifespan's startup calls; lifespan "on" makes a failed startup stop
    the server, with exit code 3, before the port is bound."""
    return uvicorn.Config(app, host=host, port=port, loop=LOOP, http=HTTP, ws=WS, lifespan="on", log_config=None,
                          access_log=False, server_header=False, proxy_headers=False, ws_max_size=WS_MAX_SIZE,
                          ws_per_message_deflate=False, ws_ping_interval=WS_PING_S, ws_ping_timeout=WS_PING_TIMEOUT_S,
                          timeout_keep_alive=KEEPALIVE_S, timeout_graceful_shutdown=GRACEFUL_S)
