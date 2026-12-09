"""Fixtures of the E1 tests (plan 9.9). E1-1's tests need no database; E1-2's use rig, the real E1Service on a fresh
database (the db fixture of tests/conftest.py). The docker-marked tests (E1-3) use boxes and docker_rig, on real
containers of judge-c:1 (tests/e1/boxes.py), after tests/conftest.py's docker_ready; every other fixture runs on any OS
without Docker."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from typing import Any, Final

import pytest

from pathlib import Path

from app.common.clock import FakeClock, RealClock
from app.e1_execution.fake_runner import FakeRunner
from tests.e1.boxes import Boxes
from tests.e1.rig import Rig
from tests.helpers import TempDb

DOCKER_SETTLE_S: Final = 90.0  # real seconds: a bound on a failing docker test, never a pause


@pytest.fixture
def boxes(docker_ready: None, tmp_path: Path) -> Iterator[Boxes]:
    """A DockerRunner on DATA_DIR tmp_path/data, the test's own instance; its containers are removed afterwards."""
    found = Boxes(tmp_path / "data")
    yield found
    found.clean()


@pytest.fixture
def docker_rig(docker_ready: None, db: TempDb, tmp_path: Path) -> Iterator[Rig]:
    """E1-2's harness on real containers: the real E1Service with the thread launcher on a DockerRunner and a
    RealClock; its containers are removed afterwards."""
    found = Boxes(tmp_path / "data")
    yield Rig(db, found.data, RealClock(), sandbox=found.runner, config=found.config, settle_s=DOCKER_SETTLE_S)
    found.clean()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def runner(clock: FakeClock) -> FakeRunner:
    return FakeRunner(clock)


@pytest.fixture
def rig(db: TempDb, tmp_path: Path, clock: FakeClock) -> Rig:
    """E1-2's harness (tests/e1/rig.py) on a fresh database, DATA_DIR under tmp_path."""
    return Rig(db, tmp_path / "data", clock)


@pytest.fixture
def advancing(clock: FakeClock) -> Callable[..., Any]:
    """advancing(call, *steps): runs call in a thread and, each time it waits on the clock, advances the clock by
    the next step, or calls it when it is a function; returns what call returned. No real time passes. A call that
    still waits after the last step fails the test: the thread is a daemon, so it holds up nothing."""
    def run(call: Callable[[], Any], *steps: float | Callable[[], object]) -> Any:
        future: Future[Any] = Future()

        def target() -> None:
            try:
                future.set_result(call())
            except BaseException as error:  # noqa: BLE001 (raised again in the test's thread by result())
                future.set_exception(error)

        threading.Thread(target=target, daemon=True).start()
        for step in steps:
            clock.wait_for_waiters(1)
            if callable(step):
                step()
            else:
                clock.advance(step)
        return future.result(timeout=10)

    return run
