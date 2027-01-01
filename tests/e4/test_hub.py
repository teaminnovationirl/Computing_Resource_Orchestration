"""The hub without a database (slice E4-4): publish() never waits, each socket's queue is bounded and coalesces,
sequence numbers have no gaps, and a page sees only its allow-listed fields (the owner's focus 1, 3, 4 and 5 of
2026-12-03). The access query is tests.e4.sockets.Tokens; the clock is the FakeClock."""
from __future__ import annotations

import random
import threading
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

from app.common.clock import FakeClock
from app.common.types import User
from app.e4_monitoring import hub as hub_module
from app.e4_monitoring.auth import Caller, Scope, token_hash
from app.e4_monitoring.hub import (CONTROL_MAX, DRAIN_BATCH, ENDS_KEPT, INBOX_MAX, PING_EVERY_S, QUERIES_AT_ONCE,
                                   QUEUE_MAX, RECHECK_S, REPLACED, SERVER_ERROR, SLOW, TRY_AGAIN,
                                   UNAUTHENTICATED_AN_ADDRESS, UNAUTHORIZED, Hub)
from app.e4_monitoring.liveness import E4Service
from tests.e4.sockets import Driver, Page, Tokens, page_of
from tests.e4.support import until
from tests.helpers import logged

STUDENTS = 300
BUDGET = 16 * 2**20  # bytes of hub.py's allocations for STUDENTS held sockets with full queues (the plan's budget)
ENVELOPE = {"topic", "seq", "sent_at"}
STUDENT_JOB = {"type", "job_id", "state", "verdict", "sitting_id", "rejudge_of", "at"}
SITTING = Scope(sitting_id=7, lab_session_id=3)  # a page of it gets the topic evaluation:3


def at(second: int) -> str:
    return f"2026-12-03T10:{second // 60:02d}:{second % 60:02d}+00:00"


def job_state(job_id: int, user_id: str, state: str = "queued", second: int = 0, **extra: Any) -> dict[str, Any]:
    """As transition() publishes it."""
    return {**extra, "type": "job_state", "job_id": job_id, "user_id": user_id, "state": state,
            "reason": f"test {state}", "at": at(second)}


def capacity(second: int) -> dict[str, Any]:
    """As E3 publishes it: every resources row."""
    rows = [(1, "cpu", None, 32000, 3200, 0), (2, "ram", None, 131072, 13108, 0),
            (3, "gpu", 0, 16384, 1639, 0), (4, "gpu", 1, 16384, 1639, 0)]
    return {"type": "capacity", "at": at(second), "resources": [
        dict(zip(("resource_id", "kind", "gpu_index", "total", "reserved", "allocated"), row, strict=True))
        for row in rows]}


def admission(second: int, paused: bool = False) -> dict[str, Any]:
    """As E2 publishes it."""
    return {"type": "admission", "paused": paused, "reason": "maintenance" if paused else None, "policy": "fcfs",
            "in_doubt": 1042 if paused else None, "at": at(second)}


def evaluation(kind: object) -> dict[str, Any]:
    """An event that no newer one replaces, for the pages of SITTING."""
    return {"type": "evaluation", "lab_session_id": SITTING.lab_session_id, "kind": str(kind), "at": None}


# --- focus 1: publish() never waits ----------------------------------------------------------------------------------

def _publish_50(hub: Hub, barrier: threading.Barrier, first: int) -> None:
    barrier.wait()
    for k in range(50):
        hub.publish(evaluation(first + k))


