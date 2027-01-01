"""The alerts as staff see them (slice C-1c, part 2; PRODUCT_SPEC section 20): the board keeps the ones that hold and
the last of the others, the hub sends the whole list as one message, and every kind has its words. The access query is
tests.e4.sockets.Tokens except in the status route's test; the clock is the FakeClock. Each docstring names the bug the
test catches."""
from __future__ import annotations

import ast
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.common.clock import FakeClock
from app.e4_monitoring.alerts import (GENERAL, HOLDING_SENT, KEPT_S, KIND_KEPT, OTHERS_KEPT, TEXT_MAX, WORDS,
                                      AlertBoard)
from app.e4_monitoring.auth import Scope
from app.e4_monitoring.hub import INBOX_MAX, SLOW, WATCHDOG_SILENT_S, Hub
from tests.e4.sockets import Driver, Page, Tokens, hub_app, no_owner, page_of, tick
from tests.e4.support import bearer, make_account, session_for
from tests.helpers import ROOT, TempDb, logged

APP: Final = ROOT / "app"
ENTRY: Final = {"id", "kind", "state", "since", "until", "times", "job_id", "address", "detail", "what", "do"}
# Every kind that app/ raises outside the watchdog's checks; the walk below must find them all
RAISED: Final = {
    "sandbox_not_removed", "dispatch_failed", "supervisor_failed", "attempt_end_refused", "attempt_left_for_recovery",
    "attempt_given_back", "release_failed", "job_files_refused", "sandbox_failing", "admission_pause_failed",
    "stop_not_confirmed", "submit_commit_unknown", "queue_resync", "recover_failing", "allocation_leak", "job_stuck",
    "server_restarted", "restart_during_evaluation", "workers_lost", "login_failures", "watchdog_silent",
    "evaluation_downtime", "evaluation_ended_now", "evaluation_extended"}


def alert(kind: str, job_id: int | None = None, **extra: Any) -> dict[str, Any]:
    return {"type": "alert", "kind": kind, "job_id": job_id, **extra}


def over(kind: str, job_id: int | None = None) -> dict[str, Any]:
    return {"type": "alert_over", "kind": kind, "job_id": job_id}


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def named(message: dict[str, Any] | None) -> list[tuple[str, int | None, str]]:
    """Each alert of the list as (kind, job_id, state), in the list's order."""
    assert message is not None, "the socket ended"
    assert message["type"] == "alerts", message
    return [(entry["kind"], entry["job_id"], entry["state"]) for entry in message["alerts"]]


@pytest.fixture
def board(clock: FakeClock) -> AlertBoard:
    return AlertBoard(clock)


def staff_page(driver: Driver, tokens: Tokens) -> Page:
    return page_of(driver, tokens, "ADM001", "administrator")


# --- the board --------------------------------------------------------------------------------------------------------

def test_an_alert_has_its_words_its_times_and_nothing_else_of_the_event(board: AlertBoard, clock: FakeClock):
    """Catches a field of the event passed on that no page may see, a text from outside sent whole (a path, an error),
    and an entry without the words of its kind."""
    assert board.add({**alert("dispatch_failed", 812, address="10.0.0.9", detail="x" * (TEXT_MAX + 50)),
                      "payload_path": "payloads/7/prog.c", "user_id": "S2"})
    clock.advance(30)
    listed = board.snapshot()
    assert listed.keys() == {"type", "at", "rev", "started_at", "alerts", "more"}
    assert (listed["type"], listed["at"], listed["rev"], listed["started_at"], listed["more"]) == (
        "alerts", stamp(1030), 1, stamp(1000), 0)
    [entry] = listed["alerts"]
    assert entry.keys() == ENTRY
    assert {key: entry[key] for key in ENTRY - {"id"}} == {
        "kind": "dispatch_failed", "state": "happened", "since": stamp(1000), "until": stamp(1000), "times": 1,
        "job_id": 812, "address": "10.0.0.9", "detail": "x" * TEXT_MAX, "what": WORDS["dispatch_failed"].what,
        "do": WORDS["dispatch_failed"].do}


