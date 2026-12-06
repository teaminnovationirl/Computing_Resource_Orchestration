"""Plan 12.2's step 7 on the real server (slice C-1b; plan 12.3's test_lost_worker.py, renamed because test file names
are unique here). main.py wires the sweep, recovery, E3 and E2; the Kept launcher seam lets a test kill one attempt's
worker as a crash would. A killed worker is marked lost after 6 to 7 s of silence (FR-12), its job released within 2 s
of failing (NFR-07) and queued again within 10 s of the last beat (NFR-08); after its 2 retries the third loss ends the
job (FR-14). Beside a killed worker, one whose beats fail for 8 s is never marked (Must 1 of E4-5): the holds live in
the Liveness that E1 beats through, so the sweep must read that same Liveness.

The first test runs the sweep every quarter second. A lost worker is marked by the first tick after 6 s of silence; at
the production period of 1 s the margin below 7 s is only the tick's own lateness whenever the last beat falls just
after a tick, and the real server's ticks cannot be placed. tests/e4/test_lost_worker.py places them half a period after
the beat and checks the 1 s period; the second test here runs the production period."""
from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Final

import pytest

from app.common.clock import RealClock
from app.common.db import Tx, tx
from app.config import Config
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.launcher import ThreadLauncher
from app.e4_monitoring.liveness import Liveness
from app.e4_monitoring.recovery import REASON_LOST
from tests.e4.workers import end_backend
from tests.helpers import logged
from tests.system.support import (LIFECYCLE, OTHER_STUDENT, SLEEP_C, STUDENT, STUDENT_PASSWORD, Kept, Served, SysDb,
                                  finished, history, login, pool_on, settled_invariants, state_of, submit, submitted,
                                  wait_for)

pytestmark = [pytest.mark.system, pytest.mark.slow]
FR_12_MS: Final = (6000, 7000)  # a lost worker is marked after 6 to 7 s of silence
NFR_07_S: Final = 2.0  # an ended job is released within 2 s
NFR_08_S: Final = 10.0  # a lost worker's job is queued again within 10 s of its last beat
SWEEP_S: Final = 0.25
FAILED_BEATS: Final = 4  # 8 s of failing beats, one every 2 s
STARTED_S: Final = 30.0  # real seconds: bounds on a failing test, never pauses
RUN: Final = [("queued", "E2"), ("admitted", "E2"), ("allocated", "E3"), ("running", "E1")]
LOST: Final = [("failed", "E4"), ("released", "E3")]
NAP_4_C: Final = b"// fake: sleep 4\nint main(void) { return 0; }\n"  # within a Run's 5 s for each input
KEPT_INPUTS: Final = [b"1\n"] * 4  # 16 s of runs: the worker outlives its four failed beats


def started(launcher: Kept, job_id: int, attempt_no: int) -> int:
    """Waits until attempt attempt_no of the job runs: its worker launched, the job running and the attempt's liveness
    row alive. Returns the attempt's id."""

    def alive() -> bool:
        if (job_id, attempt_no) not in launcher.workers or state_of(job_id) != "running":
            return False
        with tx("E4") as t:
            row = t.execute("SELECT w.status::text FROM attempts a JOIN worker_liveness w ON w.attempt_id = a.attempt_id "
                            "WHERE a.job_id = %s AND a.attempt_no = %s", (job_id, attempt_no)).fetchone()
        return row is not None and row[0] == "alive"

    wait_for(alive, STARTED_S, f"attempt {attempt_no} of job {job_id} running")
    with tx("E4") as t:
        row = t.execute("SELECT attempt_id FROM attempts WHERE job_id = %s AND attempt_no = %s",
                        (job_id, attempt_no)).fetchone()
    assert row is not None
    attempt_id: int = row[0]
    return attempt_id


def kill(launcher: Kept, job_id: int, attempt_no: int) -> int:
    """Kills attempt attempt_no's worker once it runs; returns the attempt's id."""
    attempt_id = started(launcher, job_id, attempt_no)
    launcher.workers[job_id, attempt_no].kill()
    return attempt_id


def moves(job_id: int) -> list[tuple[str, str, str, datetime]]:
    """(to_state, actor, reason, at) of each move of the job."""
    with tx("E4") as t:
        rows = t.execute("SELECT to_state::text, actor, reason, at FROM job_state_history WHERE job_id = %s "
                         "ORDER BY event_id", (job_id,)).fetchall()
    return [(state, actor, reason, at) for state, actor, reason, at in rows]


def ended_by_losses(job_id: int, losses: int) -> bool:
    states = [state for state, *_ in moves(job_id)]
    return states.count("failed") == losses and states[-1] == "released"


def silence(attempt_id: int) -> tuple[str, float]:
    """(status, seconds since its last recorded beat) of the attempt's liveness row, on the database's clock."""
    with tx("E4") as t:
        row = t.execute("SELECT status::text, extract(epoch FROM clock_timestamp() - last_beat_at)::float8 "
                        "FROM worker_liveness WHERE attempt_id = %s", (attempt_id,)).fetchone()
    assert row is not None
    return row[0], row[1]


