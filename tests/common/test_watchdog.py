"""How the watchdog works (slice C-1c, part 1; PRODUCT_SPEC section 20): one look a second, an alert at once, again every
60 s and over after 10 s clear; a check that raises, a probe that hangs, a look that comes late, a clock that steps. On
the FakeClock: look() runs one look on the test's thread, start() the real thread. Each docstring names the bug the test
catches."""
from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

import app.watchdog as watchdog_module
from app.common.clock import FakeClock
from app.e4_monitoring.hub import WATCHDOG_SILENT_S, Hub
from app.watchdog import (CHECK_FAILING_S, CLEAR_S, REPEAT_S, Check, Found, Held, Look, Probe, Rise, Watchdog)
from tests.e4.sockets import Driver, hub_app, tick
from tests.helpers import logged


class Board:
    """Keeps what the watchdog publishes, in order, as (type, kind)."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def kinds(self) -> list[tuple[str, str]]:
        return [(event["type"], event["kind"]) for event in self.events]


class Switch:
    """A check that finds its kind while it is on, and raises while it is broken."""

    def __init__(self, kind: str = "disk_low") -> None:
        self.kind = kind
        self.on = False
        self.broken: Exception | None = None
        self.detail = ""
        self.looks: list[Look] = []

    def __call__(self, look: Look) -> Iterable[Found]:
        self.looks.append(look)
        if self.broken is not None:
            raise self.broken
        if self.on:
            yield Found(self.kind, self.detail)


class Stepping(FakeClock):
    """A FakeClock whose wall time a test can shift against its steady one."""

    shift = 0.0

    def time(self) -> float:
        return super().time() + self.shift


@pytest.fixture
def clock() -> Stepping:
    return Stepping(1000.0)


@pytest.fixture
def board() -> Board:
    return Board()


def dog_of(clock: FakeClock, board: Board, *checks: Check, probes: Iterable[Probe[Any]] = ()) -> Watchdog:
    return Watchdog([(f"check {n}", check) for n, check in enumerate(checks)], clock, board.publish, list(probes))


def look(dog: Watchdog, clock: FakeClock, seconds: int) -> None:
    """One look a second."""
    for _ in range(seconds):
        clock.advance(1.0)
        dog.look()


# --- when an alert goes out (23) --------------------------------------------------------------------------------------

def test_an_alert_goes_out_at_once_every_60_s_and_is_over_after_10_s_clear(clock: Stepping, board: Board,
                                                                           json_log: Path):
    """Catches an alert a second, one that is never said again (a page that came late shows an old text), and one that
    is over at its first clear second."""
    disk = Switch()
    disk.on, disk.detail = True, "9 GiB free"
    dog = dog_of(clock, board, disk)
    dog.look()
    assert board.events == [{"type": "alert", "kind": "disk_low", "detail": "9 GiB free", "address": None,
                             "job_id": None}]
    disk.detail = "8 GiB free"
    look(dog, clock, int(REPEAT_S) - 1)
    assert len(board.events) == 1
    look(dog, clock, 1)
    assert board.events[1]["detail"] == "8 GiB free" and len(board.events) == 2
    disk.on = False
    look(dog, clock, int(CLEAR_S) - 1)
    assert len(board.events) == 2
    look(dog, clock, 1)
    assert board.events[2:] == [{"type": "alert_over", "kind": "disk_low", "job_id": None}]
    look(dog, clock, 120)
    assert len(board.events) == 3
    assert [(line["level"], line["kind"]) for line in logged(json_log, "watchdog_alert")] == [("ERROR", "disk_low")] * 2
    [cleared] = logged(json_log, "watchdog_cleared")
    assert (cleared["level"], cleared["kind"], cleared["held_s"]) == ("INFO", "disk_low", 60.0)


def test_one_that_comes_and_goes_is_one_alert(clock: Stepping, board: Board):
    """Catches an alert and an end every few seconds for a condition that flickers: clear for 3 s, back for 1 s."""
    disk = Switch()
    dog = dog_of(clock, board, disk)
    for second in range(40):
        disk.on = second % 4 == 0
        look(dog, clock, 1)
    assert board.kinds() == [("alert", "disk_low")]


def test_alerts_of_two_jobs_and_of_two_checks_are_told_apart(clock: Stepping, board: Board):
    """Catches a job's alert whose end takes another job's with it."""
    stuck: list[int] = [7, 8]

    def jobs(_look: Look) -> Iterable[Found]:
        return [Found("recover_stuck", job_id=job) for job in stuck]

    disk = Switch()
    disk.on = True
    dog = dog_of(clock, board, jobs, disk)
    dog.look()
    stuck.remove(7)
    look(dog, clock, int(CLEAR_S))
    assert [(event["type"], event["kind"], event["job_id"]) for event in board.events] == [
        ("alert", "recover_stuck", 7), ("alert", "recover_stuck", 8), ("alert", "disk_low", None),
        ("alert_over", "recover_stuck", 7)]


# --- a check that raises (24) -------------------------------------------------------------------------------------------

def test_a_check_that_raises_stops_no_other_and_is_an_alert_after_60_s(clock: Stepping, board: Board, json_log: Path):
    """Catches one broken check that ends the watchdog or keeps the others from running, a traceback a second, a broken
    check that nobody learns of, and its alert said to be over although nobody looked."""
    broken, disk = Switch("database_unreachable"), Switch()
    broken.on = True
    dog = dog_of(clock, board, broken, disk)
    dog.look()
    broken.broken = RuntimeError("test: one")
    look(dog, clock, 1)
    disk.on = True
    look(dog, clock, int(CHECK_FAILING_S) - 1)
    assert board.kinds() == [("alert", "database_unreachable"), ("alert", "disk_low")]
    look(dog, clock, 1)
    assert board.kinds()[2:] == [("alert", "check_failing")]
    assert "check 0" in board.events[2]["detail"] and "test: one" in board.events[2]["detail"]
    assert len(logged(json_log, "watchdog_check_failed")) == 1
    broken.broken = ValueError("test: another")
    look(dog, clock, 2)
    assert [line["check"] for line in logged(json_log, "watchdog_check_failed")] == ["check 0"] * 2
    broken.broken, broken.on = None, False
    look(dog, clock, int(CLEAR_S))
    assert set(board.kinds()[-2:]) == {("alert_over", "database_unreachable"), ("alert_over", "check_failing")}


def test_a_publish_that_fails_is_logged_and_the_looks_go_on(clock: Stepping, json_log: Path):
    """Catches a board that raises and ends the watchdog, or an alert tried again at every look."""
    tried: list[dict[str, Any]] = []

    def refuse(event: dict[str, Any]) -> None:
        tried.append(event)
        raise RuntimeError("test: the board raised")

    disk = Switch()
    disk.on = True
    dog = Watchdog([("disk", disk)], clock, refuse, [])
    dog.look()
    look(dog, clock, int(REPEAT_S) - 1)
    assert len(tried) == 1 and len(disk.looks) == REPEAT_S
    assert [line["kind"] for line in logged(json_log, "alert_failed")] == ["disk_low"]
    assert len(logged(json_log, "watchdog_alert")) == 1


# --- a probe that hangs (25) --------------------------------------------------------------------------------------------

def test_a_probe_that_hangs_stops_no_look_and_its_age_grows(clock: Stepping, board: Board):
    """Question b. Catches a stuck disk or database that stops every check, one asked again and again on new threads
    while the first question hangs, and an answer whose age does not grow."""
    asked = threading.Semaphore(0)
    gate = threading.Event()
    answers: list[int] = []

    def ask() -> int:
        answers.append(1)
        asked.release()
        if len(answers) == 2:
            gate.wait(30)
        return len(answers)

    ages: list[float] = []
    probe = Probe("disk", ask, clock)
    dog = dog_of(clock, board, lambda look: ages.append(look.age(probe.good_at)) or [], probes=[probe])
    dog.start()
    try:
        assert asked.acquire(timeout=10)
        clock.wait_for_waiters(2)
        assert (probe.value, probe.error, probe.good_at) == (1, None, 1000.0)
        for _ in range(10):  # the second question comes at the 10th second, and hangs
            clock.advance(1.0)
            clock.wait_for_waiters(2 if clock.monotonic() < 1010.0 else 1)
        assert asked.acquire(timeout=10)
        for _ in range(30):
            clock.advance(1.0)
            clock.wait_for_waiters(1)
        assert ages[-1] == 40.0 and len(ages) == 41 and len(answers) == 2
        gate.set()
        clock.wait_for_waiters(2)
        assert (probe.value, probe.good_at) == (2, 1040.0)
    finally:
        gate.set()
        assert dog.stop(10.0)
    assert not dog.is_alive() and not probe.is_alive()


def test_a_probe_that_raises_keeps_its_last_good_answer_and_says_why(clock: Stepping, json_log: Path):
    """Catches an error taken for an answer, one that ends the probe's thread, and a line for every failed question."""
    failing: list[Exception] = []

    def ask() -> str:
        if failing:
            raise failing[0]
        return "good"

    probe = Probe("database", ask, clock)
    probe.start()
    try:
        clock.wait_for_waiters(1)
        failing.append(OSError("test: refused"))
        for _ in range(3):
            clock.advance(10.0)
            clock.wait_for_waiters(1)
        assert (probe.value, str(probe.error), probe.good_at) == ("good", "test: refused", 1000.0)
        assert [line["probe"] for line in logged(json_log, "watchdog_probe_failed")] == ["database"]
        failing.clear()
        clock.advance(10.0)
        clock.wait_for_waiters(1)
        assert (probe.error, probe.good_at) == (None, 1040.0)
    finally:
        assert probe.stop(10.0)


