"""The watchdog and the alerts on the whole server (docs/plans/C-1c.md, tests 43 to 45): a thread that dies in a running
server reaches a staff page in words; staff who connect after a restart see what it cut into; and looking costs the
database one statement every 10 s, asked beside the watchdog's own thread."""
from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest

from app.e4_monitoring.alerts import WORDS
from app.main import InstanceLock
from app.watchdog import PROBE_EVERY_S
from tests.helpers import logged
from tests.system.support import (ADMIN, ADMIN_PASSWORD, STUDENT, STUDENT_PASSWORD, Page, Served, SysDb, login,
                                  settled_invariants, wait_for)

pytestmark = pytest.mark.system
Serve = Callable[..., Served]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_end_of_the_sweeps_thread_reaches_a_staff_page_in_words(serve: Serve, sysdb: SysDb, data_dir: Path,
                                                                    monkeypatch: pytest.MonkeyPatch):
    """Catches a server whose jobs are no longer watched while every page looks healthy: the check, the list, the hub and
    the words, together. SystemExit ends a thread without a trace on stderr, the quietest way it can die."""
    served = serve()
    sweep = served.running.sweep
    assert sweep is not None

    def die(*_args: object) -> None:
        raise SystemExit

    with served.client() as client:
        token = login(client, ADMIN, ADMIN_PASSWORD)
    with Page.open(served.ws_url, token) as page:
        page.until(lambda: bool(page.lists), 10, "the list after the hello")
        assert page.alert("liveness_sweep_died") is None
        monkeypatch.setattr(sweep, "_tick", die)
        page.until(lambda: page.alert("liveness_sweep_died") is not None, 15, "the alert")
    entry, words = page.alert("liveness_sweep_died"), WORDS["liveness_sweep_died"]
    assert entry is not None
    assert (entry["state"], entry["what"], entry["do"]) == ("holds", words.what, words.do)
    assert [message["topic"] for message in page.lists] == ["staff"] * len(page.lists)
    served.stop()
    log = data_dir / "logs" / "server.log"
    assert len(logged(log, "liveness_sweep_died")) == 1
    assert [line["kind"] for line in logged(log, "watchdog_alert")] == ["liveness_sweep_died"]
    settled_invariants(sysdb.app_url)


def _evaluations_run(sysdb: SysDb) -> None:
    """The demo's exam is published, and a student sits its practice evaluation."""
    with psycopg.connect(sysdb.owner_url, autocommit=True) as conn:
        conn.execute("UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = 7")
        conn.execute("INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (8, 'practice', %s)", (STUDENT,))


def test_a_restart_while_a_lab_session_is_open_is_seen_by_staff_who_connect_later(serve: Serve, sysdb: SysDb):
    """Catches an alert raised before the port opened that nobody ever learns of, and one at a start that cut into
    nothing: the demo's draft exam and its practice evaluation that nobody sits."""
    first = serve()
    with first.client() as client, Page.open(first.ws_url, login(client, ADMIN, ADMIN_PASSWORD)) as page:
        page.until(lambda: bool(page.lists), 10, "the list after the hello")
    assert page.lists[-1]["alerts"] == []
    _evaluations_run(sysdb)
    first.stop()
    second = serve()
    with second.client() as client:
        student = login(client, STUDENT, STUDENT_PASSWORD)
        with Page.open(second.ws_url, login(client, ADMIN, ADMIN_PASSWORD)) as page:
            page.until(lambda: bool(page.lists), 10, "the list after the hello")
        with Page.open(second.ws_url, student) as other, pytest.raises(AssertionError):
            other.until(lambda: bool(other.lists), 2, "a list that no student gets")
    entries = page.lists[0]["alerts"]
    assert {entry["kind"] for entry in entries} == {"restart_during_evaluation"}
    assert sorted(entry["detail"] for entry in entries) == [
        "the server restarted while lab session 7 (exam) was open",
        "the server restarted while lab session 8 (practice) was open"]
    second.stop()
    settled_invariants(sysdb.app_url)


def test_the_watchdogs_thread_sends_no_sql_and_its_probe_one_statement_every_10_s(serve: Serve, sysdb: SysDb,
                                                                                  monkeypatch: pytest.MonkeyPatch):
    """Catches a check that asks the database, on the thread that a database which hangs must never stop, and a probe
    that asks more than its share. Every statement of the server passes one of the two calls that are counted here."""
    asked: list[tuple[str, float]] = []
    probed, executed = InstanceLock._answer, psycopg.Cursor.execute  # noqa: SLF001 (the lock's one way to the database)

    def answer(self: InstanceLock, *args: Any) -> Any:
        asked.append((threading.current_thread().name, time.monotonic()))
        return probed(self, *args)

    def execute(self: psycopg.Cursor[Any], *args: Any, **kwargs: Any) -> Any:
        asked.append((threading.current_thread().name, time.monotonic()))
        return executed(self, *args, **kwargs)

    monkeypatch.setattr(InstanceLock, "_answer", answer)
    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    served = serve()
    dog = served.running.watchdog
    assert dog is not None
    wait_for(lambda: any(name == "probe-database" for name, _ in asked), 10, "the first question")
    first = next(at for name, at in asked if name == "probe-database")
    looked = dog.last_look()
    wait_for(lambda: time.monotonic() > first + PROBE_EVERY_S + 1, 20, "the second question")
    assert dog.last_look() - looked >= 9  # it looked all the while
    counts = Counter(name for name, at in asked if at <= first + PROBE_EVERY_S + 1)
    assert counts["probe-database"] == 2
    assert counts["watchdog"] == counts["probe-disk"] == 0
    assert counts["e4-liveness-sweep"] > 5  # and the counting itself works
    served.stop()
    settled_invariants(sysdb.app_url)
