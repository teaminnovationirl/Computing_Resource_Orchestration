"""Fixtures of the system tests (plan 12.3, slice C-1b): a fresh database copied from orch_template with db/seed.sql
loaded, a DATA_DIR with its five folders and seed_data's problems, and serve(), which starts the real server on them and
stops it afterwards; docker_serve() does the same on SANDBOX_BACKEND=docker (E1-3a). No stub is installed and no pool is
opened here: the server's lifespan installs the real engines and opens the process's pool itself.
"""
from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.common import ports
from app.common.db import close_pool
from app.config import Config
from app.main import FOLDERS
from tests.e1.boxes import Boxes
from tests.helpers import ROOT, reset_logging
from tests.system.support import Served, SysDb, copy_problems


def _admin(admin_url: str, statement: sql.Composed) -> None:
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(statement)


@pytest.fixture
def sysdb(admin_url: str, template: str, cfg: Config, monkeypatch: pytest.MonkeyPatch) -> Iterator[SysDb]:
    monkeypatch.setattr(ports, "_installed", None)  # the lifespan installs the real engines; none is left after
    name = f"t_{secrets.token_hex(6)}"
    _admin(admin_url, sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))
    made = SysDb(name, make_conninfo(admin_url, dbname=name), make_conninfo(cfg.database_url, dbname=name))
    try:
        with psycopg.connect(made.owner_url, autocommit=True) as conn:
            conn.execute((ROOT / "db" / "seed.sql").read_bytes())
        yield made
    finally:
        close_pool()  # a test that failed while its server ran
        _admin(admin_url, sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """DATA_DIR with its five folders and the seed's problems, as the reset scripts make it: on POSIX writable by the
    server's user alone whatever the umask (a group write bit is refused at startup), spool and logs 700."""
    data = tmp_path / "data"
    for name in FOLDERS:
        (data / name).mkdir(parents=True)
    for folder in (data, *(data / name for name in FOLDERS)):
        folder.chmod(0o700 if folder.name in ("spool", "logs") else 0o755)
    copy_problems(ROOT / "seed_data" / "problems", data / "problems")
    return data


@pytest.fixture
def config(sysdb: SysDb, data_dir: Path) -> Config:
    return Config(database_url=sysdb.app_url, data_dir=data_dir, sandbox_backend="fake")


@pytest.fixture
def serve(config: Config) -> Iterator[Callable[..., Served]]:
    """serve(config=None, *, start=True, **seams): the real server on the fixture's config (or the one given),
    started unless start is False. Every server still running is stopped afterwards, and logging undone."""
    made: list[Served] = []

    def start(given: Config | None = None, *, start: bool = True, **seams: Any) -> Served:
        served = Served(given if given is not None else config, **seams)
        made.append(served)
        return served.start() if start else served

    try:
        yield start
    finally:
        for served in made:
            if served.thread.is_alive():
                served.stop()
        reset_logging()


@pytest.fixture
def docker_config(docker_ready: None, config: Config, data_dir: Path) -> Iterator[Config]:
    """The fixture's config on docker (E1-3a): the server builds and checks its DockerRunner and sets the capacity from
    docker info. Afterwards every container of the test's DATA_DIR, its instance, is removed."""
    yield dataclasses.replace(config, sandbox_backend="docker")
    Boxes(data_dir).clean()


@pytest.fixture
def docker_serve(docker_config: Config, serve: Callable[..., Served]) -> Callable[..., Served]:
    """serve() on docker_config. It sets up after docker_config, so its servers stop before the containers go."""
    def start(given: Config | None = None, **kwargs: Any) -> Served:
        return serve(given if given is not None else docker_config, **kwargs)

    return start
