"""The review's burst (D-301): demo students, then their Runs all at once, so the monitor shows the CPU bar filling
until no further Run fits, the queue in order and each release admitting the next.

    python -m scripts.demo_burst students [--count N]                                  (from the repository root)
    python -m scripts.demo_burst run --url URL [--runs N] [--students N] [--hold S]

students makes the demo students 01FE24BCS903 onward (N 1 to COUNT_MAX 60, default 40), each with the password in
BURST_PASSWORD, through scripts.add_users' functions; students that exist already are skipped and keep their password,
so it can run again. It needs DATABASE_URL, as add_users does.

run logs in the first N demo students, CHECKS_AT_ONCE at a time, then sends their N Runs at once from
SUBMIT_WAITERS_MAX threads: C, C++, Java and Python in turn, each sleeping S s (1 to 4, default 3, under C's 5 s an
input) and then printing a line, with FakeRunner's markers as comments, so the tests run the same programs. N defaults
to 3 times the Runs that fit now (the smaller of free CPU over 1,000 millicores and free RAM over 512 MiB, from GET
/api/resources), at most --students (how many the students step made, default 40) and RUNS_MAX 60. A 429 or 503 is
retried after its Retry-After plus up to 0.5 s, at most RETRIES_MAX 5 times, but one that asks for over WAIT_MAX_S 10 s
is reported, not waited for; a 409 (that student's Run of an earlier burst still active) is reported and skipped.

One line a Run, then a summary. Exit 0 when every Run was accepted; 1 otherwise; 2 for a bad argument or setting, or no
BURST_PASSWORD. The opener is smoke.py's: no proxy from the environment or the registry, and a redirect is an answer,
never followed (D-259). Answers are read up to ANSWER_MAX 64 KiB, and one that is no HTTP or no JSON costs only its own
request. The password and the tokens are never printed.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.common.clock import Clock, RealClock
from app.common.db import close_pool, init_pool, tx
from app.config import Config
from app.e2_scheduling.service import SUBMIT_WAITERS_MAX
from app.e4_monitoring.auth import BCRYPT_COST, CHECKS_AT_ONCE, PASSWORD_MAX_BYTES
from scripts.add_users import CHECK_S_AT_COST_12, Account, UsersError, hash_accounts, write
from scripts.smoke import OPENER, multipart

PREFIX: Final = "01FE24BCS"
FIRST: Final = 903  # 01FE24BCS903 onward: db/demo.sql has 901 and 902
COUNT_MAX: Final = 60
COUNT_DEFAULT: Final = 40
RUNS_MAX: Final = 60
HOLD_MIN_S: Final = 1
HOLD_MAX_S: Final = 4  # under C's 5 s an input
HOLD_DEFAULT_S: Final = 3
FIT_TIMES: Final = 3  # the default burst: 3 times the Runs that fit now
CPU_A_RUN: Final = 1000  # millicores, every language's
RAM_A_RUN: Final = 512  # MiB, the largest language's (Python)
RETRIES_MAX: Final = 5
JITTER_S: Final = 0.5
WAIT_MAX_S: Final = 10  # a busy server asks for 1 or 2 s; the login throttle for 60 to 300 after five wrong passwords
SECONDS: Final = re.compile(r"[0-9]{1,9}")
ANSWER_MAX: Final = 65536
ERROR_MAX: Final = 200  # characters of the server's error text
HTTP_S: Final = 30.0
EXISTING: Final = 'SELECT upper(user_id COLLATE "C") FROM users WHERE upper(user_id COLLATE "C") = ANY(%s)'
LANGUAGES: Final = ("C", "C++", "Java", "Python")
PROGRAMS: Final = (
    ("prog.c", """// fake: sleep {hold}
// fake: print {line}
#include <stdio.h>
#include <unistd.h>

int main(void) {{
    sleep({hold});
    printf("{line}\\n");
    return 0;
}}
"""),
    ("prog.cpp", """// fake: sleep {hold}
// fake: print {line}
#include <chrono>
#include <iostream>
#include <thread>

int main() {{
    std::this_thread::sleep_for(std::chrono::seconds({hold}));
    std::cout << "{line}" << std::endl;
    return 0;
}}
"""),
    ("Main.java", """// fake: sleep {hold}