def test_publish_returns_with_the_loop_held_and_wakes_it_once_a_batch(fake: Driver, tokens: Tokens):
    """Focus 1. Catches a publish() that waits for the event loop, which E2 would wait for under its lock, and a wake
    for each event instead of one a batch: 4 threads publish 50 events each while the loop is held, 100 times; every
    publish returns before the loop is released, one wake is posted, and drains of DRAIN_BATCH route all 200 to a
    socket that keeps up, never closed for it."""
    page = page_of(fake, tokens, "S1", scope=SITTING)
    for rep in range(100):
        posted, drains = fake.hub.stats.posted, fake.hub.stats.drains
        release = fake.hold_loop()
        try:
            barrier = threading.Barrier(4)
            threads = [threading.Thread(target=_publish_50, args=(fake.hub, barrier, rep * 1000 + n * 100))
                       for n in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            assert not any(thread.is_alive() for thread in threads), "publish() waited for the held loop"
            assert fake.hub.stats.posted == posted + 1
        finally:
            release.set()
        got = page.receive_many(200)
        assert [message["seq"] for message in got] == list(range(rep * 200 + 1, rep * 200 + 201))
        assert sorted(int(message["kind"]) for message in got) == sorted(
            rep * 1000 + n * 100 + k for n in range(4) for k in range(50))
        assert fake.hub.stats.drains == drains + -(-200 // DRAIN_BATCH)


def test_a_stuck_socket_is_closed_without_slowing_publish_or_the_others(fake: Driver, tokens: Tokens,
                                                                         json_log: Path):
    """Focus 1 and 3. Catches a publish() or a drain that waits for a socket that never reads, a queue without a cap
    and a slow socket that delays the others: of 300 pages' sockets one is held; publish() returns at once, the 299
    others get all 100 events numbered without a gap, and the held one is closed (hub_slow_client_closed) once full."""
    pages = [page_of(fake, tokens, f"S{n:03d}", scope=SITTING) for n in range(300)]
    stuck = pages[0]
    stuck.hold()
    for k in range(100):
        fake.hub.publish(evaluation(k))
    for page in pages[1:]:
        got = page.receive_many(100)
        assert [(message["topic"], message["seq"], message["kind"]) for message in got] == [
            ("evaluation:3", k + 1, str(k)) for k in range(100)]
    until(lambda: stuck.ended)  # its close frame waited at most the close wait, the peer never reading
    assert fake.hub.stats.slow_closed == 1
    assert [record["user_id"] for record in logged(json_log, "hub_slow_client_closed")] == ["S000"]
    users = fake.users()
    assert "S000" not in users and len(users) == 299


def test_a_queue_holds_64_waiting_entries_and_the_next_closes_the_socket_4408(hubs: Callable[..., Driver],
                                                                                tokens: Tokens):
    """Focus 3. Catches a cap other than QUEUE_MAX and a close with another code: a held socket has one entry in
    flight and QUEUE_MAX waiting; one more closes it 4408, whose frame leaves once the peer reads."""
    driver = hubs(close_wait_s=10.0)
    page = page_of(driver, tokens, "S1", scope=SITTING)
    page.hold()
    for k in range(QUEUE_MAX + 1):
        driver.hub.publish(evaluation(k))
    until(lambda: driver.hub.stats.routed == QUEUE_MAX + 1)
    driver.settle()
    assert driver.hub.stats.slow_closed == 0 and not page.ended
    driver.hub.publish(evaluation(QUEUE_MAX + 1))
    until(lambda: driver.hub.stats.slow_closed == 1)
    page.release()
    assert page.closed() == SLOW
    assert page.waiting() == []  # the entries waiting were dropped with the socket, not sent


def _hub_bytes() -> int:
    snapshot = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(True, hub_module.__file__,
                                                                             all_frames=True)])
    return sum(trace.size for trace in snapshot.traces)


def _routed(hub: Hub, count: int) -> Callable[[], bool]:
    return lambda: hub.stats.routed == count


def test_300_held_sockets_stay_within_the_memory_budget(fake: Driver, tokens: Tokens):
    """Focus 3. Catches a queue past its cap, a copy of an event kept for each socket, and per-socket state that
    grows: 300 students' sockets, each held with QUEUE_MAX entries waiting (its own jobs, and capacity coalesced), cost
    the hub less than BUDGET of allocations (tracemalloc, every frame under hub.py)."""
    tracemalloc.start(10)
    try:
        start = _hub_bytes()
        pages = [page_of(fake, tokens, f"S{n:04d}", system=True) for n in range(STUDENTS)]
        for page in pages:
            page.hold()
        sent = 0
        for job in range(QUEUE_MAX):
            for n in range(STUDENTS):
                fake.hub.publish(job_state(n * 1000 + job, f"S{n:04d}", "running", 1, verdict=None))
            fake.hub.publish(capacity(job))
            sent += STUDENTS + 1
            until(_routed(fake.hub, sent))
        fake.settle()
        used = _hub_bytes() - start
    finally:
        tracemalloc.stop()
    print(f"\nhub memory: {STUDENTS} held sockets, {QUEUE_MAX} entries waiting each: {used / 2**20:.2f} MiB "
          f"({used // (STUDENTS * QUEUE_MAX)} bytes an entry, with the sockets)")
    assert fake.hub.stats.slow_closed == 0
    assert fake.hub.stats.coalesced == STUDENTS * (QUEUE_MAX - 1)
    assert used < BUDGET


# --- focus 4: sequence numbers -----------------------------------------------------------------------------------------

def test_sequence_numbers_have_no_gaps_through_coalescing(fake: Driver, tokens: Tokens):
    """Focus 4. Catches a sequence number given when an event is queued, which coalescing would turn into gaps, and
    a coalesced entry that is not the newest: 3 jobs walk 6 states and capacity and admission change 6 times while
    the socket waits; it gets 8 messages (each job's end state, then its release: D-239), each topic numbered from
    1, then goes on numbering."""
    page = page_of(fake, tokens, "S1", system=True)
    release = fake.hold_loop()
    try:
        for second, state in enumerate(("queued", "admitted", "allocated", "running", "completed", "released")):
            for job in (1, 2, 3):
                fake.hub.publish(job_state(job, "S1", state, second))
            fake.hub.publish(capacity(second))
            fake.hub.publish(admission(second))
    finally:
        release.set()
    got = page.receive_many(8)
    assert [(message["topic"], message["seq"]) for message in got] == [
        *[("user:S1", seq) for seq in range(1, 7)], ("system", 1), ("system", 2)]
    assert [message.get("state") for message in got[:6]] == ["completed"] * 3 + ["released"] * 3
    assert [message["at"] for message in got] == [at(4)] * 3 + [at(5)] * 5
    assert fake.hub.stats.coalesced == 22
    fake.hub.publish(job_state(4, "S1"))
    fake.hub.publish(capacity(6))
    assert [(message["topic"], message["seq"]) for message in page.receive_many(2)] == [("user:S1", 7), ("system", 3)]
    assert page.waiting() == []