def test_500_others_never_push_out_one_that_holds_and_a_kind_takes_8_of_the_32(board: AlertBoard):
    """Catches a list in which many small alerts hide the one that still holds, one in which one kind fills every
    place, and alerts left out without a count."""
    board.add(alert("database_unreachable"))
    board.add(alert("allocation_leak", 7))
    first = ("dispatch_failed", "supervisor_failed", "attempt_given_back")
    second = ("job_files_refused", "release_failed")
    shown: list[list[tuple[str, int | None, str]]] = []
    more: list[int] = []
    for kinds in (first, second):
        for job in range(100):
            for kind in kinds:
                board.add(alert(kind, job))
        listed = board.snapshot()
        assert named(listed)[:2] == [("database_unreachable", None, "holds"), ("allocation_leak", 7, "holds")]
        shown.append(named(listed)[2:])
        more.append(listed["more"])
    newest = [(kind, job, "happened") for job in range(99, 91, -1) for kind in reversed(first)]
    assert shown[0] == newest and KIND_KEPT == 8  # 8 of each kind, the newest first
    assert shown[1] == [*((kind, job, "happened") for job in range(99, 91, -1) for kind in reversed(second)),
                        *newest[:OTHERS_KEPT - 16]]
    assert OTHERS_KEPT == 32 and more == [300 - 24, 500 - OTHERS_KEPT]


def test_64_that_hold_are_sent_the_servers_own_first(board: AlertBoard):
    """Catches a list without a cap for the alerts that hold, and one where many jobs' alerts hide the server's own."""
    for job in range(HOLDING_SENT + 6):
        board.add(alert("allocation_leak", job))
    board.add(alert("disk_low"))
    listed = board.snapshot()
    assert named(listed) == [("disk_low", None, "holds"),
                             *[("allocation_leak", job, "holds") for job in range(HOLDING_SENT - 1)]]
    assert (HOLDING_SENT, listed["more"]) == (64, 7)
    for job in range(HOLDING_SENT + 6):
        assert board.add(over("allocation_leak", job))  # those not sent are kept all the same
    assert named(board.snapshot())[0] == ("disk_low", None, "holds")
    assert {state for _, _, state in named(board.snapshot())[1:]} == {"over"}


def test_the_same_alert_again_counts_up_in_its_entry(board: AlertBoard, clock: FakeClock):
    """Catches one entry a minute for an alert that holds, one for each repeat of an attack from one address, and a
    detail that stays as it was first; another address or job is another alert."""
    board.add(alert("admission_stalled", detail="no try has ended for 9 s"))
    board.add(alert("login_failures", address="10.0.0.9"))
    clock.advance(60)
    assert board.add(alert("admission_stalled", detail="no try has ended for 69 s"))
    assert board.add(alert("login_failures", address="10.0.0.9"))
    assert board.add(alert("login_failures", address="10.0.0.8"))
    stalled, eight, nine = board.snapshot()["alerts"]
    assert (stalled["times"], stalled["since"], stalled["until"], stalled["detail"]) == (
        2, stamp(1000), None, "no try has ended for 69 s")
    assert (eight["address"], eight["times"]) == ("10.0.0.8", 1)
    assert (nine["address"], nine["times"], nine["since"], nine["until"]) == ("10.0.0.9", 2, stamp(1000), stamp(1060))


def test_over_turns_holds_into_over_with_both_times(board: AlertBoard, clock: FakeClock):
    """Catches an alert that still says it holds once it is over, an end that takes another job's alert with it, an end
    without an alert that changes the list, and an alert that comes back written into its old entry."""
    board.add(alert("job_stuck", 1))
    board.add(alert("job_stuck", 2))
    clock.advance(300)
    assert not board.add(over("job_stuck", 3)) and not board.add(over("database_unreachable"))
    assert not board.add(over("job_stuck"))
    assert board.snapshot()["rev"] == 2
    assert board.add(over("job_stuck", 1))
    listed = board.snapshot()
    assert named(listed) == [("job_stuck", 2, "holds"), ("job_stuck", 1, "over")]
    assert (listed["alerts"][1]["since"], listed["alerts"][1]["until"]) == (stamp(1000), stamp(1300))
    assert not board.add(over("job_stuck", 1))
    clock.advance(60)
    board.add(alert("job_stuck", 1))
    listed = board.snapshot()
    assert named(listed) == [("job_stuck", 2, "holds"), ("job_stuck", 1, "holds"), ("job_stuck", 1, "over")]
    assert (listed["alerts"][1]["since"], listed["alerts"][1]["times"]) == (stamp(1360), 1)
    assert len({entry["id"] for entry in listed["alerts"]}) == 3