// fake: print {line}
public class Main {{
    public static void main(String[] args) throws InterruptedException {{
        Thread.sleep({hold} * 1000L);
        System.out.println("{line}");
    }}
}}
"""),
    ("prog.py", """# fake: sleep {hold}
# fake: print {line}
import time

time.sleep({hold})
print("{line}")
"""),
)
_JITTER: Final = secrets.SystemRandom()


@dataclass(frozen=True)
class Answer:
    status: int  # 0: no answer
    data: Any
    retry_after_s: int | None

    @property
    def error(self) -> str:
        """The status, the server's error text as one printable line, and a wait it asks for that is over WAIT_MAX_S."""
        if self.status == 0:
            return "did not answer"
        said = f"answered {self.status}"
        text = self.data.get("error") if isinstance(self.data, dict) else None
        if isinstance(text, str):
            said += ": " + "".join(ch for ch in text if ch.isprintable())[:ERROR_MAX]
        wait = self.retry_after_s or 0
        return said + (f" (it asks to wait {wait} s)" if wait > WAIT_MAX_S else "")


def demo_ids(count: int) -> list[str]:
    return [f"{PREFIX}{FIRST + k}" for k in range(count)]


def program(k: int, hold: int) -> tuple[str, bytes]:
    """Run k's file name and source, its language the (k mod 4)th."""
    name, text = PROGRAMS[k % len(PROGRAMS)]
    return name, text.format(hold=hold, line=f"burst run {k + 1} slept {hold} s").encode()


def _read(raw: bytes) -> Any:
    if len(raw) > ANSWER_MAX:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _seconds(value: str | None) -> int | None:
    """Retry-After's whole seconds; None when absent or anything else, as an HTTP date."""
    text = (value or "").strip()
    return int(text) if SECONDS.fullmatch(text) else None


def request(url: str, method: str, path: str, *, token: str | None = None, body: bytes | None = None,
            content_type: str | None = None) -> Answer:
    """One request through smoke.py's opener; its status (0 without an answer, or for one that is no HTTP), its JSON
    (None past ANSWER_MAX or not JSON) and its Retry-After."""
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if content_type is not None:
        headers["Content-Type"] = content_type
    sent = urllib.request.Request(url + path, data=body, headers=headers, method=method)  # noqa: S310 (http only)
    try:
        with OPENER.open(sent, timeout=HTTP_S) as reply:  # the scheme is checked in main
            return Answer(reply.status, _read(reply.read(ANSWER_MAX + 1)), None)
    except urllib.error.HTTPError as exc:
        try:
            data = _read(exc.read(ANSWER_MAX + 1))
        except (OSError, http.client.HTTPException):
            data = None
        return Answer(exc.code, data, _seconds(exc.headers.get("Retry-After")))
    except (OSError, http.client.HTTPException, ValueError):  # ValueError: a header no one may send; its text has it
        return Answer(0, None, None)


def retried(clock: Clock, url: str, method: str, path: str, **kwargs: Any) -> Answer:
    """request(), a 429 or 503 sent again after its Retry-After (1 s when it has none) plus up to JITTER_S, at most
    RETRIES_MAX times. One that asks for over WAIT_MAX_S is the answer: minutes before a silent terminal look like a
    hang, and on Windows Ctrl+C waits for the end of them."""
    for tries in range(RETRIES_MAX + 1):
        answer = request(url, method, path, **kwargs)
        wait = 1 if answer.retry_after_s is None else answer.retry_after_s
        if answer.status not in (429, 503) or tries == RETRIES_MAX or wait > WAIT_MAX_S:
            return answer
        clock.wait(threading.Event(), wait + _JITTER.uniform(0, JITTER_S))
    raise AssertionError("unreachable")


def login(clock: Clock, url: str, user_id: str, password: str) -> tuple[str | None, str]:
    """(token, '') or (None, why)."""
    body = json.dumps({"user_id": user_id, "password": password}).encode()
    answer = retried(clock, url, "POST", "/api/auth/login", body=body, content_type="application/json")
    token = answer.data.get("token") if answer.status == 200 and isinstance(answer.data, dict) else None
    return (token, "") if isinstance(token, str) else (None, f"login {answer.error}")


