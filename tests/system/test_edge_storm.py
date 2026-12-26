"""The edge around the whole server (slice C-1a, docs/plans/C-1a.md, task 6): the real app under the real uvicorn, at the
shipped numbers unless a test names others. A lab of 300 students, the same lab beside an attacker, a refused Run, a slow
export and a closed tab. The numbers in the docstrings are the plan's test numbers; tests/system/test_edge.py holds the
edge's own rules, one by one.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import psycopg
import pytest

from app.common.db import tx
from app.connections import Limits
from app.e4_monitoring.api import UPLOADS_MAX, state_of
from app.e4_monitoring.auth import token_hash
from tests.e4.support import make_accounts, multipart, session_for
from tests.helpers import logged
from tests.system.support import (ADMIN, ECHO_C, HOST, PROBLEM, STUDENT, Peer, Served, SysDb, bearer, finished,
                                  handshake, settled_invariants, submit, submitted, wait_for)

pytestmark = pytest.mark.system
Serve = Callable[..., Served]
KIB, MIB = 1024, 1024 * 1024
# What a page asks for as it opens, one connection each: a browser opens up to 6.
OPENING = ("/index.html", "/css/app.css", "/js/api.js", "/js/page.js", "/api/jobs", "/api/resources")
SIGNING_IN = 16  # sockets that sign in at once: the hub takes 20 an address, and a page that it turns away comes back


# --- the lab (test 15) ---------------------------------------------------------------------------------------------------

@dataclass
class Student:
    """One student's page: six connections for requests, one for its live socket, and the login's token."""
    token: str
    lines: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]


def students(count: int) -> list[str]:
    """The tokens of count new students, each signed in."""
    tokens = [f"{k:04d}" + "t" * 39 for k in range(count)]
    accounts = make_accounts(count)
    with tx("E4") as t:
        t.execute("INSERT INTO login_sessions SELECT h, u, clock_timestamp() + interval '1 hour' "
                  "FROM unnest(%s::text[], %s::text[]) AS s(h, u)",
                  ([token_hash(token) for token in tokens], [user_id for user_id, _ in accounts]))
    return tokens


async def ask(student: Student, k: int) -> int:
    """The k-th request of the page as it opens, and its answer's status."""
    reader, writer = student.lines[k]
    writer.write(f"GET {OPENING[k]} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {student.token}\r\n\r\n".encode())
    head = await reader.readuntil(b"\r\n\r\n")
    length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
    await reader.readexactly(length)
    return int(head.split(b" ", 2)[1])


