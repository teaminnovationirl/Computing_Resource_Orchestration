"""scripts/demo_burst.py (D-301): the students step on the system database, existing students skipped; the run step as
its command, `python -m scripts.demo_burst run`, in a child process whose environment names a dead proxy, against the
real server on FakeRunner with 3 Run slots: every Run accepted and released, three admitted only after a release;
a stub server for the 429 and 503 retries, the waits asked for, the answers that are no answer and the students who
cannot log in; bad arguments refused before any request. Neither the password nor anything shaped like a session token
is ever printed."""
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
from app.e4_monitoring.auth import CHECKS_AT_ONCE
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
    fresh = capsys.readouterr().out
    assert "Wrote 3 demo students; 01FE24BCS903 to 01FE24BCS905 can log in with BURST_PASSWORD." in fresh, fresh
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
    assert "Wrote 2 demo students; the 3 that existed keep the password they were made with." in out.out, out.out
    assert "can log in" not in out.out, "the password of those that existed was not checked"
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


Reply = tuple[int, Any, dict[str, str]] | bytes  # bytes go out as they are, whether HTTP or not


@contextmanager
def stub(answers: dict[str, list[Reply]],
         hold: Callable[[str], None] = lambda route: None) -> Iterator[tuple[str, list[str]]]:
    """A server answering each route from its list in turn, the last answer again once the list is used up; the
    routes heard, in order. hold(route) is called before each answer."""
    heard: list[str] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            route = f"{self.command} {self.path}"
            with lock:
                heard.append(route)
                replies = answers[route]
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
            hold(route)
            if isinstance(reply, bytes):
                self.wfile.write(reply)
                return
            status, body, headers = reply
            data = json.dumps(body).encode()
            self.send_response(status)
            every = {**headers, "Content-Type": "application/json", "Content-Length": str(len(data))}
            for name, value in every.items():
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


class NoWait:
    """A clock that waits for nothing and keeps what it was asked to wait."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return 0.0

    def time(self) -> float:
        return 0.0

    def wait(self, event: threading.Event, timeout: float) -> bool:
        self.waits.append(timeout)
        return False


LOGIN: Final[Reply] = (200, {"token": STUB_TOKEN, "role": "student", "user_id": "01FE24BCS903"}, {})
BUSY_503: Final[Reply] = (503, {"error": "the server is busy: try again"}, {"Retry-After": "0"})
BUSY_429: Final[Reply] = (429, {"error": "the server is busy: try again"}, {"Retry-After": "0"})
ACCEPTED: Final[Reply] = (201, {"job_id": 77, "state": "queued", "need_class": 3}, {})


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


def test_a_409_is_reported_and_skipped(capsys: pytest.CaptureFixture[str]):
    with stub({"POST /api/auth/login": [LOGIN],
               "POST /api/jobs": [(409, {"error": "you already have a code job", "job_id": 5}, {})]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url, "--runs", "1", "--students", "1"],
                               env={"BURST_PASSWORD": PASSWORD}) == 1
    assert heard.count("POST /api/jobs") == 1
    out = capsys.readouterr().out
    assert "run 1 (01FE24BCS903, C): skipped, answered 409: you already have a code job (job 5)\n" in out, out


def test_a_retry_waits_for_retry_after_and_up_to_half_a_second_more():
    """Catches a busy server asked again at once: 2 s as it says, 1 s when it says nothing that is a number."""
    busy: list[Reply] = [(503, {"error": "busy"}, headers) for headers in ({"Retry-After": "2"}, {},
                         {"Retry-After": "soon"}, {"Retry-After": "\u00b2"}, {"Retry-After": "9" * 5000})]
    clock = NoWait()
    with stub({"POST /api/auth/login": [LOGIN], "POST /api/jobs": [*busy, ACCEPTED]}) as (url, _):
        assert demo_burst.main(["run", "--url", url, "--runs", "1", "--students", "1"],
                               env={"BURST_PASSWORD": PASSWORD}, clock=clock) == 0
    assert len(clock.waits) == 5, clock.waits
    for least, wait in zip([2, 1, 1, 1, 1], clock.waits, strict=True):
        assert least <= wait <= least + 0.5, clock.waits


def test_a_long_wait_is_reported_and_not_waited_for(capsys: pytest.CaptureFixture[str]):
    """Catches a terminal silent for minutes: after five wrong passwords the login throttle asks for 60 to 300 s."""
    throttled: Reply = (429, {"error": "too many failed logins: try again later"}, {"Retry-After": "300"})
    clock = NoWait()
    with stub({"POST /api/auth/login": [throttled]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url], env={"BURST_PASSWORD": PASSWORD}, clock=clock) == 1
    assert (heard, clock.waits) == (["POST /api/auth/login"], [])
    assert capsys.readouterr().out == ("01FE24BCS903: login answered 429: too many failed logins: try again later "
                                       "(it asks to wait 300 s). No Run was sent.\n")


@pytest.mark.parametrize("reply", [
    b"SSH-2.0-OpenSSH_9.6\r\n",
    b"HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab",
    b"HTTP/1.1 500 Oops\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab",
    b"HTTP/1.1 201 Created\r\n\r\n" + b"[" * 60000,
    b"",
], ids=["no HTTP", "an answer cut short", "an error cut short", "JSON nested too deep", "closed without a word"])
def test_an_answer_that_is_none_costs_only_its_own_run(reply: bytes, capsys: pytest.CaptureFixture[str]):
    """Catches a traceback in place of the summary: the burst's other Runs were sent, and their lines must come."""
    with stub({"POST /api/auth/login": [LOGIN], "POST /api/jobs": [reply, ACCEPTED]}) as (url, _):
        assert demo_burst.main(["run", "--url", url, "--runs", "3", "--students", "3"],
                               env={"BURST_PASSWORD": PASSWORD}, clock=NoWait()) == 1
    out = capsys.readouterr().out
    assert len([line for line in out.splitlines() if line.startswith("run ")]) == 3, out
    assert out.count(": accepted, job 77\n") == 2 and out.endswith("2 of 3 Runs accepted.\n"), out