# --- a look that comes late, a clock that steps (26, 27) -----------------------------------------------------------------

def test_a_look_40_s_late_is_one_server_stalled_and_every_age_starts_again(clock: Stepping, board: Board):
    """Question c. Catches a laptop that wakes up and gives ten alerts: every age reached back over the sleep. And an
    alert that is over only because the server slept."""
    good_at = clock.monotonic()
    held = Held()

    def silent(look: Look) -> Iterable[Found]:
        if look.age(good_at) >= 30.0 or held(look, True) >= 30.0:
            yield Found("disk_silent")

    disk = Switch()
    disk.on = True
    dog = dog_of(clock, board, silent, disk)
    dog.look()
    look(dog, clock, 5)
    clock.advance(41.0)
    disk.on = False
    dog.look()
    assert board.kinds() == [("alert", "disk_low"), ("alert", "server_stalled")]
    assert "40 s" in board.events[1]["detail"]
    look(dog, clock, int(CLEAR_S))
    assert board.kinds()[2:] == [("alert_over", "disk_low"), ("alert_over", "server_stalled")]
    look(dog, clock, 19)
    assert len(board.events) == 4
    look(dog, clock, 1)  # 30 s after the wake-up it is true again
    assert board.kinds()[4:] == [("alert", "disk_silent")]