def test_a_waiting_event_is_replaced_only_by_a_newer_one(fake: Driver, tokens: Tokens):
    """D-71 and D-123. Catches coalescing that keeps the last event to arrive rather than the newest by at: events
    published after commit can arrive out of order, and a page must end on the newest state."""
    page = page_of(fake, tokens, "S1", system=True)
    release = fake.hold_loop()
    try:
        fake.hub.publish(capacity(9))
        fake.hub.publish(capacity(3))
        fake.hub.publish(job_state(1, "S1", "running", 9))
        fake.hub.publish(job_state(1, "S1", "queued", 3))
    finally:
        release.set()
    got = page.receive_many(2)
    assert sorted((message["type"], message["at"], message.get("state")) for message in got) == [
        ("capacity", at(9), None), ("job_state", at(9), "running")]


# --- focus 5: allow-listed fields, nothing of another student ----------------------------------------------------

HIDDEN = {"input": "3 4\n", "expected_output": "7\n", "payload_path": "payloads/7/prog.c",
          "cases": [{"case_no": 3, "input": "secret"}], "password_hash": "$2b$12$x", "token": "abc"}


def test_a_page_gets_only_allow_listed_fields_and_never_another_students_events(fake: Driver, tokens: Tokens):
    """Focus 5. Catches an event sent whole (hidden-case data, a payload path, the reason, another user's id), a job
    event that reaches another student or staff, a nested value inside an allowed field, and admission's in_doubt or an
    alert reaching a student; staff get their own jobs' user_id and reason, the alerts and in_doubt."""
    a = page_of(fake, tokens, "S1", system=True)
    b = page_of(fake, tokens, "S2", system=True)
    staff = page_of(fake, tokens, "FAC001", "faculty", system=True)
    fake.hub.publish(job_state(7, "S1", "completed", 5, verdict="Wrong Answer 3/10", sitting_id=None, **HIDDEN))
    fake.hub.publish(job_state(8, "S2", "running", 6, verdict={"case": 3, "expected": "7"}))
    fake.hub.publish(job_state(9, "FAC001", "queued", 7, **HIDDEN))
    fake.hub.publish({**capacity(8), "secret": 1, "resources": [{"resource_id": 1, "kind": "cpu", "gpu_index": None,
                                                                 "total": 1, "reserved": 0, "allocated": 0,
                                                                 "holder": "S2"}]})
    fake.hub.publish(admission(9, paused=True))
    fake.hub.publish({"type": "alert", "kind": "attempt_end_refused", "job_id": 8, "address": "10.0.0.9",
                      "detail": "x", "user_id": "S2"})
    mine = a.receive_many(3)
    assert mine[0].keys() == ENVELOPE | STUDENT_JOB
    assert {key: mine[0][key] for key in STUDENT_JOB} == {
        "type": "job_state", "job_id": 7, "state": "completed", "verdict": "Wrong Answer 3/10", "sitting_id": None,
        "rejudge_of": None, "at": at(5)}
    assert mine[1]["resources"] == [{"resource_id": 1, "kind": "cpu", "gpu_index": None, "total": 1, "reserved": 0,
                                     "allocated": 0}] and "secret" not in mine[1]
    assert mine[2].keys() == ENVELOPE | {"type", "paused", "reason", "policy", "at"}
    theirs = b.receive_many(3)
    assert theirs[0]["job_id"] == 8 and theirs[0]["verdict"] is None  # a nested value is never sent
    assert [message["type"] for message in theirs] == ["job_state", "capacity", "admission"]
    staffs = staff.receive_many(4)
    assert [message["type"] for message in staffs] == ["job_state", "capacity", "admission", "alerts"]
    assert staffs[0].keys() == ENVELOPE | STUDENT_JOB | {"user_id", "reason"} and staffs[0]["job_id"] == 9
    assert staffs[2]["in_doubt"] == 1042
    assert staffs[3].keys() == ENVELOPE | {"type", "at", "rev", "started_at", "alerts", "more"}
    [entry] = staffs[3]["alerts"]
    assert entry.keys() == {"id", "kind", "state", "since", "until", "times", "job_id", "address", "detail", "what", "do"}
    assert [entry[key] for key in ("kind", "job_id", "address", "detail")] == ["attempt_end_refused", 8, "10.0.0.9", "x"]
    fake.settle()
    assert a.waiting() == [] and b.waiting() == [] and staff.waiting() == []