def test_an_entry_leaves_after_24_h_and_one_that_holds_stays(board: AlertBoard, clock: FakeClock):
    """Catches a list that keeps last week's alerts, one that forgets an alert that still holds, a list that changed
    under the same number (a page keeps the one it has), and a count of the left out that never goes down."""
    board.add(alert("disk_low"))
    for job in range(KIND_KEPT + 4):
        board.add(alert("dispatch_failed", job))
    clock.advance(KEPT_S / 2)
    board.add(alert("clock_step"))
    before = board.snapshot()
    assert (len(before["alerts"]), before["more"]) == (2 + KIND_KEPT, 4)
    clock.advance(KEPT_S / 2 + 3600)
    listed = board.snapshot()
    assert named(listed) == [("disk_low", None, "holds"), ("clock_step", None, "happened")]
    assert listed["more"] == 0 and listed["rev"] > before["rev"]
    assert board.snapshot()["rev"] == listed["rev"]


@pytest.mark.parametrize("event", [
    {"type": "alert"}, {"type": "alert", "kind": None}, {"type": "alert", "kind": ["x"], "job_id": "7"},
    {"type": "alert", "kind": "never_heard_of", "job_id": True, "detail": float("nan"), "address": {"a": 1}},
])
def test_an_event_of_an_unknown_shape_gets_general_words_and_never_raises(board: AlertBoard, event: dict[str, Any]):
    """Catches a kind nobody wrote words for that raises in the engine that reports it, or shows an empty line."""
    assert board.add(event)
    [entry] = board.snapshot()["alerts"]
    assert (entry["state"], entry["what"], entry["do"]) == ("happened", GENERAL.what, GENERAL.do)
    assert (entry["job_id"], entry["address"], entry["detail"]) == (None, None, None)
    assert isinstance(entry["kind"], str)


