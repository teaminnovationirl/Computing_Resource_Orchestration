"""scripts/smoke.py against the real server on FakeRunner (slice C-1b), run as its command, `python -m scripts.smoke`,
in a child process: its five steps pass for a student; a wrong password stops it at step 1 with exit 1; a missing
SMOKE_PASSWORD or a URL of another scheme is exit 2. Neither the password nor anything shaped like a session token is
ever printed."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Final

import pytest

from scripts import smoke
from tests.e4.support import make_accounts
from tests.helpers import ROOT
from tests.system.support import Served, SysDb, settled_invariants

pytestmark = pytest.mark.system
STEPS: Final = ["1 login", "2 hub", "3 submit", "4 events", "5 result", "smoke"]
TOKEN_SHAPED: Final = re.compile(r"[A-Za-z0-9_-]{32,}")  # login's tokens are token_urlsafe(32): 43 such characters
DEAD_PROXY: Final = "http://127.0.0.1:9"  # nothing listens there: a run that takes the environment's proxy fails
PROXY_NAMES: Final = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
TEST_TOKEN: Final = "t0ken"  # noqa: S105 (sent only to the test's own local servers)


def run_smoke(url: str, user: str, password: str | None) -> subprocess.CompletedProcess[str]:
    """The command in a child process whose environment names a proxy, which it must not use: the password and the
    token go to --url alone (C-1b's security review, finding 7)."""
    env = {name: value for name, value in os.environ.items()
           if name != "SMOKE_PASSWORD" and name.lower() not in PROXY_NAMES}
    env.update(HTTP_PROXY=DEAD_PROXY, http_proxy=DEAD_PROXY)
    if password is not None:
        env["SMOKE_PASSWORD"] = password
    return subprocess.run([sys.executable, "-m", "scripts.smoke", "--url", url, "--user", user], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180, check=False)


def test_the_smoke_run_passes_its_five_steps_and_prints_no_secret(serve: Callable[..., Served], sysdb: SysDb):
    served = serve()
    [(user_id, password)] = make_accounts(1)
    done = run_smoke(served.url + "/", user_id, password)
    assert (done.returncode, done.stderr) == (0, ""), done.stderr
    assert [line.split(":")[0] for line in done.stdout.splitlines()] == STEPS
    assert "4 events: ok, " in done.stdout and done.stdout.rstrip().endswith("every step passed")
    assert password not in done.stdout and not TOKEN_SHAPED.search(done.stdout)
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_wrong_password_stops_at_login_and_bad_settings_are_refused(serve: Callable[..., Served], sysdb: SysDb):
    served = serve()
    [(user_id, password)] = make_accounts(1)
    wrong = "not-" + password
    done = run_smoke(served.url, user_id, wrong)
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.startswith("smoke failed at step 1 login: POST /api/auth/login answered 401"), done.stderr
    assert password not in done.stderr and wrong not in done.stderr
    unset = run_smoke(served.url, user_id, None)
    assert (unset.returncode, unset.stdout) == (2, "") and "SMOKE_PASSWORD" in unset.stderr
    elsewhere = run_smoke("file:///etc/passwd", user_id, password)
    assert (elsewhere.returncode, elsewhere.stdout) == (2, "") and "--url must be" in elsewhere.stderr
    assert password not in unset.stderr + elsewhere.stderr
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_redirect_is_an_answer_never_followed():
    """Catches urllib following a redirect with the Authorization header to whatever host it names (C-1b's security
    review, finding 7): the smoke run stops at the 3xx, and the other host hears nothing. No server of ours runs."""
    reached: list[str] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            reached.append(self.headers.get("Authorization") or "")
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    elsewhere = HTTPServer(("127.0.0.1", 0), Elsewhere)

    class Moving(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_port}/taken")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    moving = HTTPServer(("127.0.0.1", 0), Moving)
    for server in (elsewhere, moving):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(smoke.StepFailed, match="GET /api/jobs/1/run answered 302"):
            smoke._request(f"http://127.0.0.1:{moving.server_port}", "GET", "/api/jobs/1/run", token=TEST_TOKEN)
    finally:
        for server in (elsewhere, moving):
            server.shutdown()
            server.server_close()
    assert reached == []
