"""A smoke run against a running server (slice C-1b): one student's Run through the HTTP API and the live hub, as a page
makes it.

    python -m scripts.smoke --url http://127.0.0.1:8011 --user USER     (from the repository root)

The password comes from the SMOKE_PASSWORD variable, so it is never on the command line; neither it nor the session's
token is ever printed. The steps, one line each:

    1 login   POST /api/auth/login
    2 hub     WS /ws/events: the auth message, then hello
    3 submit  POST /api/jobs: a code_run of a C program that echoes its input (FakeRunner's echo marker, and a real
              program for Docker), input_1 "hello"
    4 events  the job's job_state events until released: in the lifecycle's order, completed among them (the hub may
              replace a waiting state with a newer one, so not every state need arrive)
    5 result  GET /api/jobs/{id}/run: input 1's stdout is "hello"

Exit 0 when every step passed; 1 when one failed, naming it; 2 for a bad argument or a missing SMOKE_PASSWORD. No proxy
from the environment or the registry is used, and a redirect is an answer, never followed, so the password and the token
go to --url alone.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from http.client import HTTPMessage
from typing import IO, Any, Final
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, connect

LIFECYCLE: Final = ("queued", "admitted", "allocated", "running", "completed", "released")
SOURCE: Final = (b"// fake: echo\n#include <stdio.h>\n"
                 b"int main(void) { int c; while ((c = getchar()) != EOF) putchar(c); return 0; }\n")
INPUT: Final = b"hello\n"
HTTP_S: Final = 30.0  # each request's timeout
EVENTS_S: Final = 120.0  # the job's whole run, queued to released


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer (an HTTPError), never followed: urllib would carry the Authorization header to any host
    it names."""

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage,
                         newurl: str) -> urllib.request.Request | None:
        return None


# C-1b's security review, finding 7: urlopen's opener takes proxies from the environment or the registry and follows
# redirects; this one does neither.
_OPENER: Final = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())


class StepFailed(Exception):
    """A step's check failed; the message names what was seen, never a password or a token."""


def _request(url: str, method: str, path: str, *, token: str | None = None, body: bytes | None = None,
             content_type: str | None = None) -> dict[str, Any]:
    """One request; its JSON answer. StepFailed for any status but 2xx, with the server's error text."""
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if content_type is not None:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url + path, data=body, headers=headers, method=method)  # noqa: S310 (http only)
    try:
        with _OPENER.open(request, timeout=HTTP_S) as reply:  # the scheme is checked in main
            answer: dict[str, Any] = json.loads(reply.read())
            return answer
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read()).get("error")
        except (ValueError, AttributeError):
            error = None
        raise StepFailed(f"{method} {path} answered {exc.code}" + (f": {error}" if error else "")) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise StepFailed(f"{method} {path} failed: {type(exc).__name__}") from None


def _multipart(fields: Sequence[tuple[str, str]], files: Sequence[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    """A multipart/form-data body, the text fields first, as a page sends it; (body, content type)."""
    boundary = secrets.token_hex(16)
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, filename, data in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                     f"Content-Type: text/plain\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _hub(socket: ClientConnection, token: str) -> None:
    socket.send(json.dumps({"type": "auth", "token": token}))
    hello = json.loads(socket.recv(timeout=HTTP_S))
    if hello.get("type") != "hello":
        raise StepFailed(f"the hub's first message was {hello.get('type')!r}, not hello")


def _events(socket: ClientConnection, job_id: int) -> list[str]:
    """The job's states as the hub sends them, until released; pings answered."""
    states: list[str] = []
    deadline = time.monotonic() + EVENTS_S
    while "released" not in states:
        left = deadline - time.monotonic()
        if left <= 0:
            raise StepFailed(f"no release within {EVENTS_S:.0f} s; states so far: {' '.join(states) or 'none'}")
        try:
            message = json.loads(socket.recv(timeout=left))
        except TimeoutError:
            continue
        if message.get("type") == "ping":
            socket.send(json.dumps({"type": "pong"}))
        elif message.get("type") == "job_state" and message.get("job_id") == job_id:
            states.append(str(message.get("state")))
    places = [LIFECYCLE.index(state) if state in LIFECYCLE else -1 for state in states]
    if -1 in places or places != sorted(set(places)) or "completed" not in states:
        raise StepFailed(f"the states came as {' '.join(map(str, states))}")
    return states


def _result(answer: dict[str, Any]) -> None:
    runs = answer.get("runs") or []
    first = next((run for run in runs if run.get("k") == 1), None)
    if first is None or first.get("stdout") != INPUT.decode():
        shown = None if first is None else first.get("stdout")
        raise StepFailed(f"input 1's stdout was {shown!r}, not {INPUT.decode()!r}")


def smoke(url: str, user: str, password: str) -> None:
    """The five steps in order; StepFailed (with the step's number and name) at the first that fails."""
    step = "1 login"
    try:
        login = json.dumps({"user_id": user, "password": password}).encode()
        token = str(_request(url, "POST", "/api/auth/login", body=login, content_type="application/json")["token"])
        print(f"{step}: ok")
        step = "2 hub"
        parts = urlsplit(url)
        ws_url = f"{'wss' if parts.scheme == 'https' else 'ws'}://{parts.netloc}/ws/events"
        with connect(ws_url, open_timeout=HTTP_S, proxy=None) as socket:  # websockets' default takes the system's
            _hub(socket, token)
            print(f"{step}: ok")
            step = "3 submit"
            body, content_type = _multipart([("workload_type", "code_run")],
                                            [("source", "echo.c", SOURCE), ("input_1", "input_1.txt", INPUT)])
            job_id = int(_request(url, "POST", "/api/jobs", token=token, body=body, content_type=content_type)["job_id"])
            print(f"{step}: ok, job {job_id}")
            step = "4 events"
            print(f"{step}: ok, {' '.join(_events(socket, job_id))}")
        step = "5 result"
        _result(_request(url, "GET", f"/api/jobs/{job_id}/run", token=token))
        print(f"{step}: ok, input 1 echoed")
    except StepFailed as exc:
        raise StepFailed(f"{step}: {exc}") from None
    # The hub's connection failing, or an answer of another shape: the step and the error's kind, nothing it quotes.
    except (OSError, WebSocketException, ValueError, KeyError, TypeError) as exc:
        raise StepFailed(f"{step}: {type(exc).__name__}") from None


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.smoke",
                                     description="One student's Run through the HTTP API and the live hub.")
    parser.add_argument("--url", required=True, help="the server, as http://HOST:PORT")
    parser.add_argument("--user", required=True, help="a student's user_id; the password comes from SMOKE_PASSWORD")
    args = parser.parse_args(argv)
    url = str(args.url).rstrip("/")
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
        print("smoke: --url must be http://HOST:PORT or https://HOST:PORT", file=sys.stderr)
        return 2
    password = env.get("SMOKE_PASSWORD")
    if not password:
        print("smoke: set SMOKE_PASSWORD to the user's password", file=sys.stderr)
        return 2
    try:
        smoke(url, args.user, password)
    except StepFailed as exc:
        print(f"smoke failed at step {exc}", file=sys.stderr)
        return 1
    print("smoke: every step passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
