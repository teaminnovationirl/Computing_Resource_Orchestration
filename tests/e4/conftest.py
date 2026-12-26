"""Fixtures of the E4 API tests (plan 10.9): the API on a fresh database with the stubs behind the ports, a
DATA_DIR with its five folders, a FakeClock for the throttle and the hub, bcrypt counted by Checks, and the app's hub
started on a loop of its own (live); or a hub alone, without a database (hubs, fake)."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.common.clock import FakeClock
from app.common.ports import Engines, install as install_engines
from app.config import Config
from app.e2_scheduling import E2Service
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import Auth
from app.e4_monitoring.hub import Hub
from tests.e4.sockets import Driver, Tokens, hub_app, no_owner
from tests.e4.support import CHEAP_DUMMY, Checks, Hashes
from tests.helpers import TempDb, load_seed

FOLDERS = ("spool", "payloads", "runs", "problems", "logs")
ADDRESS = "10.0.0.1"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    for name in FOLDERS:
        (tmp_path / name).mkdir()
    return tmp_path


@pytest.fixture
def config(data_dir: Path) -> Config:
    return Config(data_dir=data_dir)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000.0)


@pytest.fixture
def checks() -> Checks:
    return Checks()


@pytest.fixture
def hashes() -> Hashes:
    return Hashes()


@pytest.fixture
def auth(config: Config, clock: FakeClock, checks: Checks, hashes: Hashes) -> Auth:
    return Auth(config, clock, dummy_hash=CHEAP_DUMMY, check=checks, make=hashes.make)


@pytest.fixture
def app(db: TempDb, config: Config, clock: FakeClock, auth: Auth) -> FastAPI:
    """E4's API as C-1's main.py will build it: no docs routes, so app.routes holds only declared routes."""
    made = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install(made, config, clock, auth=auth)
    return made


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client at ADDRESS; a 500 comes back as a reply, not as the exception."""
    with TestClient(app, raise_server_exceptions=False, client=(ADDRESS, 50000)) as made:
        yield made


@pytest.fixture
def live(app: FastAPI, clock: FakeClock) -> Iterator[Callable[..., Driver]]:
    """Starts the app's hub on a loop thread of its own, as C-1's lifespan will on uvicorn's loop; given keyword
    arguments, a Hub(clock, **them) first replaces the app's. Every hub started is stopped afterwards."""
    started: list[Driver] = []

    def start(**kwargs: Any) -> Driver:
        if kwargs:
            app.state.hub = app.state.e4.hub = Hub(clock, **kwargs)
        driver = Driver(app, app.state.hub)
        started.append(driver)
        return driver

    yield start
    for driver in started:
        driver.close()


@pytest.fixture
def tokens() -> Tokens:
    return Tokens()


@pytest.fixture
def hubs(clock: FakeClock, tokens: Tokens) -> Iterator[Callable[..., Driver]]:
    """Starts hubs on the FakeClock with the Tokens' access query, no owner and close_wait_s 0.2 unless given; all
    stopped after."""
    started: list[Driver] = []

    def start(**kwargs: Any) -> Driver:
        hub = Hub(clock, **{"load": tokens.load, "owns": no_owner, "close_wait_s": 0.2, **kwargs})
        driver = Driver(hub_app(hub), hub)
        started.append(driver)
        return driver

    yield start
    for driver in started:
        driver.close()


@pytest.fixture
def fake(hubs: Callable[..., Driver]) -> Driver:
    return hubs()


@dataclass
class RealE2:
    service: E2Service
    config: Config


@pytest.fixture
def seeded_e2(db: TempDb, config: Config) -> RealE2:
    """The real E2 on this database with db/seed.sql and db/demo.sql loaded (the workload types, the S0 capacity, problem 12,
    students 01FE24BCS901 and 902), on the API's DATA_DIR, installed as e2 beside the stubs; the db fixture uninstalls
    every engine afterwards."""
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        load_seed(conn)
    service = E2Service(config)
    install_engines(Engines(e1=db.stubs.e1, e2=service, e3=db.stubs.e3, e4=db.stubs.e4))
    return RealE2(service, config)
