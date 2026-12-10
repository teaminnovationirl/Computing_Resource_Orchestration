"""scripts/demo_burst.py (D-301): the students step on the system database, existing students skipped; the run step as
its command, `python -m scripts.demo_burst run`, in a child process whose environment names a dead proxy, against the
real server on FakeRunner with 3 Run slots: every Run accepted and released, three admitted only after a release;
a stub server for the 429 and 503 retries; bad arguments refused before any request. Neither the password nor
anything shaped like a session token is ever printed."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

import bcrypt
import pytest

from app.common.db import tx
from scripts import capacity, demo_burst
from tests.helpers import ROOT
from tests.system.support import Served, SysDb, finished, history, pool_on, settled_invariants, wait_for

pytestmark = pytest.mark.system
PASSWORD: Final = "burst-pass-1"  # noqa: S105 (the test's own demo students)
CHEAP_COST: Final = 4
TOKEN_SHAPED: Final = re.compile(r"[A-Za-z0-9_-]{32,}")
DEAD_PROXY: Final = "http://127.0.0.1:9"  # nothing listens there: a run that takes the environment's proxy fails
PROXY_NAMES: Final = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
SLOTS: Final = [capacity.Row("cpu", None, 3400), capacity.Row("ram", None, 8192)]  # 3,060 millicores free: 3 Runs
STUB_TOKEN: Final = "stub-token"  # noqa: S105 (the stub server's own)


def demo_ids(count: int) -> list[str]:
    return [f"01FE24BCS{903 + k}" for k in range(count)]


def accounts(url: str, ids: list[str]) -> dict[str, tuple[str, str]]:
    with pool_on(url), tx("E4") as t:
        rows = t.execute("SELECT user_id, role, password_hash FROM users WHERE user_id = ANY(%s)", (ids,)).fetchall()
    return {user_id: (role, hashed) for user_id, role, hashed in rows}


def run_burst(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items()
           if name != "BURST_PASSWORD" and name.lower() not in PROXY_NAMES}
    env.update(HTTP_PROXY=DEAD_PROXY, http_proxy=DEAD_PROXY, BURST_PASSWORD=PASSWORD)
    return subprocess.run([sys.executable, "-m", "scripts.demo_burst", "run", "--url", url, *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180, check=False)


def test_the_students_step_skips_those_that_exist(sysdb: SysDb, capsys: pytest.CaptureFixture[str]):
    env = {"DATABASE_URL": sysdb.app_url, "BURST_PASSWORD": PASSWORD}
    assert demo_burst.main(["students", "--count", "3"], env=env, cost=CHEAP_COST) == 0
    first = accounts(sysdb.app_url, demo_ids(5))
    assert sorted(first) == demo_ids(3)
    assert demo_burst.main(["students", "--count", "5"], env=env, cost=CHEAP_COST) == 0
    made = accounts(sysdb.app_url, demo_ids(6))
    assert sorted(made) == demo_ids(5)
    assert all(made[user_id] == first[user_id] for user_id in demo_ids(3)), "an existing student was written again"
    assert {role for role, _ in made.values()} == {"student"}
    assert bcrypt.checkpw(PASSWORD.encode(), made[demo_ids(5)[-1]][1].encode())
    out = capsys.readouterr()
    assert "3 of the 5 demo students exist" in out.out, out.out
    assert PASSWORD not in out.out + out.err and sysdb.app_url not in out.out + out.err


def test_the_burst_fills_the_slots_and_each_release_admits_the_next(serve: Callable[..., Served], sysdb: SysDb):
    capacity.write(sysdb.app_url, SLOTS)
    env = {"DATABASE_URL": sysdb.app_url, "BURST_PASSWORD": PASSWORD}
    assert demo_burst.main(["students", "--count", "6"], env=env, cost=CHEAP_COST) == 0
    served = serve()
    done = run_burst(served.url, "--students", "6", "--hold", "1")
    assert (done.returncode, done.stderr) == (0, ""), done.stdout + done.stderr
    assert "3 Runs fit now: sending 6." in done.stdout, done.stdout
    lines = [line for line in done.stdout.splitlines() if line.startswith("run ")]
    assert len(lines) == 6 and all(": accepted, job " in line for line in lines), done.stdout
    assert [line.split(", ")[1].split(")")[0] for line in lines] == ["C", "C++", "Java", "Python", "C", "C++"]
    assert done.stdout.rstrip().endswith("6 of 6 Runs accepted."), done.stdout
    assert PASSWORD not in done.stdout and not TOKEN_SHAPED.search(done.stdout)
    jobs = [int(line.rsplit(" ", 1)[1]) for line in lines]
    wait_for(lambda: all(finished(job) for job in jobs), 120, "every Run released")
    moves = {job: history(job) for job in jobs}
    first_release = min(at for job in jobs for state, at in moves[job] if state == "released")
    admitted = [next(at for state, at in moves[job] if state == "admitted") for job in jobs]
    assert sum(at > first_release for at in admitted) >= 3, moves  # 3 slots: three Runs waited for a release
    served.stop()
    settled_invariants(sysdb.app_url)


@contextmanager
def stub(answers: dict[str, list[tuple[int, Any, dict[str, str]]]]) -> Iterator[tuple[str, list[str]]]:
    """A server answering each route from its list in turn, the last answer again once the list is used up; the
    routes heard, in order."""
    heard: list[str] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            route = f"{self.command} {self.path}"
            with lock:
                heard.append(route)
                replies = answers[route]
                status, body, headers = replies.pop(0) if len(replies) > 1 else replies[0]
            data = json.dumps(body).encode()
            self.send_response(status)
            for name, value in {**headers, "Content-Type": "application/json", "Content-Length": str(len(data))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _answer

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", heard
    finally:
        server.shutdown()
        server.server_close()


LOGIN: Final = (200, {"token": STUB_TOKEN, "role": "student", "user_id": "01FE24BCS903"}, {})
BUSY_503: Final = (503, {"error": "the server is busy: try again"}, {"Retry-After": "0"})
BUSY_429: Final = (429, {"error": "the server is busy: try again"}, {"Retry-After": "0"})
ACCEPTED: Final = (201, {"job_id": 77, "state": "queued", "need_class": 3}, {})


def test_429_and_503_are_retried_after_retry_after_at_most_5_times(capsys: pytest.CaptureFixture[str]):
    argv = ["run", "--runs", "1", "--students", "1", "--hold", "1"]
    busy_then_accepted = {"POST /api/auth/login": [BUSY_429, LOGIN], "POST /api/jobs": [BUSY_503, BUSY_503, ACCEPTED]}
    with stub(busy_then_accepted) as (url, heard):
        assert demo_burst.main([*argv, "--url", url], env={"BURST_PASSWORD": PASSWORD}) == 0
    assert heard == ["POST /api/auth/login"] * 2 + ["POST /api/jobs"] * 3
    with stub({"POST /api/auth/login": [LOGIN], "POST /api/jobs": [BUSY_503]}) as (url, heard):
        assert demo_burst.main([*argv, "--url", url], env={"BURST_PASSWORD": PASSWORD}) == 1
    assert heard.count("POST /api/jobs") == 6  # the first and 5 retries
    out = capsys.readouterr().out
    assert "answered 503: the server is busy: try again" in out and out.rstrip().endswith("0 of 1 Runs accepted.")
    assert PASSWORD not in out and STUB_TOKEN not in out


def test_a_409_is_reported_and_skipped():
    with stub({"POST /api/auth/login": [LOGIN],
               "POST /api/jobs": [(409, {"error": "you already have a code job", "job_id": 5}, {})]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url, "--runs", "1", "--students", "1"],
                               env={"BURST_PASSWORD": PASSWORD}) == 1
    assert heard.count("POST /api/jobs") == 1


@pytest.mark.parametrize("argv", [["--runs", "7", "--students", "6"], ["--runs", "61"], ["--students", "61"],
                                  ["--hold", "0"], ["--hold", "5"], ["--runs", "x"]])
def test_bad_arguments_are_refused_before_any_request(argv: list[str]):
    with stub({}) as (url, heard):
        try:
            code = demo_burst.main(["run", "--url", url, *argv], env={"BURST_PASSWORD": PASSWORD})
        except SystemExit as exc:  # argparse's own refusal
            code = exc.code
    assert code == 2 and heard == []


def test_no_password_or_a_url_of_another_scheme_is_refused(capsys: pytest.CaptureFixture[str]):
    with stub({}) as (url, heard):
        assert demo_burst.main(["run", "--url", url], env={}) == 2
        assert demo_burst.main(["run", "--url", "file:///etc/passwd"], env={"BURST_PASSWORD": PASSWORD}) == 2
        assert demo_burst.main(["students"], env={"DATABASE_URL": "postgresql://x@127.0.0.1:9/x"}) == 2
    assert heard == []
    err = capsys.readouterr().err
    assert "BURST_PASSWORD" in err and "--url must be" in err and PASSWORD not in err
    with pytest.raises(SystemExit):
        demo_burst.main(["students", "--count", "61"], env={"BURST_PASSWORD": PASSWORD})