def test_a_token_no_header_may_hold_is_no_traceback(capsys: pytest.CaptureFixture[str]):
    """Catches urllib's own error, whose text holds the Authorization header."""
    login: Reply = (200, {"token": STUB_TOKEN + "\r\nX: y"}, {})
    with stub({"POST /api/auth/login": [login]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url, "--runs", "1", "--students", "1"],
                               env={"BURST_PASSWORD": PASSWORD}) == 1
    out = capsys.readouterr().out
    assert heard == ["POST /api/auth/login"] and STUB_TOKEN not in out and "0 of 1 Runs accepted." in out


def test_the_servers_error_text_is_one_short_printable_line(capsys: pytest.CaptureFixture[str]):
    """Catches a text that moves the terminal's cursor, colours it or fills it."""
    refused: Reply = (400, {"error": "bad\x1b[2J\nsecond" + "x" * 5000}, {})
    with stub({"POST /api/auth/login": [LOGIN], "POST /api/jobs": [refused]}) as (url, _):
        assert demo_burst.main(["run", "--url", url, "--runs", "1", "--students", "1"],
                               env={"BURST_PASSWORD": PASSWORD}) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and lines[0].startswith("run 1 (01FE24BCS903, C): answered 400: bad[2Jsecondxxx"), lines
    assert all(line.isprintable() and len(line) < 300 for line in lines)


def test_an_answer_over_the_cap_is_not_taken(capsys: pytest.CaptureFixture[str]):
    long: Reply = (200, {"token": STUB_TOKEN, "more": "x" * demo_burst.ANSWER_MAX}, {})
    with stub({"POST /api/auth/login": [long]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url], env={"BURST_PASSWORD": PASSWORD}) == 1
    assert heard == ["POST /api/auth/login"] and "No Run was sent." in capsys.readouterr().out


def test_no_server_at_the_url_is_said(capsys: pytest.CaptureFixture[str]):
    with stub({}) as (url, _):
        pass  # its port is closed again
    assert demo_burst.main(["run", "--url", url], env={"BURST_PASSWORD": PASSWORD}) == 1
    assert capsys.readouterr().out == "01FE24BCS903: login did not answer. No Run was sent.\n"