def test_a_student_in_a_lab_sitting_gets_only_the_sittings_job_events_and_its_evaluation(fake: Driver,
                                                                                          tokens: Tokens):
    """Section 19 (owner decision), on a given Scope until E4-8 loads it. Catches a job event of another sitting or
    of none reaching a student in a lab sitting, the system topic open to them, and a missing evaluation topic."""
    page = fake.connect()
    hello = page.auth(tokens.add("S1", "student", Scope(sitting_id=7, lab_session_id=3, lab=True)))
    assert hello["topics"] == ["user:S1", "evaluation:3"]
    refusal = page.subscribe("system")
    assert {key: value for key, value in refusal.items() if key != "sent_at"} == {
        "type": "refused", "topic": "system", "id": None}
    fake.hub.publish(job_state(1, "S1", sitting_id=None))
    fake.hub.publish(job_state(2, "S1", sitting_id=8))
    fake.hub.publish(job_state(3, "S1", sitting_id=7))
    fake.hub.publish(capacity(1))
    fake.hub.publish({"type": "evaluation", "lab_session_id": 4, "kind": "announcement", "at": at(2)})
    fake.hub.publish({"type": "evaluation", "lab_session_id": 3, "kind": "announcement", "at": at(3), "text": "x"})
    got = page.receive_many(2)
    assert [(message["topic"], message.get("job_id")) for message in got] == [("user:S1", 3), ("evaluation:3", None)]
    assert got[1].keys() == ENVELOPE | {"type", "lab_session_id", "kind", "at"}
    fake.settle()
    assert page.waiting() == []


def test_a_student_hears_of_their_own_sitting_only(fake: Driver, tokens: Tokens):
    """E2-8: what concerns one student goes out as a sitting event. Catches one that no topic takes, one that the lab scope
    keeps back (it filters job events), one that reaches another student, and a field beside the four."""
    mine = fake.connect()
    mine.auth(tokens.add("S1", "student", Scope(sitting_id=7, lab_session_id=3, lab=True)))
    other = page_of(fake, tokens, "S2")
    for kind in ("join", "end"):
        fake.hub.publish({"type": "sitting", "sitting_id": 7, "user_id": "S1", "kind": kind, "at": at(1), "reason": "faculty",
                          "bound_token_hash": "a" * 64})
    got = mine.receive_many(2)
    assert [(message["topic"], message["sitting_id"], message["kind"]) for message in got] == [
        ("user:S1", 7, "join"), ("user:S1", 7, "end")]  # neither replaces the other
    assert got[0].keys() == ENVELOPE | {"type", "sitting_id", "kind", "at"}
    fake.settle()
    assert other.waiting() == []


def test_the_end_of_an_exam_closes_its_students_sockets_in_one_callback(hubs: Callable[..., Driver], tokens: Tokens,
                                                                        monkeypatch: pytest.MonkeyPatch):
    """E2-8: End now ends up to 5,000 sittings. Catches one callback and one remembered end a student: past ENDS_KEPT of
    them every page that logs in at that moment would be closed 1013, and the loop would pass over its sockets once for
    each student. Everybody else's socket stays."""
    read, gate = threading.Event(), threading.Event()
    slow = {"S3"}

    def load(hashed: str | None, address: str) -> Caller:
        caller = tokens.load(hashed, address)
        if caller.user is not None and caller.user.user_id in slow:
            read.set()
            gate.wait(10)
        return caller

    driver = hubs(load=load)
    writing = [page_of(driver, tokens, user_id) for user_id in ("S1", "S1", "S2")]
    teacher = page_of(driver, tokens, "FAC001", "faculty")
    arriving = driver.connect()
    arriving.send({"type": "auth", "token": tokens.add("S3")})
    assert read.wait(10)
    posted: list[object] = []
    real = driver.hub._post
    monkeypatch.setattr(driver.hub, "_post", lambda fn: (posted.append(fn), real(fn)))
    service = E4Service(cast(Any, None), driver.hub.publish, driver.hub.close_users)
    service.sittings_ended(["S1", "S2", *(f"X{n}" for n in range(5 * ENDS_KEPT))])
    service.sittings_ended([])
    assert [page.closed() for page in writing] == [UNAUTHORIZED] * 3
    assert len(posted) == 1
    gate.set()
    hello = arriving.receive()
    assert hello is not None and hello["type"] == "hello"
    assert driver.users() == {"FAC001": 1, "S3": 1} and teacher.waiting() == []


# --- the inbox --------------------------------------------------------------------------------------------------------

def test_an_overflowing_inbox_closes_every_socket_once_so_pages_refetch(fake: Driver, tokens: Tokens,
                                                                       json_log: Path):
    """Catches an inbox without a cap (the loop's backlog would grow without bound) and an overflow that loses
    events without telling the pages: past INBOX_MAX the events are dropped, and the next drain closes every socket
    4408 and logs hub_inbox_full once."""
    pages = [page_of(fake, tokens, f"S{n}", system=True) for n in range(3)]
    release = fake.hold_loop()
    try:
        for k in range(INBOX_MAX + 5):
            fake.hub.publish(capacity(k % 60))
        assert fake.hub.stats.dropped == 5
    finally:
        release.set()
    assert [page.closed() for page in pages] == [SLOW] * 3
    records = logged(json_log, "hub_inbox_full")
    assert len(records) == 1 and records[0]["dropped"] == INBOX_MAX + 5
    assert fake.users() == {}