def test_a_look_5_s_late_is_none(clock: Stepping, board: Board):
    dog = dog_of(clock, board, Switch())
    dog.look()
    for late in (1.0, 5.0, 5.0):
        clock.advance(1.0 + late)
        dog.look()
    assert board.events == []


@pytest.mark.parametrize("shift", [3.0, -3.0])
def test_a_clock_that_steps_3_s_is_one_alert(clock: Stepping, board: Board, shift: float):
    """Catches a step that nobody learns of, although every deadline has moved, one said at every look after it, and
    a time sync's small correction taken for a step."""
    dog = dog_of(clock, board)
    dog.look()
    clock.shift += 1.0
    look(dog, clock, 5)
    assert board.events == []
    clock.shift += shift
    look(dog, clock, 30)
    assert board.kinds() == [("alert", "clock_step"), ("alert_over", "clock_step")]
    assert f"{shift:+.1f} s" in board.events[0]["detail"]


def test_a_wake_up_whose_clock_was_corrected_is_server_stalled_alone(clock: Stepping, board: Board):
    """Question c: one alert and not two. Over a sleep the two clocks may part by more than 2 s."""
    dog = dog_of(clock, board)
    dog.look()
    clock.shift += 9.0
    clock.advance(3600.0)
    dog.look()
    look(dog, clock, 30)
    assert board.kinds() == [("alert", "server_stalled"), ("alert_over", "server_stalled")]


# --- what the log cannot hold up (28), and the end of a look (30) ---------------------------------------------------------

def test_the_alert_goes_out_although_the_log_blocks(clock: Stepping, board: Board, monkeypatch: pytest.MonkeyPatch):
    """The incident-thinker's third finding. Catches an alert that waits for a disk that hangs: the log is written after
    every alert of the look is out."""
    out_before_the_log: list[int] = []
    monkeypatch.setattr(watchdog_module.log, "error", lambda *_a, **_k: out_before_the_log.append(len(board.events)))
    disk, database = Switch(), Switch("database_unreachable")
    disk.on = database.on = True
    dog_of(clock, board, disk, database).look()
    assert out_before_the_log == [2, 2]


def test_last_look_moves_only_at_the_end_of_a_look(clock: Stepping, board: Board):
    """Question a. Catches an age taken from the start of a look, or from the thread's life: a look that hangs would
    seem fresh."""
    seen: list[float] = []

    def slow(_look: Look) -> Iterable[Found]:
        seen.append(dog.last_look())
        clock.advance(2.0)
        seen.append(dog.last_look())
        return []

    dog = dog_of(clock, board, slow)
    clock.advance(1.0)
    dog.look()
    assert seen == [1000.0, 1000.0] and dog.last_look() == 1003.0


# --- the hub and the real thread (29) -------------------------------------------------------------------------------------

