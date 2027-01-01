"""Plan 12.3's test_burst on the real server (slice C-1b): 60 Submits at once, each from its own student (a session made
as login makes one), every 503 retried after its Retry-After, under each policy, set by an administrator through PUT
/api/admin/policy. Every job completes, each starts within 5 s of the capacity it needs being free, and admission
follows the policy's order.

An administrator's cpu_bound job holds every allocatable millicore while the burst arrives, so all 60 jobs wait together
when it ends and the whole admission order is the policy's: arrival order under fcfs; under need, the code_eval Submits
(need class 2 here) before the code_run Runs (class 3), each class in arrival order (none waits the 60 s guard). Every
burst job takes 1000 millicores, so the k-th admitted (from 0) needs the blocker's release, and from the 28th on the
release of k - 27 burst jobs. The burst runs outside a sitting (approved), where a Submit has class 3 like a Run since
E2-8, so the test gives its database's code_eval class 2."""
from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

import httpx
import pytest

from app.common.db import Tx, tx
from app.config import Config
from tests.e4.support import make_accounts, session_for
from tests.system.support import (ACCEPTED_C, ADMIN, ADMIN_PASSWORD, ECHO_C, PROBLEM, Served, SysDb, bearer,
                                  finished, login, pool_on, publish_problem, settled_invariants, state_of, submit,
                                  submitted, wait_for)

pytestmark = [pytest.mark.system, pytest.mark.slow]
BURST: Final = 60
START_S: Final = 5.0  # each job starts within 5 s while capacity is free (plan 12.3)
JOB_CPU: Final = 1000  # JUDGE_CPU_MILLICORES and the C Run profile's millicores
BLOCKER_RAM: Final = 256
TRIES: Final = 30  # a bound on a failing test: each try after a 503 waits its Retry-After
BLOCK_C: Final = b"// fake: sleep 15\nint main(void) { return 0; }\n"  # outlasts the burst's arrival
CYCLE_S: Final = 30.0  # the admission period, as in test_swaps: within START_S only capacity_changed's wake admits


@dataclass
class Sent:
    """What one student's page saw: each status, each 503's Retry-After, and the job it got."""
    statuses: list[int] = field(default_factory=list)
    retry_after: list[str | None] = field(default_factory=list)
    reply: dict[str, Any] = field(default_factory=dict)
    error: BaseException | None = None


def send(url: str, token: str, k: int, barrier: threading.Barrier, sent: Sent) -> None:
    """Student k's Submit, sent once all 60 are ready: a code_eval of problem 12 for even k, a code_run for odd k.
    A 503 is tried again after its Retry-After, as a page does."""
    pause = threading.Event()
    try:
        with httpx.Client(base_url=url, timeout=30) as client:
            barrier.wait(30)
            for _ in range(TRIES):
                if k % 2 == 0:
                    reply = submit(client, token, "code_eval", "prog.c", ACCEPTED_C, problem_id=PROBLEM)
                else:
                    reply = submit(client, token, "code_run", "echo.c", ECHO_C, inputs=[b"hi\n"])
                sent.statuses.append(reply.status_code)
                if reply.status_code != 503:
                    sent.reply = reply.json()
                    return
                after = reply.headers.get("Retry-After")
                sent.retry_after.append(after)
                pause.wait(int(after or 1))
    except BaseException as exc:  # noqa: BLE001 (handed to the test's thread, which raises it)
        sent.error = exc