def test_an_unknown_or_unwritable_event_is_dropped_and_logged_and_the_rest_go(fake: Driver, tokens: Tokens,
                                                                            json_log: Path):
    """Catches an event of an unknown type routed anywhere (it has no allow-list) or logged once per event, and one
    unwritable event (NaN is not JSON) that stops the drain for the events after it."""
    page = page_of(fake, tokens, "S1", scope=SITTING)
    for _ in range(3):
        fake.hub.publish({"type": "secret_dump", "user_id": "S1", "data": "x"})
    fake.hub.publish({**evaluation(1), "at": float("nan")})
    fake.hub.publish(evaluation("marker"))
    got = page.receive()
    assert got is not None and got["kind"] == "marker" and got["seq"] == 1
    fake.settle()
    assert page.waiting() == []
    assert [record["type"] for record in logged(json_log, "hub_event_dropped")] == ["secret_dump"]
    assert [record["type"] for record in logged(json_log, "hub_event_failed")] == ["evaluation"]


def test_an_event_that_is_not_an_object_is_dropped_and_the_rest_of_its_batch_goes(fake: Driver, tokens: Tokens,
                                                                                 json_log: Path):
    """The code review's finding 7. Catches an error handler that fails again on an event that is not a mapping and
    so drops the rest of its batch: the marker shares the batch."""
    page = page_of(fake, tokens, "S1", scope=SITTING)
    release = fake.hold_loop()
    try:
        fake.hub.publish(cast(Any, ["evaluation", 1]))
        fake.hub.publish(evaluation("marker"))
    finally:
        release.set()
    got = page.receive()
    assert got is not None and got["kind"] == "marker"
    assert [record["type"] for record in logged(json_log, "hub_event_dropped")] == ["<list>"]


def test_a_job_event_without_a_user_reaches_nobody(fake: Driver, tokens: Tokens, json_log: Path):
    """Nit 2. Catches a job_state without a user_id routed to the topic user:None, which a user named None (a valid
    user id) would get."""
    page = page_of(fake, tokens, "None")
    fake.hub.publish({"type": "job_state", "job_id": 1, "state": "queued", "at": at(0)})
    fake.hub.publish(job_state(2, "None"))
    got = page.receive()
    assert got is not None and (got["job_id"], got["seq"]) == (2, 1)
    assert [record["type"] for record in logged(json_log, "hub_event_dropped")] == ["job_state"]


# --- the code review of 2026-12-04 (D-239) and the owner's answer to its finding 2 (D-238) ----------------------------

def test_a_jobs_end_state_reaches_a_page_behind_with_its_verdict(fake: Driver, tokens: Tokens):
    """Finding 1. Catches coalescing that lets E3's released replace E1's completed while both wait, so the page
    never sees the verdict (owner decision h): an end state keeps an entry of its own, and the release, replacing
    running, goes after it."""
    page = page_of(fake, tokens, "S1")
    release = fake.hold_loop()
    try:
        fake.hub.publish(job_state(1, "S1", "running", 1))
        fake.hub.publish(job_state(1, "S1", "completed", 2, verdict="Accepted 10/10"))
        fake.hub.publish(job_state(1, "S1", "released", 3))
    finally:
        release.set()
    got = page.receive_many(2)
    assert [(message["state"], message["verdict"], message["seq"]) for message in got] == [
        ("completed", "Accepted 10/10", 1), ("released", None, 2)]
    assert fake.hub.stats.coalesced == 1


@pytest.mark.parametrize("tick_first", [False, True], ids=["drain-then-tick", "tick-then-drain"])
def test_a_ping_in_the_turn_of_a_full_batch_never_closes_a_socket_that_reads(fake: Driver, tokens: Tokens,
                                                                            clock: FakeClock, tick_first: bool):
    """Finding 8. Catches the hub's own messages counted against the events' cap: a ping due in the same turn of the
    loop as a batch of QUEUE_MAX events closed a socket that reads everything (4408), whichever came first."""
    page = page_of(fake, tokens, "S1", scope=SITTING)
    clock.wait_for_waiters(1)

    def ping_due() -> None:
        clock.advance(PING_EVERY_S)
        clock.wait_for_waiters(1)  # the ticker posted its tick and waits again

    release = fake.hold_loop()
    try:
        if tick_first:
            ping_due()
        for k in range(QUEUE_MAX):
            fake.hub.publish(evaluation(k))
        if not tick_first:
            ping_due()
    finally:
        release.set()
    got = page.receive_many(QUEUE_MAX + 1)
    assert sorted(message["type"] for message in got) == ["evaluation"] * QUEUE_MAX + ["ping"]
    assert fake.hub.stats.slow_closed == 0 and not page.ended


def test_a_page_that_asks_without_reading_is_closed_once_its_answers_fill_their_cap(
        fake: Driver, tokens: Tokens, monkeypatch: pytest.MonkeyPatch, json_log: Path):
    """Finding 8's other side. Catches the hub's own messages without a cap: a page that keeps subscribing and never
    reads is closed as slow once CONTROL_MAX answers wait."""
    monkeypatch.setattr(hub_module, "MESSAGES_PER_S", 1000)
    page = page_of(fake, tokens, "S1")
    page.hold()
    for _ in range(CONTROL_MAX + 2):  # the first answer may wait in its send, CONTROL_MAX more in the queue
        page.send({"type": "subscribe", "topic": "system"})
    until(lambda: fake.hub.stats.slow_closed == 1)
    assert [record["queued"] for record in logged(json_log, "hub_slow_client_closed")] == [CONTROL_MAX]


