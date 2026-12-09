"""NFR-08 on real containers (E1-3a, plan "Tests"): test_worker_lost_system.py's first test on SANDBOX_BACKEND=docker.
Each attempt's worker is a child process (SubprocessLauncher on worker_env(), as main.py builds it on Docker), kept by
the Kept seam so the test can kill it as a crash would; the supervisor leaves the silence to E4. The killed worker is
marked lost after 6 to 7 s of silence (FR-12) and its job queued again within 10 s of its last beat (NFR-08); the
recovery's stop kills its container at once, with no grace (design 6, D-266), and confirms it gone before the release
(invariant 4); the third loss ends the job (FR-14).

The program ignores SIGTERM and sleeps past its 5 s, and no worker is left to time it: only a kill ends it. Each attempt
runs in a container of its own, the earlier one already gone, and none is left at the end. With a runner seam main.py
skips the capacity step (ruling 18), so the seed's resource rows stay; the sweep runs every quarter second, as in the
fake test."""
from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

import app.e3_allocation as e3
from app.common.db import tx
from app.common.types import AlreadyReleased, Released
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner, worker_env
from app.e1_execution.launcher import SubprocessLauncher
from app.e4_monitoring.recovery import REASON_LOST
from tests.helpers import logged
from tests.system.support import (STUDENT, STUDENT_PASSWORD, Kept, Served, SysDb, ended_by_losses, kill, login, moves,
                                  pool_on, settled_invariants, started, submit, submitted, wait_for)

pytestmark = [pytest.mark.docker, pytest.mark.system, pytest.mark.slow]
FR_12_MS: Final = (6000, 7000)  # a lost worker is marked after 6 to 7 s of silence
NFR_07_S: Final = 2.0  # an ended job is released within 2 s
NFR_08_S: Final = 10.0  # a lost worker's job is queued again within 10 s of its last beat
SWEEP_S: Final = 0.25
BOUND_S: Final = 60.0  # real seconds: a bound on a failing test, never a pause
RUN: Final = [("queued", "E2"), ("admitted", "E2"), ("allocated", "E3"), ("running", "E1")]
LOST: Final = [("failed", "E4"), ("released", "E3")]
STUBBORN_C: Final = (b"#include <signal.h>\n#include <unistd.h>\n"
                     b"int main(void) { signal(SIGTERM, SIG_IGN); sleep(60); return 0; }\n")


class Watched(DockerRunner):
    """The server's DockerRunner, keeping each stop it is asked for as (name, grace_s)."""

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.stops: list[tuple[str, float]] = []

    def stop(self, name: str, grace_s: float) -> None:
        self.stops.append((name, grace_s))
        super().stop(name, grace_s)


def test_a_killed_worker_childs_container_is_killed_at_once_and_gone_before_its_release(
        docker_serve: Callable[..., Served], docker_config: Config, sysdb: SysDb, data_dir: Path,
        monkeypatch: pytest.MonkeyPatch):
    """FR-12, NFR-07, NFR-08 and FR-14 on Docker, three times on one job. Catches a recovery's stop that keeps the
    supervisor's grace, a release while the job's container still exists, a requeued attempt beside the earlier
    attempt's container, and a worker child that cannot reach the boxes the server lists (its environment)."""
    cfg = dataclasses.replace(docker_config, sweep_s=SWEEP_S)
    runner = Watched(cfg)
    launcher = Kept(SubprocessLauncher(env=worker_env(cfg)))
    at_release: list[list[str]] = []  # the job's containers as each release begins
    release = e3.release

    def watched_release(job_id: int) -> Released | AlreadyReleased:
        at_release.append(runner.list_sandboxes(job_id))
        return release(job_id)

    monkeypatch.setattr(e3, "release", watched_release)
    served = docker_serve(cfg, runner=runner, launcher=launcher)
    with served.client() as client:
        job = submitted(submit(client, login(client, STUDENT, STUDENT_PASSWORD), "code_run", "stubborn.c", STUBBORN_C))
    attempts: list[int] = []
    running: list[list[str]] = []  # the job's containers while each attempt runs
    for n in (1, 2, 3):  # each next attempt starts only after the loss before it
        started(launcher, job, n, BOUND_S)
        wait_for(lambda n=n: f"job-{job}-a{n}" in runner.list_sandboxes(job), BOUND_S, f"attempt {n}'s container")
        running.append(runner.list_sandboxes(job))
        attempts.append(kill(launcher, job, n))
    wait_for(lambda: ended_by_losses(job, 3), BOUND_S, "the third loss's release")
    left = runner.list_sandboxes()
    served.stop()

    assert running == [[f"job-{job}-a{n}"] for n in (1, 2, 3)]
    assert runner.stops == [(f"job-{job}-a{n}", 0.0) for n in (1, 2, 3)]  # the recovery's, at once
    assert at_release == [[], [], []]
    assert left == []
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