@pytest.fixture
def driver(clock: Stepping) -> Iterator[Driver]:
    def nobody(*_args: object) -> Any:
        raise AssertionError("no page connects in these tests")

    hub = Hub(clock, load=nobody, owns=nobody, close_wait_s=0.2)
    made = Driver(hub_app(hub), hub)
    yield made
    made.close()


def silent_on(driver: Driver) -> list[tuple[str, str]]:
    return [(entry["kind"], entry["state"]) for entry in driver.hub.alerts.snapshot()["alerts"]]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("how", ["dies", "hangs"])
def test_the_hub_says_it_when_the_watchdog_dies_or_hangs(clock: Stepping, driver: Driver, how: str, json_log: Path):
    """Question a. Catches a watchdog that stopped without anybody learning of it: its thread ended, or one look never
    does. The line comes one tick after the alert."""
    trouble, gate = threading.Event(), threading.Event()

    def check(_look: Look) -> Iterable[Found]:
        if trouble.is_set():
            if how == "dies":
                raise SystemExit  # no Exception, as a fault of the interpreter: the thread ends
            gate.wait(30)
        return []

    dog = Watchdog([("test", check)], clock, driver.hub.publish, [])
    dog.start()
    driver.hub.watch(dog.last_look)
    try:
        clock.wait_for_waiters(2)
        trouble.set()
        clock.advance(1.0)
        clock.wait_for_waiters(1)
        for _ in range(int(WATCHDOG_SILENT_S) - 2):
            tick(driver, clock, 1.0)
        driver.settle()
        assert silent_on(driver) == []
        tick(driver, clock, 1.0)
        assert silent_on(driver) == [("watchdog_silent", "holds")]
        assert logged(json_log, "watchdog_silent") == []
        tick(driver, clock, 1.0)
        assert len(logged(json_log, "watchdog_silent")) == 1
    finally:
        gate.set()
        driver.hub.watch(None)
        dog.stop(10.0)


def test_a_wake_up_never_makes_the_hub_say_it(clock: Stepping, driver: Driver):
    """Question c. Catches the race of a wake-up: the hub's tick and the watchdog's look are released together, in any
    order, 100 times."""
    dog = Watchdog([], clock, driver.hub.publish, [])
    dog.start()
    driver.hub.watch(dog.last_look)
    try:
        clock.wait_for_waiters(2)
        for _ in range(100):
            clock.advance(600.0)
            clock.wait_for_waiters(2)
            driver.settle()
            clock.advance(1.0)
            clock.wait_for_waiters(2)
            driver.settle()
        assert {kind for kind, _ in silent_on(driver)} == {"server_stalled"}
    finally:
        driver.hub.watch(None)
        assert dog.stop(10.0)


# --- the tools of the checks -----------------------------------------------------------------------------------------------

def test_ages_never_reach_back_before_the_last_late_look():
    look = Look(now=100.0, since=90.0)
    assert (look.age(95.0), look.age(20.0), look.age(None)) == (5.0, 10.0, 10.0)


def test_held_counts_only_while_it_is_true_at_every_look():
    """Catches a condition whose time goes on over a moment when it was not true."""
    held = Held()
    answers = [held(Look(float(now), 0.0), true) for now, true in
               [(1, False), (2, True), (3, True), (9, True), (10, False), (11, True), (12, True)]]
    assert answers == [0.0, 0.0, 1.0, 7.0, 0.0, 0.0, 1.0]


def test_rise_is_how_much_a_count_grew_in_its_window():
    """Catches a count's old total taken for new trouble, and growth that stays for ever."""
    rise = Rise(60.0)
    answers = [rise(Look(float(now), 0.0), count) for now, count in
               [(0, 40), (1, 40), (2, 43), (30, 44), (61, 44), (62, 44), (89, 44), (90, 44), (91, 2), (92, 3)]]
    assert answers == [0, 0, 3, 4, 4, 1, 1, 0, 0, 1]


def test_a_stop_ends_the_thread_and_its_probes_and_a_probe_that_hangs_holds_nothing_up(clock: Stepping, board: Board,
                                                                                       json_log: Path):
    """Catches a stop that waits for ever for a disk that hangs, and one that says nothing about it."""
    gate, asked = threading.Event(), threading.Event()

    def hang() -> None:
        asked.set()
        gate.wait(30)

    probes: list[Probe[Any]] = [Probe("fine", lambda: 1, clock), Probe("hangs", hang, clock)]
    dog = dog_of(clock, board, probes=probes)
    dog.start()
    assert asked.wait(10)
    try:
        assert dog.stop(0.3) is False
        assert not dog.is_alive() and not probes[0].is_alive()
        assert [line["still"] for line in logged(json_log, "watchdog_stop_late")] == [["probe-hangs"]]
    finally:
        gate.set()
    probes[1].join(10)
    assert not probes[1].is_alive()