def test_a_database_error_in_an_ownership_check_closes_1011_and_is_logged_once(hubs: Callable[..., Driver],
                                                                              tokens: Tokens, json_log: Path):
    """Finding 3 and nit 3. Catches a database error answered as a refusal, which a monitor page cannot tell from a
    real one and never retries, and counted toward REFUSALS_MAX; and a traceback logged for every failure."""
    def broken(_user: User, _lab_session_id: int) -> bool:
        raise psycopg.OperationalError("the server closed the connection")

    driver = hubs(owns=broken)
    pages = [page_of(driver, tokens, f"FAC00{n}", "faculty") for n in range(2)]
    for page in pages:
        page.send({"type": "subscribe", "topic": "monitor", "id": 7})
    assert [page.closed() for page in pages] == [SERVER_ERROR] * 2
    assert [page.waiting() for page in pages] == [[], []]
    assert [record["failures"] for record in logged(json_log, "hub_subscribe_failed")] == [1]


def test_database_errors_at_auth_close_1011_and_are_logged_once_a_minute(hubs: Callable[..., Driver], tokens: Tokens,
                                                                         clock: FakeClock, json_log: Path):
    """Nit 3. Catches a traceback for every failed auth: in an outage 300 pages retry every few seconds. The first is
    logged, then at most one a RECHECK_S with the failures since the last line."""
    def down(_hashed: str | None, _address: str) -> Caller:
        raise psycopg.OperationalError("the server closed the connection")

    driver = hubs(load=down)

    def fail() -> None:
        page = driver.connect()
        page.send({"type": "auth", "token": tokens.add("S1")})
        assert page.closed() == SERVER_ERROR

    for _ in range(3):
        fail()
    clock.advance(RECHECK_S)
    fail()
    assert [record["failures"] for record in logged(json_log, "hub_auth_failed")] == [1, 3]


def test_a_socket_closed_during_its_query_keeps_the_querys_slot_until_it_returns(hubs: Callable[..., Driver],
                                                                                tokens: Tokens):
    """Finding 4. Catches a slot given back when a socket closes while its query's thread still runs (a native cancel
    frees anyio's slot at once): the next sockets' queries would then reach the database beside the old ones."""
    gate = threading.Event()
    calls: list[str | None] = []

    def slow(hashed: str | None, address: str) -> Caller:
        calls.append(hashed)
        gate.wait(10)
        return tokens.load(hashed, address)

    driver = hubs(load=slow)
    try:
        first = [driver.connect() for _ in range(QUERIES_AT_ONCE)]
        for n, page in enumerate(first):
            page.send({"type": "auth", "token": tokens.add(f"S{n}")})
        until(lambda: len(calls) == QUERIES_AT_ONCE)
        release = driver.hold_loop()
        try:
            for k in range(INBOX_MAX + 1):  # the overflow closes every socket, the four in their queries among them
                driver.hub.publish(evaluation(k))
        finally:
            release.set()
        assert [page.closed() for page in first] == [SLOW] * QUERIES_AT_ONCE
        later = [driver.connect() for _ in range(QUERIES_AT_ONCE)]
        for n, page in enumerate(later):
            page.send({"type": "auth", "token": tokens.add(f"T{n}")})
        until(lambda: driver.call(driver.hub.queries) == (QUERIES_AT_ONCE, QUERIES_AT_ONCE)
              or len(calls) > QUERIES_AT_ONCE)
        assert len(calls) == QUERIES_AT_ONCE, "a closed socket's slot was given back while its query still ran"
    finally:
        gate.set()
    hellos = [page.receive() for page in later]
    assert [hello["type"] if hello else None for hello in hellos] == ["hello"] * QUERIES_AT_ONCE
    assert driver.hub.stats.most_queries == QUERIES_AT_ONCE


def test_a_logout_during_an_auth_query_closes_the_socket_1013_and_its_retry_4401(hubs: Callable[..., Driver],
                                                                                tokens: Tokens):
    """Finding 5. Catches an auth whose query read the session just before a logout ended it: the logout found no
    authenticated socket to close, and the socket would get the user's events until its re-check (60 s)."""
    read, gate = threading.Event(), threading.Event()

    def slow(hashed: str | None, address: str) -> Caller:
        caller = tokens.load(hashed, address)
        read.set()
        gate.wait(10)
        return caller

    driver = hubs(load=slow)
    token = tokens.add("S1")
    page = driver.connect()
    page.send({"type": "auth", "token": token})
    assert read.wait(10)
    tokens.end(token)
    driver.hub.close_token(token_hash(token))  # as the logout route does once end_session() committed
    driver.settle()
    gate.set()
    assert page.closed() == TRY_AGAIN
    retry = driver.connect()
    retry.send({"type": "auth", "token": token})
    assert retry.closed() == UNAUTHORIZED
    assert driver.users() == {}