def test_a_student_who_cannot_log_in_costs_only_their_own_run(capsys: pytest.CaptureFixture[str]):
    refused: Reply = (401, {"error": "wrong user_id or password"}, {})
    with stub({"POST /api/auth/login": [LOGIN, refused, LOGIN], "POST /api/jobs": [ACCEPTED]}) as (url, heard):
        assert demo_burst.main(["run", "--url", url, "--runs", "3", "--students", "3"],
                               env={"BURST_PASSWORD": PASSWORD}) == 1
    out = capsys.readouterr().out
    assert heard.count("POST /api/jobs") == 2 and out.count(": accepted, job 77\n") == 2, out
    assert out.count(": not sent, login answered 401: wrong user_id or password\n") == 1, out
    assert out.endswith("2 of 3 Runs accepted.\n"), out


def test_no_more_logins_at_once_than_the_server_checks():
    """Catches every login sent at once: the server checks CHECKS_AT_ONCE passwords at a time, and the others would
    wait for a slot or be answered 429. Each login waits here until one more than that is in progress, or 0.3 s."""
    now = most = 0
    more = threading.Condition()

    def hold(route: str) -> None:
        nonlocal now, most
        if not route.endswith("/login"):
            return
        with more:
            now += 1
            most = max(most, now)
            more.notify_all()
            more.wait_for(lambda: most > CHECKS_AT_ONCE, 0.3)
            now -= 1

    with stub({"POST /api/auth/login": [LOGIN], "POST /api/jobs": [ACCEPTED]}, hold) as (url, heard):
        assert demo_burst.main(["run", "--url", url, "--runs", "9", "--students", "9"],
                               env={"BURST_PASSWORD": PASSWORD}) == 0
    assert heard.count("POST /api/auth/login") == 9 and most <= CHECKS_AT_ONCE, most


@pytest.mark.parametrize(("rows", "fit"), [
    ([{"kind": "cpu", "free": 5400}, {"kind": "ram", "free": 6227}], 5),
    ([{"kind": "cpu", "free": 5400}, {"kind": "ram", "free": 1100}], 2),
    ([{"kind": "cpu", "free": 999}, {"kind": "ram", "free": 6227}], 0),
    ([{"kind": "cpu", "free": 5400}], 0),
    ({"error": "no rows"}, 0),
    (None, 0),
])
def test_the_runs_that_fit_are_the_smaller_of_cpu_and_memory(rows: Any, fit: int):
    assert demo_burst.fits(rows) == fit


@pytest.mark.parametrize("argv", [["--runs", "7", "--students", "6"], ["--runs", "61"], ["--students", "61"],
                                  ["--hold", "0"], ["--hold", "5"], ["--runs", "x"]])
def test_bad_arguments_are_refused_before_any_request(argv: list[str]):
    with stub({}) as (url, heard):
        try:
            code = demo_burst.main(["run", "--url", url, *argv], env={"BURST_PASSWORD": PASSWORD})
        except SystemExit as exc:  # argparse's own refusal
            code = exc.code
    assert code == 2 and heard == []


@pytest.mark.parametrize("url", ["127.0.0.1:8000", "http://", "http://127.0.0.1:80a0", "http://127.0.0.1:80000",
                                 "http://[::1", "ftp://127.0.0.1:8000"])
def test_a_mistyped_url_is_a_usage_error(url: str, capsys: pytest.CaptureFixture[str]):
    assert demo_burst.main(["run", "--url", url], env={"BURST_PASSWORD": PASSWORD}) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err == "demo_burst: --url must be http://HOST:PORT or https://HOST:PORT\n"


def test_a_password_that_is_a_students_id_is_refused(capsys: pytest.CaptureFixture[str]):
    env = {"DATABASE_URL": "postgresql://x@127.0.0.1:9/x", "BURST_PASSWORD": "01FE24BCS904"}
    assert demo_burst.main(["students", "--count", "3"], env=env) == 2
    assert "must not be a demo student's user_id" in capsys.readouterr().err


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