def burst(served: Served, tokens: list[str]) -> tuple[list[int], list[Sent]]:
    """The students of tokens submit at once; returns the job ids in student order and what each page saw."""
    barrier = threading.Barrier(BURST)
    sent = [Sent() for _ in range(BURST)]
    threads = [threading.Thread(target=send, args=(served.url, token, k, barrier, sent[k]), name=f"student-{k}")
               for k, token in enumerate(tokens)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(TRIES * 5)
        assert not thread.is_alive(), thread.name
    for one in sent:
        if one.error is not None:
            raise one.error
    for one in sent:
        assert one.statuses[-1] == 201 and set(one.statuses[:-1]) <= {503}, one.statuses
        assert all(after is not None and int(after) >= 1 for after in one.retry_after), one.retry_after
    return [one.reply["job_id"] for one in sent], sent


def all_released(jobs: list[int]) -> bool:
    with tx("E4") as t:
        row = t.execute("SELECT count(*) FROM jobs WHERE job_id = ANY(%s) AND state = 'released'", (jobs,)).fetchone()
    return row is not None and row[0] == len(jobs)


def at_of(t: Tx, state: str, jobs: list[int]) -> dict[int, datetime]:
    rows = t.execute("SELECT job_id, at FROM job_state_history WHERE to_state = %s AND job_id = ANY(%s)",
                     (state, jobs)).fetchall()
    return {job_id: at for job_id, at in rows}


@pytest.mark.parametrize("policy", ["fcfs", "need"])
def test_60_submits_at_once_all_complete_promptly_in_the_policys_order(serve: Callable[..., Served], sysdb: SysDb,
                                                                      config: Config, policy: str):
    """Catches an admission order that is not the policy's (a policy switch that does not reach E2, a need order
    that ignores the class), a release whose capacity_changed() does not wake admission (the next jobs would wait for
    the 30 s cycle), a burst that loses or doubles a job, and a 503 without its Retry-After."""
    served = serve(dataclasses.replace(config, admission_cycle_s=CYCLE_S))
    publish_problem()
    with tx("E2") as t:  # two classes, so that the policies' orders differ
        t.execute("UPDATE workload_types SET default_need_class = 2 WHERE type_code = 'code_eval'")
    tokens = [session_for(user_id) for user_id, _ in make_accounts(BURST)]
    with tx("E4") as t:
        cpu = t.execute("SELECT total - reserved FROM resources WHERE kind = 'cpu'").fetchone()
        ram = t.execute("SELECT total - reserved FROM resources WHERE kind = 'ram'").fetchone()
    assert cpu is not None and ram is not None
    slots: int = cpu[0] // JOB_CPU
    with served.client() as client:
        admin = login(client, ADMIN, ADMIN_PASSWORD)
        reply = client.put("/api/admin/policy", headers=bearer(admin), json={"policy": policy})
        assert reply.status_code == 200 and reply.json() == {"policy": policy}, reply.text
        blocker = submitted(submit(client, admin, "cpu_bound", "block.c", BLOCK_C, cpu_millicores=cpu[0],
                                   ram_mib=BLOCKER_RAM, vram_mib=0, time_limit_s=60))
    wait_for(lambda: state_of(blocker) == "running", 30, "the blocker's start")
    jobs, sent = burst(served, tokens)
    assert len(set(jobs)) == BURST
    wait_for(lambda: all_released(jobs), 120, "every burst job's release")
    served.stop()

    with pool_on(sysdb.app_url):
        assert all(finished(job) for job in jobs)
        with tx("E4") as t:
            rows = t.execute("SELECT job_id, need_class, submitted_at FROM jobs WHERE job_id = ANY(%s)",
                             (jobs,)).fetchall()
            admitted = [job_id for (job_id,) in t.execute(
                "SELECT job_id FROM job_state_history WHERE to_state = 'admitted' AND job_id = ANY(%s) "
                "ORDER BY event_id", (jobs,)).fetchall()]
            started, released = at_of(t, "running", jobs), at_of(t, "released", jobs)
            freed = at_of(t, "released", [blocker])[blocker]
            verdicts = dict(t.execute("SELECT job_id, verdict FROM attempts WHERE job_id = ANY(%s)", (jobs,)).fetchall())
            largest = t.execute("SELECT sum(ram_mib) FROM (SELECT ram_mib FROM jobs WHERE job_id = ANY(%s) "
                                "ORDER BY ram_mib DESC LIMIT %s) most", (jobs, slots)).fetchone()
    assert largest is not None and largest[0] <= ram[0]  # only the CPU binds, a playground Run's memory included (D-335)
    assert [one.reply["need_class"] for one in sent] == [2 if k % 2 == 0 else 3 for k in range(BURST)]
    assert max(at for _, _, at in rows) < freed  # the whole burst waited behind the blocker
    fcfs = [job_id for job_id, _, _ in sorted(rows, key=lambda row: (row[2], row[0]))]
    need = [job_id for job_id, _, _ in sorted(rows, key=lambda row: (row[1], row[2], row[0]))]
    assert fcfs != need  # the two orders differ, so the check tells the policies apart
    assert admitted == (fcfs if policy == "fcfs" else need)
    ends = sorted(released.values())
    for k, job in enumerate(admitted):
        free = freed if k < slots else ends[k - slots]
        assert (started[job] - free).total_seconds() < START_S, (k, job)
    assert {verdicts[job] for job in jobs[0::2]} == {"Accepted 10/10"}
    assert {verdicts[job] for job in jobs[1::2]} == {"Ran 1"}
    settled_invariants(sysdb.app_url)