def test_an_access_query_naming_no_user_closes_the_socket_1011(hubs: Callable[..., Driver], tokens: Tokens):
    """Finding 6. Catches a caller without a user that leaves the socket open with no reader: nothing would ever
    close it, and it would keep its address's unauthenticated slot until the hub stops."""
    driver = hubs(load=lambda hashed, address: Caller(None, address, hashed))
    page = driver.connect()
    page.send({"type": "auth", "token": tokens.add("S1")})
    assert page.closed() == SERVER_ERROR
    assert driver.users() == {}


class UserPage:
    """One of a user's pages as C-5a's live.js behaves (Must 1 and D-238), stepped on the FakeClock: it retries a
    refused or closed socket after min(8 s, 0.5 s x 2^n) x uniform(0.5, 1.0), but not 4401 (the login) nor 4409
    (replaced by a newer page: it waits until its user comes back to it, then reconnects and refetches); it answers
    pings."""

    def __init__(self, driver: Driver, token: str, rng: random.Random) -> None:
        self.driver, self.token, self.rng = driver, token, rng
        self.page: Page | None = None
        self.due: float | None = 0.0  # when it connects again; None while it waits for its user
        self.retry = 0
        self.closes: list[int | None] = []
        self.hellos = 0

    def step(self, now: float) -> None:
        if self.page is not None and self.page.ended:
            code = self.page.close_code
            self.closes.append(code)
            self.page = None
            if code in (UNAUTHORIZED, REPLACED):
                self.due = None
            else:
                self.due = now + min(8.0, 0.5 * 2**self.retry) * self.rng.uniform(0.5, 1.0)
                self.retry += 1
        if self.page is None:
            if self.due is not None and now >= self.due:
                self.page = self.driver.connect()
                self.page.send({"type": "auth", "token": self.token})
                hello = self.page.receive()
                if hello is not None and hello["type"] == "hello":
                    self.hellos += 1
                    self.retry = 0
        else:
            for message in self.page.waiting():
                if message["type"] == "ping":
                    self.page.send({"type": "pong"})

    def focus(self, now: float) -> None:
        """The user clicks back into the page (a focus or visibilitychange event): a waiting page reconnects."""
        if self.page is None and self.due is None:
            self.due = now


def test_four_pages_of_one_user_settle_and_a_focused_page_comes_back(hubs: Callable[..., Driver], tokens: Tokens,
                                                                    clock: FakeClock, json_log: Path):
    """The owner's answer to the code review's finding 2 (D-238). Catches a replaced page told to retry: 4 pages of
    one user (tabs, a phone) would evict each other every few seconds for good. Over 60 s the 4 pages close once in
    all (the oldest, 4409); the page whose user clicks back into it reconnects and replaces the oldest of the others,
    which waits in turn: one more close, then none for another 60 s."""
    driver = hubs()
    token = tokens.add("S1")
    rng = random.Random(5)
    pages = [UserPage(driver, token, rng) for _ in range(4)]
    clock.wait_for_waiters(1)

    def run(seconds: int) -> None:
        for _ in range(seconds):
            for page in pages:
                page.step(clock.monotonic())
            clock.advance(1.0)
            clock.wait_for_waiters(1)
            driver.settle()

    run(60)
    assert [page.closes for page in pages] == [[REPLACED], [], [], []]
    assert driver.users() == {"S1": 3}
    pages[0].focus(clock.monotonic())
    run(60)
    assert [page.closes for page in pages] == [[REPLACED], [REPLACED], [], []]
    assert [page.hellos for page in pages] == [2, 1, 1, 1]
    assert driver.users() == {"S1": 3}
    assert len(logged(json_log, "hub_socket_replaced")) == 2


def test_a_send_after_uvicorn_closed_the_connection_ends_the_socket_quietly(fake: Driver, tokens: Tokens,
                                                                           json_log: Path):
    """Nit 1. Catches a send that fails because uvicorn closed the connection itself (its keepalive ping timed out,
    a second line the plan keeps) logged as an error with a traceback: the peer is gone, as for any disconnect."""
    page = page_of(fake, tokens, "S1")
    page.fail_sends()
    fake.hub.publish(job_state(1, "S1"))
    until(lambda: fake.users() == {})
    assert logged(json_log, "hub_socket_failed") == []


# --- the security review of 2026-12-04 (D-240) ------------------------------------------------------------------------

def test_idle_sockets_reopened_in_a_loop_never_keep_a_page_of_their_address_out(fake: Driver, tokens: Tokens):
    """Finding 2. Catches an address cap held by one client's idle sockets, each reopened as soon as it closes: every
    page behind that gateway (a lab) would be refused for good. At the cap a newcomer closes the address's oldest
    socket that has not sent its auth message (1013); a page sends its auth at once, so it keeps its place."""
    idle = [fake.connect() for _ in range(UNAUTHENTICATED_AN_ADDRESS)]
    assert all(page.accepted for page in idle)
    for n in range(3):
        page = fake.connect()  # a page behind the same gateway
        assert page.accepted, "a page was refused while idle sockets held its address's cap"
        page.auth(tokens.add(f"S{n}"))
        flood = [fake.connect() for _ in range(UNAUTHENTICATED_AN_ADDRESS)]  # the client takes every place again
        assert all(socket.accepted for socket in flood)
    assert [page.closed() for page in idle] == [TRY_AGAIN] * UNAUTHENTICATED_AN_ADDRESS
    assert fake.users() == {"S0": 1, "S1": 1, "S2": 1}
    assert fake.hub.stats.evicted == 3 * UNAUTHENTICATED_AN_ADDRESS
    assert fake.hub.stats.most_unauthenticated == UNAUTHENTICATED_AN_ADDRESS