async def go_live(student: Student, gate: asyncio.Semaphore) -> str:
    """The live socket signs in: the type of its first message."""
    reader, writer = student.lines[-1]
    async with gate:
        writer.write(handshake("/ws/events"))
        head = await reader.readuntil(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 101 "), head
        message = json.dumps({"type": "auth", "token": student.token}).encode()
        assert len(message) < 126
        writer.write(bytes((0x81, 0x80 | len(message), 0, 0, 0, 0)) + message)
        first, length = await reader.readexactly(2)
        assert first == 0x81, first  # a text frame, not a close
        size = length if length < 126 else int.from_bytes(await reader.readexactly(2))
        kind: str = json.loads(await reader.readexactly(size))["type"]
        return kind


async def lab(served: Served, tokens: list[str]) -> tuple[Counter[int], Counter[str], str]:
    """The lab opens the page at once: every connection is open before the first request leaves. The statuses of the
    requests, the first messages of the live sockets, and how long both parts took."""
    begun = time.monotonic()
    count = len(OPENING) + 1
    opened = await asyncio.gather(*(asyncio.open_connection(HOST, served.port) for _ in range(count * len(tokens))))
    here = [Student(token, opened[k * count:(k + 1) * count]) for k, token in enumerate(tokens)]
    in_s = time.monotonic() - begun
    gate = asyncio.Semaphore(SIGNING_IN)
    live = asyncio.gather(*(go_live(student, gate) for student in here))
    answers = await asyncio.gather(*(ask(student, k) for student in here for k in range(len(OPENING))))
    hellos = await live
    took = f"{len(opened)} connections opened in {in_s:.1f} s, all answered {time.monotonic() - begun - in_s:.1f} s later"
    for _, writer in opened:
        writer.close()
    return Counter(answers), Counter(hellos), took


@pytest.mark.slow
def test_a_lab_of_300_students_opens_the_page_at_once(serve: Serve, sysdb: SysDb, record_property: Callable[..., None]):
    """15. Catches a cap, a deadline or an accept queue that a lab behind one address meets on an ordinary morning: every
    request gets its 200, every live socket its hello, and the edge refuses and takes nothing."""
    served = serve()
    answers, hellos, took = asyncio.run(lab(served, students(300)))
    record_property("took", took)
    print(took)
    assert answers == {200: 1800}
    assert hellos == {"hello": 300}
    stats = served.edge.stats
    assert stats.open_max == 2100
    assert (stats.refused, stats.taken, stats.head_timeouts, stats.pipelined, stats.buffer_cut) == (0, 0, 0, 0, 0)
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_lab_beside_an_attacker_behind_the_same_address(serve: Serve, sysdb: SysDb):
    """15, beside an attacker, at a fifth of the size: a client fills every place of the lab's address, and each student
    still gets in, at the cost of one of its connections."""
    served = serve(limits=Limits(connections_an_address=600, connections_max=800, head_s=60, body_s=60))
    held = [Peer(served) for _ in range(600)]
    for k, peer in enumerate(held):
        if k % 3 == 1:  # a head that never ends
            peer.send(b"GET / HTTP/1.1\r\nHost: ")
        elif k % 3 == 2:  # a login that never ends
            peer.send(b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Length: 60\r\n\r\n{")
    stats = served.edge.stats
    wait_for(lambda: stats.open == 600, 10, "the attacker's connections")
    answers, hellos, _ = asyncio.run(lab(served, students(60)))
    assert answers == {200: 360}
    assert hellos == {"hello": 60}
    assert (stats.refused, stats.taken) == (0, 420)
    for peer in held:
        peer.sock.close()
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_client_that_only_opens_sockets_keeps_no_one_out(serve: Serve, sysdb: SysDb):
    """Catches the sockets that the hub closes held as live: it takes 20 an address that have not signed in and closes the
    oldest for each one more, which a client that never answers left standing. 3,000 of them took 2 s, and the address was
    shut (review 1, finding 1)."""
    served = serve(limits=Limits(connections_an_address=60, connections_max=80))
    stats = served.edge.stats
    held = []
    for k in range(100):
        held.append(Peer(served).send(handshake("/ws/events")))
        wait_for(lambda k=k: stats.admitted + stats.refused > k, 5, "the handshake")
    for _ in range(20):
        held.append(Peer(served).send(handshake("/ws/events")))
        with Peer(served) as student:
            assert student.send(b"GET /index.html HTTP/1.1\r\nHost: x\r\n\r\n").reply()[0] == 200
    assert stats.refused == 0
    assert stats.taken >= 60
    for peer in held:
        peer.sock.close()
    served.stop()
    settled_invariants(sysdb.app_url)


# --- one page at a time (tests 33 to 35) ---------------------------------------------------------------------------------

def run_request(token: str, source: bytes) -> bytes:
    """A Run as the playground sends it."""
    content_type, body = multipart([("workload_type", "code_run")],
                                   [("source", "main.c", source), ("input_1", "input_1.txt", b"1\n")])
    return (f"POST /api/jobs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nContent-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode() + body


def test_a_run_refused_during_its_upload_gets_its_own_answer(serve: Serve, sysdb: SysDb):
    """33. Catches a refusal lost to a reset while the page still sends: it showed "The server did not answer" and tried
    again, for a Run that can never be taken (C-2's note)."""
    served = serve()
    request = run_request(session_for(ADMIN), b"/" * MIB)
    got: Counter[tuple[int, str]] = Counter()
    for _ in range(10):
        with Peer(served) as page:
            status, headers, body = page.send(request).reply()
            assert headers["connection"] == "close"
            got[status, json.loads(body)["error"]] += 1
            assert page.rest() == b""
    assert got == {(400, "must be 1 to 65536 bytes"): 10}
    assert served.edge.stats.drained > 0
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_slow_export_arrives_byte_for_byte(serve: Serve, sysdb: SysDb):
    """34. Catches an answer over 1 MiB cut, reordered or sent twice on its way out in pieces, to a reader who takes many
    times longer than the server's own steps."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:  # in bulk, past the triggers
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE problems SET title = repeat('a long title ', 5) WHERE problem_id = %s", (PROBLEM,))
        conn.execute("INSERT INTO jobs (user_id, type_code, problem_id, cpu_millicores, ram_mib, time_limit_s, "
                     "need_class, state, payload_path, language) SELECT %s, 'code_eval', %s, 100, 64, 5, 3, 'released', "
                     "'x', 'c' FROM generate_series(1, 9000)", (STUDENT, PROBLEM))
        conn.execute("INSERT INTO job_state_history (job_id, from_state, to_state, reason, actor) "
                     "SELECT job_id, 'completed', 'released', 'x', 'E1' FROM jobs")
    served = serve()
    token = session_for(ADMIN)
    with served.client() as client:
        whole = client.get("/api/jobs.csv", headers=bearer(token))
    assert whole.status_code == 200 and len(whole.content) > MIB
    with Peer(served, window=8 * KIB) as slow:
        slow.send(f"GET /api/jobs.csv HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
                  .encode())
        got = b""
        while data := slow.sock.recv(32 * KIB):
            got += data
            time.sleep(0.02)
    assert got.partition(b"\r\n\r\n")[2] == whole.content
    assert (served.edge.stats.paused_cut, served.edge.stats.held) == (0, 0)
    served.stop()
    settled_invariants(sysdb.app_url)


def test_a_tab_closed_during_an_upload_leaves_nothing(serve: Serve, sysdb: SysDb):
    """35. Catches a place, an upload permit, one of the student's two requests in flight or a spool file kept until the
    upload's deadline of 130 s: a few closed tabs would keep the whole lab from running anything."""
    served = serve()
    uploads = state_of(served.app).uploads
    token = session_for(STUDENT)
    spool = served.config.data_dir / "spool"
    request = run_request(token, b"/" * 60_000)
    for _ in range(2):  # as many as one student may have in flight
        with Peer(served) as tab:
            tab.send(request[:30_000])
            wait_for(lambda: uploads._value == UPLOADS_MAX - 1 and any(spool.iterdir()), 10, "the upload")
        wait_for(lambda: uploads._value == UPLOADS_MAX and served.edge.stats.open == 0, 2, "the permit and the place")
        wait_for(lambda: not any(spool.iterdir()), 2, "the spool")
    with served.client() as client:
        job_id = submitted(submit(client, token, "code_run", "main.c", ECHO_C, inputs=[b"1\n"]))
        wait_for(lambda: finished(job_id), 30, "the Run")
    served.stop()
    settled_invariants(sysdb.app_url)


def test_nothing_that_a_client_sends_is_a_fault_of_the_server(serve: Serve, sysdb: SysDb):
    """Catches an answer of 500 and its two tracebacks for a request that the server reads wrongly: 5,000 zeros in a
    Content-Length did it, without a login (review 2, finding 1). The real routes, error handlers and pages: every request
    gets an answer below 500 or none, and server.log no error."""
    served = serve()
    token = session_for(STUDENT)
    zeros, long = b"0" * 5000, b"9" * 5000
    targets = [b"/", b"/index.html", b"/css/..?\xff", b"/.?\xff", b"/%ff", b"/css/%2e%2e/%2e%2e/app/main.py", b"/\x00", b"/%00",
               b"//x/", b"/" + b"a" * 9000, b"/api/jobs", b"/api/jobs?owner=%ff", b"/api/jobs?before=" + long[:900],
               b"/api/jobs?" + b"x=1&" * 2000, b"/api/jobs/" + long, b"/api/jobs/-1/run", b"/api/jobs/" + zeros + b"1",
               b"/api/jobs.csv?owner=%00", b"/api/problems/" + long, b"http://y/api/jobs", b"*"]
    headers = [b"", b"Content-Length: " + zeros, b"Content-Length: " + long, b"Content-Length: -1", b"Range: bytes=" + long,
               b"Range: bytes=" + b"0-1," * 500, b"If-None-Match: " + b"\xff" * 50, b"If-Modified-Since: " + long,
               b"Transfer-Encoding: chunked", b"Transfer-Encoding: x", b"Connection: Upgrade\r\nUpgrade: h2c",
               b"Expect: 100-continue", b"Host: " + b"\xff" * 50, b"Cookie: " + b"a=b;" * 1000,
               b"Content-Type: multipart/form-data; boundary=" + b"b" * 300]
    signed_in = b"Authorization: Bearer " + token.encode()
    requests = [(b"POST", b"/api/jobs", b"Content-Type: multipart/form-data; boundary=b\r\nContent-Length: " + zeros + b"9",
                 signed_in)]  # the first: past a burst of 3 the student's rate answers 429 before the body is read
    requests += [(b"GET", target, b"", login) for target in targets for login in (b"", signed_in)]
    requests += [(method, b"/api/jobs", header, login) for method in (b"GET", b"POST", b"OPTIONS") for header in headers
                 for login in (b"", signed_in)]
    requests += [(b"POST", b"/api/auth/login", header, b"") for header in headers]
    requests += [(b"GET", b"/js/api.js", header, b"") for header in headers]
    faults, answered = [], 0
    for method, target, header, login in requests:
        last = b"" if b"Upgrade" in header else b"Connection: close"
        lines = [line for line in (method + b" " + target + b" HTTP/1.1", b"Host: x", header, login, last) if line]
        with Peer(served) as peer:
            peer.send(b"\r\n".join(lines) + b"\r\n\r\n")
            peer.sock.settimeout(0.25)
            try:
                data = peer.rest()
            except OSError:  # it waits for a body that never comes
                data = peer._read
        answered += data.startswith(b"HTTP/1.1 ")
        if data.startswith(b"HTTP/1.1 5"):
            faults.append((method, target[:40], header[:40], data[:60]))
    assert faults == []
    assert answered > 0.9 * len(requests)
    served.stop()
    log = (served.config.data_dir / "logs" / "server.log").read_text(encoding="utf-8")
    assert [line[:600] for line in log.splitlines() if '"level": "ERROR"' in line and "restart_during" not in line] == []
    settled_invariants(sysdb.app_url)


def test_an_attack_is_named_in_server_log(serve: Serve, sysdb: SysDb):
    """Catches an edge that defends itself and tells no one: one line that names the address and what was done (what an
    administrator is to look for, and C-1c's watchdog will read)."""
    served = serve(limits=Limits(connections_an_address=5))
    held = [Peer(served) for _ in range(20)]
    log = served.config.data_dir / "logs" / "server.log"
    wait_for(lambda: logged(log, "edge_summary") != [], 10, "the line")
    [line] = logged(log, "edge_summary")
    assert line["level"] == "WARNING"
    assert (line["busiest"], line["busiest_open"]) == (HOST, 5)
    assert line["taken"] >= 1
    for peer in held:
        peer.sock.close()
    assert httpx.get(f"{served.url}/index.html").status_code == 200
    served.stop()
    settled_invariants(sysdb.app_url)