def test_a_killed_worker_is_lost_after_6_to_7_s_requeued_within_10_s_and_its_third_loss_ends_the_job(
        serve: Callable[..., Served], sysdb: SysDb, config: Config, data_dir: Path):
    """FR-12, NFR-07, NFR-08 and FR-14 through main.py's wiring, three times on one job. Catches a sweep that main.py
    never starts or whose losses reach nobody (on_lost), a recovery that does not requeue or requeues past the 2
    retries, and a worker marked lost twice."""
    clock = RealClock()
    runner = FakeRunner(clock)
    launcher = Kept(ThreadLauncher(runner, clock))
    served = serve(dataclasses.replace(config, sweep_s=SWEEP_S), runner=runner, launcher=launcher)
    with served.client() as client:
        job = submitted(submit(client, login(client, STUDENT, STUDENT_PASSWORD), "code_run", "sleep.c", SLEEP_C))
    attempts = [kill(launcher, job, n) for n in (1, 2, 3)]  # each next attempt starts only after the loss before it
    wait_for(lambda: ended_by_losses(job, 3), STARTED_S, "the third loss's release")
    served.stop()

    log = data_dir / "logs" / "server.log"
    losses = logged(log, "worker_lost")
    assert [(line["attempt_id"], line["job_id"]) for line in losses] == [(attempt, job) for attempt in attempts]
    for line in losses:
        assert FR_12_MS[0] < line["silent_ms"] < FR_12_MS[1], line
    assert [line["outcome"] for line in logged(log, "recovered")] == ["requeued", "requeued", "retries_used_up"]
    with pool_on(sysdb.app_url):
        made = moves(job)
        assert [(state, actor) for state, actor, _, _ in made] == (RUN + LOST) * 3
        failed = [i for i, (state, *_) in enumerate(made) if state == "failed"]
        assert [made[i][2] for i in failed] == [REASON_LOST] * 3
        requeues = [made[i + 2] for i in failed[:2]]
        assert [reason for _, _, reason, _ in requeues] == ["requeue 1 of 2", "requeue 2 of 2"]
        for i in failed:
            assert (made[i + 1][3] - made[i][3]).total_seconds() < NFR_07_S
        with tx("E4") as t:
            rows = t.execute("SELECT a.attempt_no, a.started_at IS NOT NULL, a.end_reason, a.verdict, w.status::text, "
                             "w.last_beat_at FROM attempts a JOIN worker_liveness w ON w.attempt_id = a.attempt_id "
                             "WHERE a.job_id = %s ORDER BY a.attempt_no", (job,)).fetchall()
            ended = t.execute("SELECT state::text, retry_count FROM jobs WHERE job_id = %s", (job,)).fetchone()
        assert [row[:5] for row in rows] == [(n, True, "worker_lost", None, "lost") for n in (1, 2, 3)]
        for (_, _, _, queued_at), row in zip(requeues, rows, strict=False):
            assert (queued_at - row[5]).total_seconds() < NFR_08_S
        assert ended == ("released", 2)
    settled_invariants(sysdb.app_url)


def test_a_worker_whose_beats_fail_for_8_s_is_never_marked_while_a_killed_one_beside_it_is(
        serve: Callable[..., Served], sysdb: SysDb, data_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """Must 1 of E4-5 on the real server, with the sweep's production period: each beat of one worker fails on its
    connection for 8 s (its backend ended, as a dropped connection), so its row records no beat past lost_after_s,
    while a killed worker beside it is marked. A failed beat holds its worker in the Liveness E1 beats through, so only
    a sweep reading that same Liveness sees the hold. Catches a sweep given a Liveness of its own: it would mark the
    failing worker lost and requeue a job that runs."""
    failing: dict[int, int] = {}
    guard = threading.Lock()
    beat = Liveness._beat

    def failing_beat(self: Liveness, t: Tx, attempt_id: int) -> bool:
        with guard:
            fail = failing.get(attempt_id, 0) > 0
            if fail:
                failing[attempt_id] -= 1
        if fail:
            end_backend(t, sysdb.owner_url)
        return beat(self, t, attempt_id)

    monkeypatch.setattr(Liveness, "_beat", failing_beat)
    clock = RealClock()
    runner = FakeRunner(clock)
    launcher = Kept(ThreadLauncher(runner, clock))
    served = serve(runner=runner, launcher=launcher)
    with served.client() as client:
        kept = submitted(submit(client, login(client, STUDENT, STUDENT_PASSWORD), "code_run", "nap.c", NAP_4_C,
                                inputs=KEPT_INPUTS))
        killed = submitted(submit(client, login(client, OTHER_STUDENT, STUDENT_PASSWORD), "code_run", "nap.c",
                                  NAP_4_C))
    kept_attempt = started(launcher, kept, 1)
    with guard:
        failing[kept_attempt] = FAILED_BEATS
    killed_attempt = kill(launcher, killed, 1)
    # Until the fourth failure, 8 s after the last recorded beat, or a mark that would stop the beats before it.
    wait_for(lambda: failing[kept_attempt] == 0 or silence(kept_attempt)[0] != "alive", STARTED_S,
             "the fourth failed beat")
    status, silent_s = silence(kept_attempt)
    assert status == "alive" and silent_s > served.config.lost_after_s + 1, (status, silent_s)
    wait_for(lambda: finished(kept) and finished(killed), 60, "both jobs' ends")
    served.stop()

    log = data_dir / "logs" / "server.log"
    assert [(line["attempt_id"], line["job_id"]) for line in logged(log, "worker_lost")] == [(killed_attempt, killed)]
    assert [line["attempt_id"] for line in logged(log, "heartbeat_failed")] == [kept_attempt]
    with pool_on(sysdb.app_url):
        assert [state for state, _ in history(kept)] == list(LIFECYCLE)
        assert [state for state, _ in history(killed)] == [*LIFECYCLE[:4], "failed", "released", *LIFECYCLE]
    settled_invariants(sysdb.app_url)