def test_at_the_socket_cap_the_oldest_idle_socket_of_any_address_gives_its_place(hubs: Callable[..., Driver],
                                                                                  tokens: Tokens,
                                                                                  monkeypatch: pytest.MonkeyPatch):
    """Finding 2 at SOCKETS_MAX. Catches a hub filled by idle sockets of many addresses that refuses every page (a lab
    page's own address has no idle socket there): the oldest idle socket of any address gives its place. A socket
    that sent its auth, its query running or done, never does; with none idle a newcomer is refused, as before."""
    monkeypatch.setattr(hub_module, "SOCKETS_MAX", 3)
    held, started, gate = tokens.add("S2"), threading.Event(), threading.Event()

    def slow(hashed: str | None, address: str) -> Caller:
        if hashed == token_hash(held):
            started.set()
            gate.wait(10)
        return tokens.load(hashed, address)

    driver = hubs(load=slow)
    try:
        member = page_of(driver, tokens, "S1")
        idle = [driver.connect(f"10.0.9.{n}") for n in range(2)]
        page = driver.connect("10.0.0.7")
        assert page.accepted and idle[0].closed() == TRY_AGAIN
        page.send({"type": "auth", "token": held})
        assert started.wait(10)  # its auth sent, its query held
        other = driver.connect("10.0.0.8")
        assert other.accepted and idle[1].closed() == TRY_AGAIN
        other.auth(tokens.add("S3"))
        late = driver.connect("10.0.0.9")
        assert late.refused and late.close_code == TRY_AGAIN
        assert not member.ended
    finally:
        gate.set()
    hello = page.receive()
    assert hello is not None and hello["type"] == "hello"
    assert driver.users() == {"S1": 1, "S2": 1, "S3": 1}
    assert driver.hub.stats.evicted == 2


def test_a_page_of_another_site_is_refused_before_accept_and_takes_no_place(fake: Driver, tokens: Tokens):
    """Finding 3. Catches a handshake from a page of another site taken in, or let to close an idle socket at a cap:
    any site a student opens could then run finding 2 from their browser. A page's Origin must name the host it
    asked (its Host header); no Origin (the Windows client) passes, its token checked as any page's."""
    foreign = ("http://evil.example", "null", "http://testserver.evil.example", "http://testserver:8080",
               "http://[testserver", "")
    for origin in foreign:
        page = fake.connect(origin=origin)
        assert page.refused and page.close_code == TRY_AGAIN, origin
    assert fake.hub.stats.refused == len(foreign)
    idle = [fake.connect() for _ in range(UNAUTHENTICATED_AN_ADDRESS)]
    assert all(page.accepted for page in idle)
    assert fake.connect(origin="http://evil.example").refused
    assert fake.hub.stats.evicted == 0
    for n, origin in enumerate(("http://testserver", "https://TestServer", None)):
        page = fake.connect(origin=origin)
        assert page.accepted, origin
        page.auth(tokens.add(f"S{n}"))
    assert fake.users() == {"S0": 1, "S1": 1, "S2": 1}
    assert fake.hub.stats.evicted == 1  # the first page's place; each frees its own at auth


def test_another_users_logout_during_an_auth_query_leaves_the_auth_in(hubs: Callable[..., Driver], tokens: Tokens):
    """Finding 4. Catches one counter for every session end: any logout (a student looping login and logout) would
    close every auth in flight 1013 and prolong a reconnect storm. Only an end naming the auth's own token or user
    closes it (the code review's finding 5 still holds: its test above); more ends than ENDS_KEPT close it too, as
    the hub can no longer tell."""
    read, gate = threading.Event(), threading.Event()

    def slow(hashed: str | None, address: str) -> Caller:
        caller = tokens.load(hashed, address)
        read.set()
        gate.wait(10)
        return caller

    driver = hubs(load=slow)
    mine, theirs = tokens.add("S1"), tokens.add("S2")
    page = driver.connect()
    page.send({"type": "auth", "token": mine})
    assert read.wait(10)
    tokens.end(theirs)
    driver.hub.close_token(token_hash(theirs))
    for n in range(ENDS_KEPT - 1):  # ENDS_KEPT ends in all while the query ran: the hub still sees each
        driver.hub.close_user(f"X{n}")
    driver.settle()
    gate.set()
    hello = page.receive()
    assert hello is not None and hello["type"] == "hello", "another user's logout closed an auth in flight"
    read.clear()
    gate.clear()
    later = driver.connect()
    later.send({"type": "auth", "token": tokens.add("S4")})
    assert read.wait(10)
    for n in range(ENDS_KEPT + 1):
        driver.hub.close_user(f"Y{n}")
    driver.settle()
    gate.set()
    assert later.closed() == TRY_AGAIN
    assert driver.users() == {"S1": 1}
