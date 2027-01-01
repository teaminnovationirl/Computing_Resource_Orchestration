"""E4-5's liveness (plan 10.5 and 10.9, PRODUCT_SPEC section 20, D-222 to D-224, the owner's Must 1 and second
review of 2026-12-04): the four E4Port methods and the sweep's statement on the liveness pool, and the holds that
keep the sweep off a worker whose beat is in flight (30 s at most) or failed (lost_after_s after the failure).

Every test runs on its own database (fixture db) with a liveness pool of its own and a FakeClock for the holds; last
beats are moved back instead of slept (plan 15.6). Each docstring names the bug the test catches.
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import psycopg
import pytest

import app.common.db as common_db
from app.common.clock import FakeClock
from app.common.db import Tx, tx
from app.e4_monitoring.liveness import E4Service, Liveness, Lost, open_liveness_pool
from app.e4_monitoring.state import transition
from tests.e4.workers import LOST_AFTER_S, Beats, Pool, age, row_of, running_attempt, wait_until_unlocked
from tests.helpers import TempDb, assert_invariants, logged

RACES = 100


@pytest.fixture
def lpool(db: TempDb) -> Iterator[Pool]:
    pool = open_liveness_pool(db.app_url)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def beats(db: TempDb, lpool: Pool, clock: FakeClock) -> Beats:
    return Beats(lpool, clock, db.owner_url)


@pytest.fixture
def e4(db: TempDb, beats: Beats) -> E4Service:
    return E4Service(beats, db.stubs.hub.publish, db.stubs.hub.close_users)


def marked(lost: list[Lost]) -> list[tuple[int, int]]:
    return [(w.attempt_id, w.job_id) for w in lost]


def test_the_liveness_pool_has_2_connections_a_1_s_wait_and_its_timeouts(lpool: Pool):
    """Catches decision 7's pool drifting: more than 2 connections, psycopg_pool's 30 s wait, or the statement and
    idle timeouts missing (a hung beat would keep its connection and its row)."""
    stats = lpool.get_stats()
    assert (stats["pool_min"], stats["pool_max"], lpool.timeout) == (2, 2, 1.0)
    with tx("E4", pool=lpool) as cur:
        assert cur.execute("SHOW statement_timeout").fetchone() == ("2s",)
        assert cur.execute("SHOW idle_in_transaction_session_timeout").fetchone() == ("5s",)
    assert_invariants()


def test_a_beat_moves_the_last_beat_only_while_the_worker_is_alive(db: TempDb, e4: E4Service):
    """Catches a beat without status = 'alive' (plan 10.5: it would revive a closed row), a second register that
    moves the row, and a beat that is not recorded."""
    _, attempt = running_attempt()
    e4.register_worker(attempt)
    first = row_of(db, attempt)
    assert first is not None and first[0] == "alive"
    e4.register_worker(attempt)
    assert row_of(db, attempt) == first
    assert e4.heartbeat(attempt) is True
    beat = row_of(db, attempt)
    assert beat is not None and beat[0] == "alive" and beat[1] > first[1]
    assert e4.close_worker(attempt) is True
    assert e4.close_worker(attempt) is False
    assert e4.heartbeat(attempt) is False
    assert row_of(db, attempt) == ("closed", beat[1])
    assert_invariants()


def test_a_late_beat_after_lost_answers_false_and_changes_nothing(db: TempDb, beats: Beats):
    """Catches a late heartbeat from a lost worker that revives it or moves its last beat (hard invariant 8)."""
    job, attempt = running_attempt()
    beats.register_worker(attempt)
    age(db, attempt, 6.5)
    lost = beats.mark_lost()
    assert marked(lost) == [(attempt, job)] and 6500 <= lost[0].silent_ms < 8000
    before = row_of(db, attempt)
    assert before is not None and before[0] == "lost"
    assert beats.heartbeat(attempt) is False
    assert row_of(db, attempt) == before
    assert_invariants()


def test_four_sweeps_at_once_mark_a_silent_worker_lost_once(db: TempDb, clock: FakeClock):
    """Catches a sweep without status = 'alive' (plan 10.5): sweeps meeting one silent worker would each mark it,
    and one loss would start several recoveries. 4 sweeps on 4 connections at a Barrier, 100 runs."""
    pool = open_liveness_pool(db.app_url, size=4)
    try:
        liveness = Liveness(pool, clock, LOST_AFTER_S)
        job, attempt = running_attempt()
        liveness.register_worker(attempt)
        barrier = threading.Barrier(4)

        def sweep(_: int) -> list[Lost]:
            barrier.wait(10)
            return liveness.mark_lost()

        with ThreadPoolExecutor(4) as workers:
            for _ in range(RACES):
                age(db, attempt, 10.0)
                found = [w for lost in workers.map(sweep, range(4)) for w in lost]
                assert marked(found) == [(attempt, job)]
                assert (row_of(db, attempt) or ("none",))[0] == "lost"
    finally:
        pool.close()
    assert_invariants()


def test_close_worker_against_the_sweep_has_exactly_one_winner(db: TempDb, beats: Beats):
    """Catches close_worker or the sweep without status = 'alive': both would own one attempt's end, so E1 would
    save it while E4 recovers it (D-08). close_worker and a sweep at a Barrier, 100 runs."""
    job, attempt = running_attempt()
    beats.register_worker(attempt)
    barrier = threading.Barrier(2)

    def close() -> bool:
        barrier.wait(10)
        return beats.close_worker(attempt)

    def sweep() -> bool:
        barrier.wait(10)
        return marked(beats.mark_lost()) == [(attempt, job)]

    wins = {True: 0, False: 0}
    with ThreadPoolExecutor(2) as workers:
        for _ in range(RACES):
            age(db, attempt, 10.0)
            closing, sweeping = workers.submit(close), workers.submit(sweep)
            closed, lost = closing.result(10), sweeping.result(10)
            assert closed != lost
            status = row_of(db, attempt)
            assert status is not None and status[0] == ("closed" if closed else "lost")
            wins[closed] += 1
    assert sum(wins.values()) == RACES
    assert_invariants()


def test_reopen_worker_gives_back_only_a_closed_row_of_a_running_jobs_open_attempt(db: TempDb, e4: E4Service):
    """Catches reopen_worker without status = 'closed' (it would revive a lost worker whose recovery is under way,
    D-08), one that moves the last beat (the sweep must find the row silent, D-222), and one that reopens the row of
    an ended attempt or of a job no longer running (decision 4: alive without a run, hard invariant 8)."""
    _, attempt = running_attempt()
    assert e4.reopen_worker(attempt) is False  # no row: register failed (D-223)
    e4.register_worker(attempt)
    assert e4.reopen_worker(attempt) is False  # alive: the sweep's to find
    assert e4.heartbeat(attempt) is True
    beat = row_of(db, attempt)
    assert beat is not None and beat[0] == "alive"
    assert e4.close_worker(attempt) is True
    assert e4.reopen_worker(attempt) is True
    assert row_of(db, attempt) == ("alive", beat[1])
    assert e4.reopen_worker(attempt) is False
    age(db, attempt, 1.0, status="lost")
    lost = row_of(db, attempt)
    assert e4.reopen_worker(attempt) is False
    assert row_of(db, attempt) == lost

    _, ended = running_attempt()
    e4.register_worker(ended)
    assert e4.close_worker(ended) is True
    with tx("E1") as cur:
        cur.execute("UPDATE attempts SET ended_at = clock_timestamp(), end_reason = 'completed' "
                    "WHERE attempt_id = %s", (ended,))
    assert e4.reopen_worker(ended) is False
    assert (row_of(db, ended) or ("none",))[0] == "closed"

    job, stopped = running_attempt()
    e4.register_worker(stopped)
    assert e4.close_worker(stopped) is True
    with tx("E4") as cur:
        transition(cur, job, "failed", "E4", "test: no longer running")
    assert e4.reopen_worker(stopped) is False
    assert (row_of(db, stopped) or ("none",))[0] == "closed"
    assert_invariants()


def test_a_beat_5_9_s_old_stays_alive_and_one_6_1_s_old_is_marked(db: TempDb, beats: Beats):
    """Catches a sweep that marks before lost_after_s of silence or misses a worker past it (FR-12); the beats are
    moved back instead of slept (plan 15.6)."""
    _, young = running_attempt()
    job, old = running_attempt()
    beats.register_worker(young)
    beats.register_worker(old)
    age(db, young, 5.9)
    age(db, old, 6.1)
    lost = beats.mark_lost()
    assert marked(lost) == [(old, job)] and 6100 <= lost[0].silent_ms < 7000
    assert (row_of(db, young) or ("none",))[0] == "alive"
    assert_invariants()


def test_a_beat_that_meets_a_dropped_connection_answers_true_and_holds_its_worker_6_s(
        db: TempDb, beats: Beats, clock: FakeClock, json_log: Path):
    """Catches heartbeat() raising on a database error (E1 would kill a healthy worker, decision 1), a log line per
    failure, and the owner's Must 1: a failed beat that does not hold its worker, that holds it longer or shorter
    than lost_after_s after the failure, or a recorded beat that leaves the hold in place."""
    job, attempt = running_attempt()
    beats.register_worker(attempt)
    beats.drop.add(attempt)
    assert beats.heartbeat(attempt) is True
    clock.advance(1.0)
    assert beats.heartbeat(attempt) is True  # the last failure: held until 7.0
    age(db, attempt, 30.0)
    clock.advance(5.9)
    assert beats.mark_lost() == []
    clock.advance(0.2)
    assert marked(beats.mark_lost()) == [(attempt, job)]

    _, other = running_attempt()
    beats.register_worker(other)
    beats.drop.add(other)
    assert beats.heartbeat(other) is True  # held until 13.1
    beats.drop.discard(other)
    assert beats.heartbeat(other) is True  # recorded: the hold ends
    age(db, other, 30.0)
    assert [w.attempt_id for w in beats.mark_lost()] == [other]

    clock.advance(60.0)
    beats.drop.add(other)
    age(db, other, 0.0)
    assert beats.heartbeat(other) is True
    failed = logged(json_log, "heartbeat_failed")
    assert [(r["attempt_id"], r["failed"]) for r in failed] == [(attempt, 1), (other, 3)]
    assert_invariants()


def test_a_beat_that_waits_out_the_liveness_pool_answers_true_and_holds_its_worker(
        db: TempDb, beats: Beats, lpool: Pool, json_log: Path):
    """Catches PoolTimeout left out of the errors a beat survives (decision 7's 1 s wait for a connection): with both
    liveness connections held, the beat must answer True and hold its worker, or E1 would kill a healthy worker and
    spend a retry (decision 1)."""
    _, attempt = running_attempt()
    beats.register_worker(attempt)
    with lpool.connection(), lpool.connection():
        assert beats.heartbeat(attempt) is True
    assert beats.held() == [attempt]
    assert [(r["attempt_id"], r["error"]) for r in logged(json_log, "heartbeat_failed")] == [(attempt, "PoolTimeout")]
    assert_invariants()


def test_a_beat_that_waits_out_the_statement_timeout_answers_true_and_holds_its_worker(
        db: TempDb, beats: Beats, json_log: Path):
    """Catches QueryCanceled left out of the errors a beat survives (decision 7's 2 s statement_timeout): a beat whose
    UPDATE waits on its row's lock is cancelled, and it must answer True and hold its worker."""
    _, attempt = running_attempt()
    beats.register_worker(attempt)
    with psycopg.connect(db.owner_url) as owner:
        owner.execute("SELECT 1 FROM worker_liveness WHERE attempt_id = %s FOR UPDATE", (attempt,))
        assert beats.heartbeat(attempt) is True
        owner.rollback()
    assert beats.held() == [attempt]
    assert [(r["attempt_id"], r["error"], r["sqlstate"]) for r in logged(json_log, "heartbeat_failed")] == \
           [(attempt, "QueryCanceled", "57014")]
    assert_invariants()


def test_heartbeat_failed_counts_each_kind_since_its_last_line_and_names_the_error(
        db: TempDb, beats: Beats, lpool: Pool, clock: FakeClock, json_log: Path):
    """Catches a heartbeat_failed line that names only the failure that wrote it (E45-SF-2): a database restart between
    two lines would never be named, and its count would read as one attempt's. The line counts each kind of failure
    since the last line (errors), says how many workers a failed beat holds now (held; a hold that has ended is not
    counted), and gives the error's first line (detail)."""
    _, first = running_attempt()
    _, second = running_attempt()
    _, third = running_attempt()
    for attempt in (first, second, third):
        beats.register_worker(attempt)
    beats.drop.add(first)
    assert beats.heartbeat(first) is True  # 0.0: the first line
    clock.advance(1.0)
    with lpool.connection(timeout=10), lpool.connection(timeout=10):
        assert beats.heartbeat(second) is True  # 1.0: a PoolTimeout, counted
        assert beats.heartbeat(third) is True  # 1.0: another, held until 7.0
    clock.advance(57.0)
    assert beats.heartbeat(first) is True  # 58.0: dropped again, counted, held until 64.0
    clock.advance(2.0)
    with lpool.connection(timeout=10), lpool.connection(timeout=10):
        assert beats.heartbeat(second) is True  # 60.0: the second line, second held until 66.0
    lines = logged(json_log, "heartbeat_failed")
    dropped = lines[0]["error"]
    assert dropped != "PoolTimeout"
    assert [(r["attempt_id"], r["failed"], r["errors"], r["held"]) for r in lines] == [
        (first, 1, {dropped: 1}, 1), (second, 4, {dropped: 1, "PoolTimeout": 3}, 2)]
    assert all(len(r["detail"].splitlines()) == 1 and len(r["detail"]) <= 200 for r in lines)
    assert_invariants()

class Refused(Liveness):
    """A Liveness whose beat meets a statement error, as a lost grant would give it: E4's role may not write attempts
    (E1's table), so the statement fails with 42501."""

    def _beat(self, t: Tx, attempt_id: int) -> bool:
        t.execute("UPDATE attempts SET ended_at = ended_at WHERE attempt_id = %(a)s", {"a": attempt_id})
        return super()._beat(t, attempt_id)


def test_a_beat_that_meets_a_statement_error_raises_and_holds_nobody(
        db: TempDb, lpool: Pool, clock: FakeClock, json_log: Path):
    """Catches a statement error (a lost grant, 42501) answered True as a connection error is (E45-SF-3): each beat
    would hold its worker, and the sweep, failing the same way, would mark nobody, with one heartbeat_failed line a
    minute. It raises for E1 (D-220), and its in-flight entry goes, so a worker E1 then kills is found on time."""
    liveness = Refused(lpool, clock, LOST_AFTER_S)
    job, attempt = running_attempt()
    liveness.register_worker(attempt)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        liveness.heartbeat(attempt)
    assert liveness.held() == []
    assert logged(json_log, "heartbeat_failed") == []
    age(db, attempt, 6.1)
    assert marked(liveness.mark_lost()) == [(attempt, job)]
    assert_invariants()

def test_a_beat_in_flight_holds_its_worker_and_its_failure_then_holds_it_6_s(
        db: TempDb, beats: Beats, clock: FakeClock):
    """Catches Must 1's in-flight part off: a beat delayed inside its transaction (the beat before it slow to
    commit) leaves a live worker to the sweep. Once the beat fails, the hold runs lost_after_s from the failure,
    not from the beat's start."""
    job, attempt = running_attempt()
    beats.register_worker(attempt)
    age(db, attempt, 6.1)
    beats.block_before.add(attempt)
    beats.drop.add(attempt)
    with ThreadPoolExecutor(1) as worker:
        beat = worker.submit(beats.heartbeat, attempt)
        assert beats.blocked.wait(10)
        assert beats.mark_lost() == []
        clock.advance(10.0)
        assert beats.mark_lost() == []
        beats.release.set()
        assert beat.result(10) is True
    clock.advance(5.9)
    assert beats.mark_lost() == []
    clock.advance(0.2)
    assert marked(beats.mark_lost()) == [(attempt, job)]
    assert_invariants()


def test_a_beat_in_flight_holds_its_worker_30_s_at_most(db: TempDb, beats: Beats, clock: FakeClock):
    """Catches the in-flight hold without its bound (the owner's second review): a beat hung on a dead connection or
    a stuck flush would hide a worker that died meanwhile for as long as it hangs, and its job would keep its
    resources. Blocked before its UPDATE with an old last beat: unmarked at 29.9 s, marked past 30 s."""
    job, attempt = running_attempt()
    beats.register_worker(attempt)
    age(db, attempt, 10.0)
    beats.block_before.add(attempt)
    with ThreadPoolExecutor(1) as worker:
        beat = worker.submit(beats.heartbeat, attempt)
        assert beats.blocked.wait(10)
        clock.advance(29.9)
        assert beats.mark_lost() == []
        clock.advance(0.2)
        assert marked(beats.mark_lost()) == [(attempt, job)]
        beats.release.set()
        assert beat.result(10) is False  # lost meanwhile: the late beat matches nothing
    assert (row_of(db, attempt) or ("none",))[0] == "lost"
    assert_invariants()


def test_a_beat_stuck_after_its_update_loses_its_session_and_its_row_lock(db: TempDb, clock: FakeClock):
    """Catches the liveness pool without idle_in_transaction_session_timeout (the owner's second review): a beat
    whose connection dies after its UPDATE keeps its row locked until the server notices, hours with the default
    keepalives, and past the 30 s bound every sweep would wait on that row and fail. This pool ends an idle
    transaction after 0.2 s."""
    pool = open_liveness_pool(db.app_url, idle_tx_timeout_ms=200)
    try:
        beats = Beats(pool, clock, db.owner_url)
        job, attempt = running_attempt()
        beats.register_worker(attempt)
        age(db, attempt, 10.0)
        beats.block_after.add(attempt)
        with ThreadPoolExecutor(1) as worker:
            beat = worker.submit(beats.heartbeat, attempt)
            assert beats.blocked.wait(10)
            wait_until_unlocked(db, attempt)
            clock.advance(30.1)
            assert marked(beats.mark_lost()) == [(attempt, job)]
            beats.release.set()
            assert beat.result(10) is True  # its COMMIT meets the ended session: a failed beat
    finally:
        pool.close()
    assert_invariants()


def test_beats_get_through_while_every_connection_of_the_main_pool_is_held(
        db: TempDb, beats: Beats, json_log: Path):
    """Catches heartbeat on the main pool (decision 7): requests holding its connections would make beats wait 30 s
    and fail, and live workers would look silent."""
    _, attempt = running_attempt()
    beats.register_worker(attempt)
    before = row_of(db, attempt)
    pool = common_db._pool  # pyright: ignore[reportPrivateUsage]
    assert pool is not None and before is not None
    with ExitStack() as held:
        for _ in range(4):
            held.enter_context(pool.connection())
        assert beats.heartbeat(attempt) is True
    after = row_of(db, attempt)
    assert after is not None and after[1] > before[1]
    assert logged(json_log, "heartbeat_failed") == []
    assert_invariants()


def test_e4_service_publishes_through_what_it_was_given(db: TempDb, e4: E4Service):
    """Catches E4Service dropping an event or sending it elsewhere (message 12)."""
    e4.publish({"type": "alert", "kind": "test", "job_id": None, "detail": "x"})
    assert db.stubs.hub.events[-1] == {"type": "alert", "kind": "test", "job_id": None, "detail": "x"}
    assert_invariants()
