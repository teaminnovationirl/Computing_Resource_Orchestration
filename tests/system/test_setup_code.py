"""The setup code of a new server (E4-10, step 7), on the real server: in its window alone, and gone once it is used."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import psycopg
import pytest

from tests.helpers import ROOT
from tests.system.support import ADMIN, Served, SysDb, served_port, settled_invariants, wait_for

pytestmark = pytest.mark.system
SHOWN = re.compile(r"This server has no administrator yet\. Open /setup\.html on it and type this code: "
                   r"([A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4})")


@pytest.fixture
def unclaimed(sysdb: SysDb) -> SysDb:
    """A database without an administrator who can log in, as a new install's."""
    with psycopg.connect(sysdb.owner_url) as conn:
        conn.execute("UPDATE users SET status = 'new', password_hash = NULL WHERE role = 'administrator'")
    return sysdb


def test_the_code_is_in_the_window_and_in_no_file(unclaimed: SysDb, data_dir: Path):
    """Catches the code in server.log, which is copied into a report or read by whoever may read the logs, and a window
    that never shows it. The window here is the child's stdout."""
    log, window = data_dir / "logs" / "server.log", data_dir.parent / "window.txt"
    env = {**os.environ, "DATABASE_URL": unclaimed.app_url, "DATA_DIR": str(data_dir), "SANDBOX_BACKEND": "fake"}
    with window.open("wb") as sink:
        child = subprocess.Popen([sys.executable, "-m", "app.main", "--port", "0"], cwd=ROOT, env=env, stdout=sink,
                                 stderr=subprocess.STDOUT)
    try:
        port = served_port(log, child)
        wait_for(lambda: SHOWN.search(window.read_text(encoding="utf-8")) is not None, 10, "the code in the window")
        [code] = set(SHOWN.findall(window.read_text(encoding="utf-8")))
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            assert client.get("/api/setup").json() == {"needed": True}
            made = client.post("/api/setup", json={"code": code, "user_id": "BOSS1", "name": "Asha Rao", "password": "a long password"})
            assert (made.status_code, made.json()["role"]) == (201, "administrator")
            assert client.get("/api/setup").json() == {"needed": False}
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(30)
    assert "server_started" in log.read_text(encoding="utf-8")
    for path in (path for path in data_dir.rglob("*") if path.is_file()):
        text = path.read_bytes().upper()
        assert code.encode() not in text and code.replace("-", "").encode() not in text, path
    settled_invariants(unclaimed.app_url)


def test_each_start_has_its_own_code_until_there_is_an_administrator(serve: Callable[..., Served], unclaimed: SysDb,
                                                                     capsys: pytest.CaptureFixture[str]):
    codes = []
    for _ in range(2):
        served = serve()
        with served.client() as client:
            assert client.get("/api/setup").json() == {"needed": True}
        served.stop()
        codes += SHOWN.findall(capsys.readouterr().out)
    assert len(set(codes)) == 2
    with psycopg.connect(unclaimed.owner_url) as conn:
        conn.execute("UPDATE users SET status = 'active', password_hash = %s WHERE user_id = %s", ("$2b$12$" + "." * 53, ADMIN))
    served = serve()
    with served.client() as client:
        assert client.get("/api/setup").json() == {"needed": False}
    served.stop()
    assert "setup.html" not in capsys.readouterr().out
