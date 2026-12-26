"""The end of a pause on the real server (D-360, slice C-1c): POST /api/admin/resume asks what the server's start asks of
Docker, outside E2's lock, and only then admits again."""
from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from app.common.clock import RealClock
from app.common.types import SANDBOX_FAILING
from app.e1_execution.fake_runner import FakeRunner
from app.e1_execution.sandbox import SandboxError
from tests.helpers import logged
from tests.system.support import (ADMIN, ADMIN_PASSWORD, ECHO_C, OTHER_STUDENT, STUDENT, STUDENT_PASSWORD, Served,
                                  SysDb, bearer, finished, login, settled_invariants, state_of, submit, submitted,
                                  wait_for)

pytestmark = pytest.mark.system
OFF = "Docker does not answer: start Docker Desktop"


class Docker(FakeRunner):
    """A runner whose check() waits at a gate, then fails while off is set."""

    def __init__(self) -> None:
        super().__init__(RealClock())
        self.off = True
        self.asked, self.answer = threading.Event(), threading.Event()

    def check(self) -> dict[str, Any]:
        self.asked.set()
        assert self.answer.wait(10)
        if self.off:
            raise SandboxError(OFF)
        return {}


def test_a_resume_waits_for_docker_without_e2s_lock_and_lets_the_waiting_job_start(serve: Callable[..., Served],
                                                                                   sysdb: SysDb, data_dir: Path):
    """Catches a resume that asks Docker while it holds E2's lock (every submit would wait for as long as Docker hangs),
    one that resumes although Docker is off, and one after which the waiting job does not start."""
    docker = Docker()
    served = serve(runner=docker)
    e2 = served.running.e2
    with served.client() as client, ThreadPoolExecutor(1) as pool:
        admin = bearer(login(client, ADMIN, ADMIN_PASSWORD))
        student = login(client, STUDENT, STUDENT_PASSWORD)
        e2.pause_admission(SANDBOX_FAILING)
        waiting = submitted(submit(client, student, "code_run", "echo.c", ECHO_C, inputs=[b"hi\n"]))
        first = pool.submit(client.post, "/api/admin/resume", headers=admin)
        assert docker.asked.wait(10)
        other = login(client, OTHER_STUDENT, STUDENT_PASSWORD)  # 503 after 3 s if the lock were held
        assert submit(client, other, "code_run", "echo.c", ECHO_C, inputs=[b"hi\n"]).status_code == 201
        docker.answer.set()
        refused = first.result(30)
        assert (refused.status_code, refused.json()) == (409, {"error": OFF})
        assert e2.admission_state().paused and state_of(waiting) == "queued"
        docker.off = False
        resumed = client.post("/api/admin/resume", headers=admin)
        assert (resumed.status_code, resumed.json()) == (200, {"paused": False})
        wait_for(lambda: finished(waiting), 60, "the waiting job's end")
    served.stop()
    [line] = logged(data_dir / "logs" / "server.log", "resumed_by")
    assert (line["user_id"], line["reason"]) == (ADMIN, SANDBOX_FAILING)
    settled_invariants(sysdb.app_url)