def test_alerts_from_several_threads_are_each_counted(clock: FakeClock, short_turns: None):
    """Catches a board without a lock: engines raise from their own threads while a status read copies the list."""
    for _ in range(100):
        board = AlertBoard(clock)
        barrier = threading.Barrier(5)

        def raise_some(board: AlertBoard = board, barrier: threading.Barrier = barrier) -> None:
            barrier.wait()
            for job in range(5):
                board.add(alert("login_failures", address="10.0.0.9"))
                board.add(alert("allocation_leak", job))

        threads = [threading.Thread(target=raise_some) for _ in range(4)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for _ in range(5):
            assert len(board.snapshot()["alerts"]) <= 6
        for thread in threads:
            thread.join(10)
        listed = board.snapshot()
        assert (listed["rev"], sorted(entry["times"] for entry in listed["alerts"])) == (40, [4, 4, 4, 4, 4, 20])


def test_an_alert_never_ends_before_it_began(board: AlertBoard, clock: FakeClock, monkeypatch: pytest.MonkeyPatch):
    """Catches "Over: 10:20 to 09:50" after the PC's clock was set back."""
    board.add(alert("clocks_apart"))
    board.add(alert("login_failures", address="10.0.0.9"))
    real = clock.time
    monkeypatch.setattr(clock, "time", lambda: real() - 1800.0)
    board.add(over("clocks_apart"))
    board.add(alert("login_failures", address="10.0.0.9"))
    assert [(entry["since"], entry["until"]) for entry in board.snapshot()["alerts"]] == [(stamp(1000), stamp(1000))] * 2


# --- the words --------------------------------------------------------------------------------------------------------

def _kinds_of(value: ast.expr, inside: ast.AST) -> set[str]:
    """The kinds an expression can give; none for a parameter of the function around it (a helper passed it on)."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return {value.value}
    if isinstance(value, ast.IfExp):
        return _kinds_of(value.body, inside) | _kinds_of(value.orelse, inside)
    if isinstance(value, ast.Name) and isinstance(inside, ast.FunctionDef):
        if value.id in {arg.arg for arg in inside.args.args}:
            return set()
        given = [node.value for node in ast.walk(inside) if isinstance(node, ast.Assign)
                 and [target.id for target in node.targets if isinstance(target, ast.Name)] == [value.id]]
        if given:
            return set().union(*(_kinds_of(one, inside) for one in given))
    raise AssertionError(f"line {value.lineno}: a kind this test cannot read: {ast.unparse(value)}")


def _raised_in(tree: ast.Module) -> set[str]:
    """The kinds a module raises: the first argument of _alert(), _alert_once() and the watchdog's Found(), and the
    kind of an event written out as {"type": "alert", ...}."""
    found: set[str] = set()

    def visit(node: ast.AST, inside: ast.AST) -> None:
        if isinstance(node, ast.FunctionDef):
            inside = node
        if isinstance(node, ast.Call) and node.args:
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if name in ("_alert", "_alert_once", "Found"):
                found.update(_kinds_of(node.args[0], inside))
        if isinstance(node, ast.Dict):
            fields = {key.value: value for key, value in zip(node.keys, node.values, strict=True)
                      if isinstance(key, ast.Constant)}
            kind = fields.get("type")
            if isinstance(kind, ast.Constant) and kind.value == "alert":
                found.update(_kinds_of(fields["kind"], inside))
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(tree, tree)
    return found


def test_every_kind_that_the_server_raises_has_words_without_dashes():
    """Catches an alert whose line on the console says only "something went wrong", and a dash in a text."""
    raised: set[str] = set()
    for path in APP.rglob("*.py"):
        raised |= _raised_in(ast.parse(path.read_text(encoding="utf-8"), str(path)))
    assert raised >= RAISED, f"the walk no longer finds {sorted(RAISED - raised)}"
    assert raised <= WORDS.keys(), f"no words for {sorted(raised - WORDS.keys())}"
    assert WORDS.keys() - raised == {"requests_refused"}, "words for a kind that nothing raises"  # C-1d raises that one
    for kind, words in {**WORDS, "": GENERAL}.items():
        for text in (words.what, words.do):
            assert text.endswith(".") and text.isascii() and " - " not in text and "--" not in text, (kind, text)


@pytest.mark.parametrize("kind", ["admission_paused", "sandbox_failing"])
def test_a_failing_start_may_be_the_disks_fault_too(kind: str):
    """C-1c's code review, pass 2, finding 1: a disk that is full pauses under the same reason."""
    assert "disk" in WORDS[kind].do


@pytest.mark.parametrize("kind", ["admission_paused", "sandbox_failing"])
def test_a_pause_is_ended_with_resume_not_with_a_restart(kind: str):
    """Amendment 1: a restart in the middle of a lab costs every running job."""
    assert "press Resume" in WORDS[kind].do and "restart" not in WORDS[kind].do


# --- the hub: who gets the list, and when ----------------------------------------------------------------------------

@pytest.mark.parametrize(("kind", "said", "never"), [
    ("after_commit_failed", "A job may start late", "zzz"), ("server_stalled", "has to be sent again", "start again by themselves"),
    ("database_unreachable", "may run again", "nothing is lost"), ("watchdog_silent", "may be over", "zzz"),
    ("jobs_failing", "disk", "zzz"), ("admission_pause_failed", "says why", "Start Docker")])
def test_the_words_claim_no_more_than_is_known(kind: str, said: str, never: str):
    """The silent failure review, pass 2, findings 1, 2, 7, 8 and 9. Catches words that send staff the wrong way: that jobs run
    again which ended at their time limit, that only a page is old while a job does not start."""
    words = f"{WORDS[kind].what} {WORDS[kind].do}"
    assert said in words and never not in words


def test_a_staff_page_that_connects_later_gets_the_alerts_raised_before(clock: FakeClock, tokens: Tokens):
    """Catches alerts lost while the hub had not started (the reconciliation runs before it, D-242), ones that only the
    pages open at that moment get, and a list sent before the hello."""
    hub = Hub(clock, load=tokens.load, owns=no_owner, close_wait_s=0.2)
    hub.publish(alert("restart_during_evaluation", detail="lab session 3"))
    hub.publish(alert("stop_not_confirmed", 5))
    driver = Driver(hub_app(hub), hub)
    try:
        driver.hub.publish(alert("dispatch_failed", 6))
        for user_id, role in (("ADM001", "administrator"), ("FAC001", "faculty")):
            page = page_of(driver, tokens, user_id, role)
            assert named(page.alerts) == [("stop_not_confirmed", 5, "holds"), ("dispatch_failed", 6, "happened"),
                                          ("restart_during_evaluation", None, "happened")]
            driver.settle()
            assert page.waiting() == []
    finally:
        driver.close()


@pytest.mark.parametrize("scope", [None, Scope(sitting_id=7, lab_session_id=3, lab=True)], ids=["at home", "in a lab"])
def test_a_student_never_gets_an_alert(fake: Driver, tokens: Tokens, clock: FakeClock, scope: Scope | None):
    """Section 19. Catches the list sent to a student: at the hello, at a change, or by a subscription."""
    fake.hub.publish(alert("login_failures", address="10.0.0.9"))
    page = page_of(fake, tokens, "S1", scope=scope)
    assert page.alerts is None
    fake.settle()
    assert page.waiting() == []
    assert page.subscribe("staff")["type"] == "refused"
    fake.hub.publish(alert("dispatch_failed", 3))
    tick(fake, clock, 1.0)
    tick(fake, clock, 1.0)
    assert page.waiting() == []


def test_a_change_is_one_message_a_second_and_the_last_state_always_arrives(fake: Driver, tokens: Tokens,
                                                                            clock: FakeClock):
    """Catches one message an alert (300 of them would close a page), a last change that waits for the next alert, and a
    list sent again with nothing new in it."""
    page = staff_page(fake, tokens)
    assert named(page.alerts) == []
    fake.hub.publish(alert("dispatch_failed", 0))
    first = page.receive()
    assert first is not None and (first["topic"], first["rev"], first["seq"]) == ("staff", 1, 2)
    for job in range(1, 50):
        fake.hub.publish(alert("dispatch_failed", job))
    fake.settle()
    assert page.waiting() == []
    tick(fake, clock, 1.0)
    last = page.receive()
    assert last is not None and (last["rev"], last["more"], last["alerts"][0]["job_id"]) == (50, 50 - KIND_KEPT, 49)
    for _ in range(5):
        tick(fake, clock, 1.0)
    assert page.waiting() == []


def test_300_alerts_are_one_waiting_entry_on_a_page_that_does_not_read(fake: Driver, tokens: Tokens,
                                                                      clock: FakeClock):
    """Catches a page closed by the alerts it is there to show: each second brings a newer list, which replaces the one
    that still waits, so the page gets the one in flight and the last."""
    page = staff_page(fake, tokens)
    page.hold()
    for job in range(300):
        fake.hub.publish(alert("dispatch_failed", job))
        if job % 10 == 9:
            tick(fake, clock, 1.0)
    assert fake.hub.stats.slow_closed == 0 and not page.ended
    page.release()
    got = page.receive_many(3)  # with the ping of the 20th second
    assert sorted(message["type"] for message in got) == ["alerts", "alerts", "ping"]
    assert got[-1]["rev"] == 300 and got[-1]["alerts"][0]["job_id"] == 299
    fake.settle()
    assert page.waiting() == []


def test_a_full_inbox_loses_no_alert(fake: Driver, tokens: Tokens):
    """Catches alerts kept in the inbox, which drops everything once INBOX_MAX events wait: the moment the server is in
    trouble is the moment they are for."""
    page = page_of(fake, tokens, "S1", system=True)
    release = fake.hold_loop()
    try:
        fake.hub.publish(alert("event_loop_stuck"))
        for _ in range(INBOX_MAX + 5):
            fake.hub.publish({"type": "capacity", "at": None, "resources": []})
        fake.hub.publish(alert("workers_lost", detail="9 workers lost within 60 s"))
        assert fake.hub.stats.dropped == 5
    finally:
        release.set()
    assert page.closed() == SLOW
    assert named(staff_page(fake, tokens).alerts) == [("event_loop_stuck", None, "holds"),
                                                      ("workers_lost", None, "happened")]


# --- the hub watches the watchdog, and its own tick ---------------------------------------------------------------------

def test_the_hub_says_when_the_watchdog_is_silent_and_when_it_looks_again(fake: Driver, tokens: Tokens,
                                                                          clock: FakeClock, json_log: Path):
    """Question a. Catches a watchdog that stopped and nobody who says so, the log written before the message left (a
    log that blocks would keep it back), a line a second, and an alert that stays once the looks come again."""
    looked = [clock.monotonic()]
    fake.hub.watch(lambda: looked[0])
    page = staff_page(fake, tokens)
    for _ in range(int(WATCHDOG_SILENT_S) - 1):
        tick(fake, clock, 1.0)
    assert page.waiting() == [] and fake.hub.watchdog_age() == WATCHDOG_SILENT_S - 1
    tick(fake, clock, 1.0)
    assert named(page.receive()) == [("watchdog_silent", None, "holds")]
    assert logged(json_log, "watchdog_silent") == []
    tick(fake, clock, 1.0)
    tick(fake, clock, 1.0)
    assert [record["level"] for record in logged(json_log, "watchdog_silent")] == ["ERROR"]
    looked[0] = clock.monotonic()
    tick(fake, clock, 1.0)
    assert named(page.receive()) == [("watchdog_silent", None, "over")]
    tick(fake, clock, 1.0)
    assert len(logged(json_log, "watchdog_silent")) == 1 and len(logged(json_log, "watchdog_looks_again")) == 1


def test_a_wake_up_or_a_stop_is_no_silent_watchdog(fake: Driver, clock: FakeClock):
    """Question c. Catches watchdog_silent when the laptop wakes up and the hub's tick runs before the watchdog's first
    look, one that is over only because the laptop slept, although no look has come, and one when the server stops: the
    watchdog ends first, and the stop may take a minute."""
    looked = [clock.monotonic()]
    fake.hub.watch(lambda: looked[0])
    tick(fake, clock, 600.0)
    for _ in range(int(WATCHDOG_SILENT_S) - 1):
        tick(fake, clock, 1.0)
    assert named(fake.hub.alerts.snapshot()) == []
    tick(fake, clock, 1.0)  # no look in the 15 s since the wake-up either
    assert named(fake.hub.alerts.snapshot()) == [("watchdog_silent", None, "holds")]
    tick(fake, clock, 600.0)
    assert named(fake.hub.alerts.snapshot()) == [("watchdog_silent", None, "holds")]
    looked[0] = clock.monotonic()
    tick(fake, clock, 1.0)
    fake.hub.watch(None)
    assert fake.hub.watchdog_age() is None
    for _ in range(60):
        tick(fake, clock, 1.0)
    assert named(fake.hub.alerts.snapshot()) == [("watchdog_silent", None, "over")]


def test_a_tick_that_keeps_failing_is_logged_once_and_the_alerts_still_go(fake: Driver, tokens: Tokens,
                                                                          clock: FakeClock, json_log: Path,
                                                                          monkeypatch: pytest.MonkeyPatch):
    """Catches a traceback a second for one broken timer (a day of them is 86,400), and a broken timer that keeps the
    alerts back."""
    page = staff_page(fake, tokens)
    failure = ["one"]

    def broken(_now: float) -> None:
        if failure:
            raise RuntimeError(f"test: {failure[0]}")

    monkeypatch.setattr(fake.hub, "_timers", broken)
    fake.hub.publish(alert("dispatch_failed", 1))
    assert named(page.receive()) == [("dispatch_failed", 1, "happened")]
    fake.hub.publish(alert("dispatch_failed", 2))
    for _ in range(5):
        tick(fake, clock, 1.0)
    assert [job for _, job, _ in named(page.receive())] == [2, 1]
    assert len(logged(json_log, "hub_tick_failed")) == 1
    failure[0] = "another"
    tick(fake, clock, 1.0)
    assert len(logged(json_log, "hub_tick_failed")) == 2
    failure.clear()
    tick(fake, clock, 1.0)
    failure.append("another")
    tick(fake, clock, 1.0)
    assert len(logged(json_log, "hub_tick_failed")) == 3


# --- the status route ---------------------------------------------------------------------------------------------------

def test_the_status_gives_staff_the_whole_list_and_a_student_403(app: FastAPI, client: TestClient, db: TempDb,
                                                                clock: FakeClock):
    """Catches a console that shows an old list while its page looks fresh, because a newer page of the account took its
    live line: the status read brings the list and the watchdog's age too. And a student who reads them."""
    hub: Hub = app.state.hub
    hub.publish(alert("database_unreachable", detail="no answer for 45 s"))
    looked = clock.monotonic() - 1.5
    hub.watch(lambda: looked)
    tokens = {role: session_for(make_account(role)[0]) for role in ("administrator", "faculty", "student")}

    def status(role: str) -> Any:
        return client.get("/api/admin/status", headers=bearer(tokens[role]))

    for role in ("administrator", "faculty"):
        answer = status(role).json()
        assert answer["alerts"] == hub.alerts.snapshot() and answer["watchdog_s"] == 1.5
        assert named(answer["alerts"]) == [("database_unreachable", None, "holds")]
    refused = status("student")
    assert refused.status_code == 403 and "alerts" not in refused.json()
    hub.watch(None)
    assert status("administrator").json()["watchdog_s"] is None