def fits(rows: Any) -> int:
    """The Runs that fit now: the smaller of free CPU over CPU_A_RUN and free RAM over RAM_A_RUN."""
    listed: list[Any] = rows if isinstance(rows, list) else []
    free = {row.get("kind"): row.get("free") for row in listed if isinstance(row, dict)}
    cpu, ram = free.get("cpu"), free.get("ram")
    if not isinstance(cpu, int) or not isinstance(ram, int):
        return 0
    return max(0, min(cpu // CPU_A_RUN, ram // RAM_A_RUN))


def burst(url: str, password: str, runs: int | None, students: int, hold: int, clock: Clock) -> int:
    ids = demo_ids(students)
    first, why = login(clock, url, ids[0], password)
    if first is None:
        print(f"{ids[0]}: {why}. No Run was sent.")
        return 1
    if runs is None:
        answer = retried(clock, url, "GET", "/api/resources", token=first)
        if answer.status != 200:
            print(f"GET /api/resources {answer.error}. No Run was sent.")
            return 1
        fit = fits(answer.data)
        runs = max(1, min(FIT_TIMES * fit, students, RUNS_MAX))
        print(f"{fit} Runs fit now: sending {runs}.")
    logins: dict[str, tuple[str | None, str]] = {ids[0]: (first, "")}
    with ThreadPoolExecutor(max_workers=CHECKS_AT_ONCE) as pool:
        logins.update(zip(ids[1:runs], pool.map(lambda user_id: login(clock, url, user_id, password), ids[1:runs]),
                          strict=True))

    def send(k: int) -> tuple[bool, str]:
        user_id = ids[k]
        head = f"run {k + 1} ({user_id}, {LANGUAGES[k % len(LANGUAGES)]})"
        token, why = logins[user_id]
        if token is None:
            return False, f"{head}: not sent, {why}"
        name, source = program(k, hold)
        body, content_type = multipart([("workload_type", "code_run")],
                                       [("source", name, source), ("input_1", "input_1.txt", b"")])
        answer = retried(clock, url, "POST", "/api/jobs", token=token, body=body, content_type=content_type)
        job_id = answer.data.get("job_id") if isinstance(answer.data, dict) else None
        if answer.status == 201 and isinstance(job_id, int):
            return True, f"{head}: accepted, job {job_id}"
        if answer.status == 409:
            return False, f"{head}: skipped, {answer.error}" + (f" (job {job_id})" if isinstance(job_id, int) else "")
        return False, f"{head}: {answer.error}"

    with ThreadPoolExecutor(max_workers=SUBMIT_WAITERS_MAX) as pool:
        sent = list(pool.map(send, range(runs)))
    for _, line in sent:
        print(line)
    accepted = sum(ok for ok, _ in sent)
    print(f"{accepted} of {runs} Runs accepted.")
    return 0 if accepted == runs else 1


def make_students(database_url: str, count: int, password: str, cost: int) -> None:
    """The demo students that do not exist yet, in one tx("E4") through add_users.write(); UsersError when one was
    made meanwhile."""
    ids = demo_ids(count)
    init_pool(database_url, min_size=1, max_size=1)
    try:
        with tx("E4") as t:
            taken = {row[0] for row in t.execute(EXISTING, (ids,)).fetchall()}
    finally:
        close_pool()
    new = [Account(user_id, "student", password) for user_id in ids if user_id not in taken]
    print(f"{len(taken)} of the {count} demo students exist already; hashing {len(new)} passwords at cost {cost}: "
          f"about {max(1, round(len(new) * CHECK_S_AT_COST_12 * 2 ** (cost - BCRYPT_COST)))} s.")
    if new:
        write(database_url, hash_accounts(new, cost))
    print(f"Wrote {len(new)} demo students; "
          + (f"the {len(taken)} that existed keep the password they were made with." if taken
             else f"{ids[0]} to {ids[-1]} can log in with BURST_PASSWORD."))


def _is_http(url: str) -> bool:
    """http://HOST:PORT or https://HOST:PORT, checked before any request, as a bad argument is."""
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
    except ValueError:  # a port that is no number or too large, an IPv6 address without its bracket
        return False


def _ranged(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        if not text.isdigit() or not low <= int(text) <= high:
            raise argparse.ArgumentTypeError(f"must be a whole number from {low} to {high}")
        return int(text)
    return parse


def _students(count: int, password: str, env: Mapping[str, str], cost: int) -> int:
    try:
        cfg = Config.from_env(env)
    except ValueError as exc:  # a bad setting is a usage error, like a bad argument
        print(f"demo_burst: {exc}", file=sys.stderr)
        return 2
    try:
        database = conninfo_to_dict(cfg.database_url).get("dbname")
    except psycopg.ProgrammingError:  # psycopg may quote the URL, password and all (D-137)
        print("demo_burst: DATABASE_URL is not a valid connection string. Nothing was written.", file=sys.stderr)
        return 2
    if password in demo_ids(count):
        print("demo_burst: BURST_PASSWORD must not be a demo student's user_id", file=sys.stderr)
        return 2
    try:
        make_students(cfg.database_url, count, password, cost)
    except UsersError as exc:
        print(f"demo_burst: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    except psycopg.errors.UniqueViolation:  # a demo student made by another process since the check
        print("demo_burst: a demo student was made meanwhile. Nothing was written.", file=sys.stderr)
        return 1
    except psycopg.Error as exc:  # its primary message only, never a row's values (as add_users)
        primary = exc.diag.message_primary or " ".join(str(exc).split()) or type(exc).__name__
        print(f"demo_burst: database {database}: {primary}. Nothing was written.", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] = os.environ, cost: int = BCRYPT_COST,
         clock: Clock | None = None) -> int:
    """The command line. cost is bcrypt's, 12 unless a test passes a cheaper one."""
    parser = argparse.ArgumentParser(prog="python -m scripts.demo_burst",
                                     description="Demo students, then their Runs all at once, for the review.")
    steps = parser.add_subparsers(dest="step", required=True)
    made = steps.add_parser("students", help="make the demo students (DATABASE_URL, BURST_PASSWORD)")
    made.add_argument("--count", type=_ranged(1, COUNT_MAX), default=COUNT_DEFAULT,
                      help=f"how many, from {PREFIX}{FIRST} (default {COUNT_DEFAULT})")
    run = steps.add_parser("run", help="log the demo students in and send their Runs at once (BURST_PASSWORD)")
    run.add_argument("--url", required=True, help="the server, as http://HOST:PORT")
    run.add_argument("--runs", type=_ranged(1, RUNS_MAX), default=None,
                     help=f"how many Runs (default {FIT_TIMES} times the Runs that fit now)")
    run.add_argument("--students", type=_ranged(1, COUNT_MAX), default=COUNT_DEFAULT,
                     help=f"how many demo students the students step made (default {COUNT_DEFAULT})")
    run.add_argument("--hold", type=_ranged(HOLD_MIN_S, HOLD_MAX_S), default=HOLD_DEFAULT_S,
                     help=f"seconds each Run sleeps (default {HOLD_DEFAULT_S})")
    args = parser.parse_args(argv)
    password = env.get("BURST_PASSWORD")
    if not password:
        print("demo_burst: set BURST_PASSWORD to the demo students' password", file=sys.stderr)
        return 2
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES or "\x00" in password:
        print(f"demo_burst: BURST_PASSWORD must be 1 to {PASSWORD_MAX_BYTES} bytes, without NUL", file=sys.stderr)
        return 2
    if args.step == "students":
        return _students(args.count, password, env, cost)
    url = str(args.url).rstrip("/")
    if not _is_http(url):
        print("demo_burst: --url must be http://HOST:PORT or https://HOST:PORT", file=sys.stderr)
        return 2
    if args.runs is not None and args.runs > args.students:
        print(f"demo_burst: --runs {args.runs} is more than the {args.students} demo students made (--students)",
              file=sys.stderr)
        return 2
    return burst(url, password, args.runs, args.students, args.hold, clock or RealClock())


if __name__ == "__main__":
    sys.exit(main())
