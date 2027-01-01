"""How the watchdog works (slice C-1c, part 1; PRODUCT_SPEC section 20): one look a second, an alert at once, again every
60 s and over after 10 s clear; a check that raises, a probe that hangs, a look that comes late, a clock that steps. On
the FakeClock: look() runs one look on the test's thread, start() the real thread. Each docstring names the bug the test
catches."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Generic, NamedTuple, TypeVar

import psycopg
import pytest

import app.main as main_module
import app.watchdog as watchdog_module
from app.common import db as db_module
from app.common.clock import FakeClock
from app.common.db import Troubles, tx
from app.common.types import AdmissionState, Failing
from app.config import Config
from app.e4_monitoring.alerts import WORDS
from app.e4_monitoring.hub import WATCHDOG_SILENT_S, Hub
from app.watchdog import (CHECK_FAILING_S, CLEAR_S, REPEAT_S, Check, Disk, Found, Held, Look, Parts, Probe, Rise, Seen,
                          Watchdog, checks_of)
from tests.e4.sockets import Driver, hub_app, tick
from tests.helpers import TempDb, assert_invariants, logged

T = TypeVar("T")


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


def test_a_clock_put_right_again_is_said_too(clock: Stepping, board: Board, json_log: Path):
    """The code review's finding 7. Catches the second step dropped because the first was said a moment ago: staff read
    "an hour ahead" of a clock that is right. Another number goes out 5 s after the last one, the newest waits for it, and
    the log has both."""
    dog = dog_of(clock, board)
    dog.look()
    clock.shift += 3600.0
    look(dog, clock, 3)
    clock.shift -= 3600.0
    look(dog, clock, 30)
    assert [event.get("detail") for event in board.events] == ["by +3600.0 s", "by -3600.0 s", None]
    assert [line["detail"] for line in logged(json_log, "watchdog_alert")] == ["by +3600.0 s", "by -3600.0 s"]


def test_a_clock_that_steps_at_every_look_is_said_every_5_s(clock: Stepping, board: Board):
    """Catches the answer to finding 7 as a flood: each step has another number."""
    dog = dog_of(clock, board)
    dog.look()
    for n in range(20):
        clock.shift += 3.0 + n
        look(dog, clock, 1)
    assert board.kinds() == [("alert", "clock_step")] * 4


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


def test_an_alert_goes_out_before_a_traceback_is_read(clock: Stepping, board: Board, monkeypatch: pytest.MonkeyPatch):
    """The code review's finding 4. Catches a traceback made during the look: its source lines come from the disk, and on
    one that hangs no alert of that look would go out."""
    sent_before: list[int] = []
    real = watchdog_module.traceback.format_exception

    def reading(*args: Any, **kwargs: Any) -> list[str]:
        sent_before.append(len(board.events))
        return real(*args, **kwargs)

    monkeypatch.setattr(watchdog_module.traceback, "format_exception", reading)
    broken, disk = Switch(), Switch("disk_silent")
    broken.broken, disk.on = RuntimeError("no answer"), True
    dog_of(clock, board, broken, disk).look()
    assert sent_before == [1]


def test_a_check_whose_exception_has_no_words_stops_nothing(clock: Stepping, board: Board):
    """The code review's finding 8. Catches an exception that cannot be read, which would end the watchdog itself."""
    class Unreadable(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no words")

    broken, disk = Switch(), Switch("disk_silent")
    broken.broken, disk.on = Unreadable(), True
    dog = dog_of(clock, board, broken, disk)
    dog.look()
    look(dog, clock, int(CHECK_FAILING_S))
    assert ("alert", "disk_silent") in board.kinds()
    [failing] = [event for event in board.events if event["kind"] == "check_failing"]
    assert failing["detail"].endswith("Unreadable")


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


# --- the checks (31, 32) --------------------------------------------------------------------------------------------------

GIB = 1 << 30


@dataclass
class Asked(Generic[T]):
    """A probe as the checks see it."""
    value: T | None
    good_at: float
    error: Exception | None = None


class Loop:
    """E2's admission loop and E4's sweep, as the checks see them."""

    def __init__(self) -> None:
        self.alive = True
        self.failed: Failing | None = None
        self.looked_at = self.calm = 0.0

    def is_alive(self) -> bool:
        return self.alive

    def failing(self) -> Failing | None:
        return self.failed

    def last_look(self) -> float:
        return self.looked_at

    def calm_since(self) -> float:
        return self.calm

    def turn(self, now: float, fails: bool) -> None:
        """One turn, which fails or does not."""
        if fails:
            self.failed = Failing(now, True)
        elif self.failed is not None:
            self.failed = self.failed._replace(still=False)


class Repair:
    """E4's recovery, as the checks see it."""

    def __init__(self) -> None:
        self.closed = False
        self.ran_at: float | None = None
        self.failures = 0
        self.recover: tuple[int, float] | None = None

    def pass_ran_at(self) -> float | None:
        return self.ran_at

    def failed_passes(self) -> int:
        return self.failures

    def longest_recover(self) -> tuple[int, float] | None:
        return self.recover


@dataclass
class Uploads:
    most: int = 16
    free: int = 16


class World:
    """What the checks read, of a healthy server until a scenario changes it. turn() brings its times up to date."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.began = clock.monotonic()
        self.admission, self.sweep, self.recovery, self.uploads = Loop(), Loop(), Repair(), Uploads()
        self.sittings = Loop()
        self.sweep.calm = self.began
        self.state = AdmissionState(False, None, "fcfs", None, None, 0.3)
        self.programs = 0
        self.faults = (0, 0)
        self.disk: Asked[Disk] = Asked(Disk(49 * GIB, 35 * GIB), self.began)
        self.database: Asked[float] = Asked(0.0, self.began)
        self.lock_lost = False
        self.stuck = False  # the event loop
        self.posted: list[Callable[[], None]] = []
        self.seen = Seen(hub_ticked_at=self.began, busy=3, places=40, waiting=0, failed=7, failed_at="GET /api/me",
                         refused=20, busiest=("10.0.0.5", 9))
        self.troubles = Troubles(4, "Hub.publish", 5, "53100")
        self.unwritten = (40, "No space left on device")
        self.not_rotated = ""

    def turn(self) -> None:
        now = self.clock.monotonic()
        self.sweep.looked_at = now
        self.recovery.ran_at = now - (now - self.began) % 30
        self.disk.good_at = self.database.good_at = now - (now - self.began) % 10
        self.seen = self.seen._replace(hub_ticked_at=now)

    def e2(self, **changes: Any) -> None:
        self.state = replace(self.state, **changes)

    def loop(self, **changes: Any) -> None:
        self.seen = self.seen._replace(**changes)

    def post(self, call: Callable[[], None]) -> None:
        self.posted.append(call)
        self.run_posted()

    def run_posted(self) -> None:
        while self.posted and not self.stuck:
            self.posted.pop(0)()

    def parts(self) -> Parts:
        return Parts(admission=self.admission, sittings=self.sittings, sweep=self.sweep, recovery=self.recovery,
                     uploads=self.uploads, state=lambda: self.state, running=lambda: self.programs, faults=lambda: self.faults,
                     disk=self.disk, database=self.database, lock_lost=lambda: self.lock_lost, post=self.post,
                     seen=lambda: self.seen, troubles=lambda: self.troubles, unwritten=lambda: self.unwritten,
                     not_rotated=lambda: self.not_rotated)


Scenario = Callable[[World, int], None]


def found_in(world: World, scenario: Scenario, seconds: int, since: float | None = None,
             checks: list[tuple[str, Check]] | None = None) -> list[tuple[int, Found]]:
    """One look a second for seconds, the scenario in force; what was found, with its second. Ages count from 100 s before
    the scenario unless since is given."""
    checks = checks if checks is not None else checks_of(world.parts())
    since = world.began - 100.0 if since is None else since
    found: list[tuple[int, Found]] = []
    for second in range(seconds + 1):
        world.turn()
        scenario(world, second)
        world.run_posted()
        look = Look(world.clock.monotonic(), since)
        found += [(second, one) for _, check in checks for one in check(look)]
        world.clock.advance(1.0)
    return found


class Row(NamedTuple):
    """A check: its closest normal event, during which it finds nothing, and what is wrong past its limit, with the
    second at which it is first found and what it then says."""
    near: Scenario
    past: Scenario
    second: int
    said: Found
    near_for: int = 100


def _comes_and_goes(loop: Callable[[World], Loop]) -> Scenario:
    """One turn in ten fails."""
    return lambda w, t: loop(w).turn(w.clock.monotonic(), t % 10 == 0)


def _database_restarts(loop: Callable[[World], Loop]) -> Scenario:
    return lambda w, t: loop(w).turn(w.clock.monotonic(), 5 <= t < 25)


def _failed_requests(*seconds: int) -> Scenario:
    return lambda w, t: w.loop(failed=7 + sum(t >= second for second in seconds), failed_at="POST /api/jobs")


def _old_tick(w: World, _t: int) -> None:
    w.loop(hub_ticked_at=w.began)


def _stuck_for(seconds: int) -> Scenario:
    """The event loop runs nothing for so long, the hub's ticks and the callback of the look among it."""
    def scenario(w: World, t: int) -> None:
        w.stuck = 1 <= t < 1 + seconds
        if w.stuck or t == 1 + seconds:  # the callback runs before the hub's next tick
            w.loop(hub_ticked_at=w.began)
    return scenario


def _nothing(_w: World, _t: int) -> None:
    pass


ROWS: dict[str, Row] = {
    "admission_loop_died": Row(
        _nothing, lambda w, t: setattr(w.admission, "alive", False), 0, Found("admission_loop_died", "0 jobs wait")),
    "admission_cycle_failed": Row(
        _database_restarts(lambda w: w.admission), _comes_and_goes(lambda w: w.admission), 60,
        Found("admission_cycle_failed", "for 60 s")),
    "admission_stalled": Row(
        lambda w, t: w.e2(queued=12, last_cycle_s=float(t % 5)), lambda w, t: w.e2(queued=12, last_cycle_s=float(t)), 5,
        Found("admission_stalled", "no try has ended for 5 s; 12 jobs wait")),
    "e2_lock_held": Row(
        lambda w, t: w.e2(lock_held_s=float(t % 6), held_recent_s=5.0),
        lambda w, t: w.e2(lock_held_s=float(t), held_recent_s=float(t)), 6, Found("e2_lock_held", "for 6 s")),
    "submit_waiting": Row(
        lambda w, t: w.e2(waited_recent_s=2.0), lambda w, t: w.e2(waited_recent_s=2.4 if t >= 3 else 0.0), 3,
        Found("submit_waiting", "somebody waited 2.4 s")),
    "admission_in_doubt": Row(
        lambda w, t: w.e2(in_doubt=7 if t < 15 else 8 if t < 44 else None),  # two jobs, one after the other
        lambda w, t: w.e2(in_doubt=7, queued=1), 30, Found("admission_in_doubt", "for 30 s; 1 job waits", job_id=7)),
    "admission_paused": Row(
        lambda w, t: w.e2(paused=True, reason="maintenance"),  # an administrator's, and nobody waits
        lambda w, t: w.e2(paused=True, reason="sandbox failing"), 60,
        Found("admission_paused", "reason: sandbox failing; 0 jobs wait")),
    "queue_standing": Row(
        lambda w, t: w.e2(queued=12) if t < 55 else setattr(w, "programs", 1),
        lambda w, t: w.e2(queued=12), 60, Found("queue_standing", "12 jobs wait")),
    "jobs_failing": Row(
        lambda w, t: setattr(w, "faults", (40, 2)), lambda w, t: setattr(w, "faults", (3, 3)), 0,
        Found("jobs_failing", "the last 3 programs, of 3 users")),
    "uploads_full": Row(
        lambda w, t: setattr(w.uploads, "free", 0 if t % 14 else 1), lambda w, t: setattr(w.uploads, "free", 0), 15,
        Found("uploads_full", "all 16 for 15 s")),
    "sitting_sweep_died": Row(
        _nothing, lambda w, t: setattr(w.sittings, "alive", False), 0, Found("sitting_sweep_died")),
    "sitting_sweep_failing": Row(
        _database_restarts(lambda w: w.sittings), _comes_and_goes(lambda w: w.sittings), 60,
        Found("sitting_sweep_failing", "for 60 s")),
    "liveness_sweep_died": Row(
        _nothing, lambda w, t: setattr(w.sweep, "alive", False), 0, Found("liveness_sweep_died")),
    "sweep_failing": Row(
        _database_restarts(lambda w: w.sweep), _comes_and_goes(lambda w: w.sweep), 60,
        Found("sweep_failing", "for 60 s")),
    "sweep_silent": Row(
        lambda w, t: setattr(w.sweep, "looked_at", w.began + t - t % 12),
        lambda w, t: setattr(w.sweep, "looked_at", w.began), 30, Found("sweep_silent", "for 30 s")),
    "recovery_pass_failing": Row(
        lambda w, t: setattr(w.recovery, "failures", 2), lambda w, t: setattr(w.recovery, "failures", 3), 0,
        Found("recovery_pass_failing", "3 times in a row")),
    "recovery_pass_silent": Row(
        lambda w, t: setattr(w.recovery, "ran_at", None if t < 210 else w.began + 210),
        lambda w, t: setattr(w.recovery, "ran_at", w.began), 300, Found("recovery_pass_silent", "for 5 minutes"), 500),
    "recover_stuck": Row(
        lambda w, t: setattr(w.recovery, "recover", (7, w.began + t - t % 180)),
        lambda w, t: setattr(w.recovery, "recover", (7, w.began)), 240,
        Found("recover_stuck", "for 4 minutes", job_id=7), 500),
    "recovery_closed": Row(
        _nothing, lambda w, t: setattr(w.recovery, "closed", True), 0, Found("recovery_closed")),
    "clocks_apart": Row(
        lambda w, t: setattr(w.database, "value", -30.0 if t < 50 else -2.0),
        lambda w, t: setattr(w.database, "value", -2.5), 60,
        Found("clocks_apart", "the database's is 2.5 s behind")),
    "disk_low": Row(
        lambda w, t: setattr(w.disk, "value", Disk(1000 * GIB, 20 * GIB) if t % 2 else Disk(100 * GIB, 15 * GIB)),
        lambda w, t: setattr(w.disk, "value", Disk(49 * GIB, 7 * GIB)), 0,
        Found("disk_low", "7.0 of 49.0 GiB free")),
    "disk_silent": Row(
        lambda w, t: setattr(w.disk, "good_at", w.began + t - t % 21),  # a sleeping disk starts in 10 s
        lambda w, t: setattr(w.disk, "good_at", w.began), 30, Found("disk_silent", "for 30 s")),
    "log_not_written": Row(
        _nothing, lambda w, t: setattr(w, "unwritten", (43, "Access is denied") if t >= 3 else (40, "")), 3,
        Found("log_not_written", "3 lines: Access is denied")),
    "database_unreachable": Row(
        lambda w, t: setattr(w.database, "good_at", w.began + t - t % 31),
        lambda w, t: (setattr(w.database, "good_at", w.began),
                      setattr(w.database, "error", psycopg.OperationalError("connection refused\nIs it on?")))[0], 45,
        Found("database_unreachable", "for 45 s: OperationalError: connection refused")),
    "database_refuses_writes": Row(
        _nothing, lambda w, t: setattr(w, "troubles", Troubles(4, "", 6, "53100") if t >= 3 else w.troubles), 3,
        Found("database_refuses_writes", "its disk is full (53100)")),
    "instance_lock_lost": Row(
        _nothing, lambda w, t: setattr(w, "lock_lost", True), 0, Found("instance_lock_lost")),
    "event_loop_stuck": Row(_stuck_for(4), _stuck_for(400), 6, Found("event_loop_stuck", "for 5 s")),
    "hub_ticker_silent": Row(_stuck_for(40), _old_tick, 30, Found("hub_ticker_silent", "for 30 s")),
    "requests_waiting": Row(
        lambda w, t: w.loop(busy=40, waiting=250 if t % 14 else 0), lambda w, t: w.loop(busy=40, waiting=12), 15,
        Found("requests_waiting", "all 40 for 15 s; 12 requests wait")),
    "requests_failing": Row(
        _failed_requests(1, 302, 601), _failed_requests(1, 302, 600), 600,
        Found("requests_failing", "3 in 10 minutes, the last at POST /api/jobs"), 700),
    "connections_refused": Row(
        _nothing, lambda w, t: w.loop(refused=22 if t >= 3 else 20, busiest=("10.0.0.9", 3000) if t <= 3 else None), 3,
        Found("connections_refused", "2 in the last minute; 3000 open", "10.0.0.9")),
    "after_commit_failed": Row(
        _nothing, lambda w, t: setattr(w, "troubles", Troubles(5 if t >= 3 else 4, "Hub.publish", 5, "")), 3,
        Found("after_commit_failed", "Hub.publish")),
}


def test_every_check_has_a_row_and_its_words(clock: Stepping):
    """Catches a check added to the table without its limit tested, and one whose alert no page can explain."""
    names = [name for name, _ in checks_of(World(clock).parts())]
    assert sorted(names) == sorted(ROWS)
    assert set(names) <= set(WORDS)


def test_a_healthy_server_has_no_alert_for_an_hour(clock: Stepping):
    assert found_in(World(clock), _nothing, 3600) == []


@pytest.mark.parametrize("kind", ROWS)
def test_a_check_finds_nothing_at_its_closest_normal_event_and_its_kind_past_its_limit(clock: Stepping, kind: str):
    """Catches a limit set too close to what happens every day, and one that never comes or comes late."""
    row = ROWS[kind]
    assert [one for one in found_in(World(clock), row.near, row.near_for) if one[1].kind == kind] == []
    past = [one for one in found_in(World(clock), row.past, row.second + 1) if one[1].kind == kind]
    assert past[0] == (row.second, row.said)


def test_a_pause_does_not_count_for_a_job_in_doubt(clock: Stepping):
    """Catches 'in doubt' raised for a pause: the job cannot be settled while no cycle runs."""
    def scenario(w: World, t: int) -> None:
        w.e2(in_doubt=7, paused=20 <= t < 100)
    found = found_in(World(clock), scenario, 140)
    assert [second for second, one in found if one.kind == "admission_in_doubt"][0] == 130


@pytest.mark.parametrize("kind", ["e2_lock_held", "submit_waiting"])
def test_what_ended_between_two_looks_still_counts(clock: Stepping, kind: str):
    """Catches the longest hold and wait of the last 10 s left out: one of 5.6 s may end between two looks."""
    def scenario(w: World, t: int) -> None:
        w.e2(lock_held_s=None, held_recent_s=5.6 if 3 <= t < 13 else 0.0, waited_recent_s=5.6 if 3 <= t < 13 else 0.0)
    assert [second for second, one in found_in(World(clock), scenario, 30) if one.kind == kind] == list(range(3, 13))


def test_e2s_lock_is_judged_by_its_own_age(clock: Stepping):
    """Catches the age of the last cycle read for the lock's (planted bug 7). Right after a start or a wake-up what the
    lock remembers does not count yet, so only its own age tells of a hold that goes on; and a cycle that ended long ago,
    as in a pause, is no hold."""
    held = found_in(World(clock), lambda w, t: w.e2(lock_held_s=float(t)), 10, since=clock.monotonic())
    assert [second for second, one in held if one.kind == "e2_lock_held"] == [6, 7, 8, 9, 10]
    old = found_in(World(clock), lambda w, t: w.e2(last_cycle_s=60.0 + t), 10)
    assert [one.kind for _, one in old] == []


def test_the_disk_is_low_until_it_has_clearly_more(clock: Stepping):
    """Catches an alert that comes and goes with every file: it begins under 15% and 20 GiB and ends at 16% or 22."""
    world, free = World(clock), [15.0, 14.9, 15.9, 16.0, 15.0, 14.9, 15.9]
    found = found_in(world, lambda w, t: setattr(w.disk, "value", Disk(100 * GIB, int(free[t] * GIB))), 6)
    assert [second for second, one in found if one.kind == "disk_low"] == [1, 2, 5, 6]
    big = [21.0, 19.9, 21.9, 22.0]
    found = found_in(World(clock), lambda w, t: setattr(w.disk, "value", Disk(1000 * GIB, int(big[t] * GIB))), 3)
    assert [second for second, one in found if one.kind == "disk_low"] == [1, 2]


def test_failed_requests_are_over_after_2_minutes_without_one(clock: Stepping):
    found = found_in(World(clock), _failed_requests(1, 2, 3), 200)
    assert [second for second, one in found if one.kind == "requests_failing"] == list(range(3, 123))


def test_a_wake_up_raises_none_of_them(clock: Stepping):
    """Catches a laptop that wakes up to a list of alerts: every age spans the sleep, some for a while longer. The
    watchdog itself says server_stalled."""
    world = World(clock)
    checks = checks_of(world.parts())
    assert found_in(world, _nothing, 20, checks=checks) == []
    slept_at = clock.monotonic()
    clock.advance(7200.0)
    woke_at = clock.monotonic()

    def waking(w: World, t: int) -> None:
        old, slept = slept_at, clock.monotonic() - slept_at
        w.sweep.calm = woke_at
        w.recovery.ran_at = old if t < 209 else w.recovery.ran_at
        w.recovery.recover = (7, old) if t < 170 else None
        w.sweep.looked_at = old if t < 12 else w.sweep.looked_at
        w.sweep.turn(clock.monotonic(), 2 <= t < 20)
        w.admission.turn(clock.monotonic(), 2 <= t < 20)
        w.disk.good_at = old if t < 10 else w.disk.good_at
        w.database.good_at = old if t < 25 else w.database.good_at
        w.database.value = -7200.0 if t < 30 else 0.0
        w.stuck = t < 2
        w.loop(hub_ticked_at=old) if t < 3 else None
        w.e2(queued=3 if t < 40 else 0, last_cycle_s=slept if t < 3 else 0.3, lock_held_s=slept if t < 3 else None,
             held_recent_s=slept if t < 3 else 7203.0 if t < 13 else 0.0,
             waited_recent_s=slept if t < 1 else 7201.0 if t < 11 else 0.0, in_doubt=7 if t < 20 else None)

    assert found_in(world, waking, 400, since=woke_at, checks=checks) == []


def _healed(w: World, _t: int) -> None:
    """Everything is well again; turn() sees to the times."""
    w.programs, w.uploads.free, w.database.value, w.database.error = 1, 16, 0.0, None
    w.recovery.recover = None
    w.e2(queued=0, paused=False, reason=None, in_doubt=None)
    w.loop(busy=3, waiting=0)
    for loop in (w.admission, w.sittings, w.sweep):
        loop.turn(w.clock.monotonic(), False)


SLOW = {kind: ROWS[kind].past for kind in (
    "admission_in_doubt", "admission_paused", "queue_standing", "uploads_full", "sweep_silent", "recovery_pass_silent",
    "recover_stuck", "clocks_apart", "disk_silent", "database_unreachable", "hub_ticker_silent", "requests_waiting")} | {
    "admission_cycle_failed": lambda w, t: w.admission.turn(w.clock.monotonic(), True),
    "sitting_sweep_failing": lambda w, t: w.sittings.turn(w.clock.monotonic(), True),
    "sweep_failing": lambda w, t: w.sweep.turn(w.clock.monotonic(), True)}


@pytest.mark.parametrize("kind", SLOW)
def test_an_alert_whose_cause_outlasts_a_sleep_goes_on_holding(clock: Stepping, board: Board, kind: str):
    """The code review's finding 1. Catches "over" said of what goes on: ages start again at a wake-up, so a check whose
    limit is over 10 s found nothing for a while. Its end after the wake-up is said as soon as ever."""
    world = World(clock)
    dog = Watchdog(checks_of(world.parts()), clock, board.publish)

    def live(scenario: Scenario, seconds: range) -> None:
        for t in seconds:
            world.turn()
            scenario(world, t)
            if kind == "clocks_apart" and slept <= t < slept + 9:  # the first question after the wake-up takes a while
                world.database.good_at = fell_asleep
            world.run_posted()
            dog.look()
            clock.advance(1.0)

    slept, fell_asleep = ROWS[kind].second + 5, 0.0
    live(SLOW[kind], range(slept))
    said = [event for event in board.events if event["kind"] == kind]
    assert [event["type"] for event in said] == ["alert"]
    fell_asleep = clock.monotonic() - 1.0
    clock.advance(40.0)
    live(SLOW[kind], range(slept, slept + 50))
    assert "alert_over" not in [event["type"] for event in board.events if event["kind"] == kind]
    live(_healed, range(slept + 50, slept + 50 + 40))
    assert board.events[-1] == {"type": "alert_over", "kind": kind, "job_id": said[0]["job_id"]}


def test_a_cause_that_ended_in_a_sleep_is_over_and_a_new_one_needs_its_whole_time(clock: Stepping, board: Board):
    """Catches an alert that goes on for ever after a sleep, and one that comes back at once: what holds on is the cause
    from before the sleep, not the next one."""
    world = World(clock)
    dog = Watchdog(checks_of(world.parts()), clock, board.publish)

    def live(paused: bool, seconds: int) -> None:
        for _ in range(seconds):
            world.turn()
            world.e2(paused=paused, reason="sandbox failing" if paused else None)
            dog.look()
            clock.advance(1.0)

    def times() -> list[str]:
        return [event["type"] for event in board.events if event["kind"] == "admission_paused"]

    live(True, 70)
    clock.advance(40.0)
    live(False, 5)
    live(True, 59)
    assert times() == ["alert", "alert_over"]
    live(True, 5)
    assert times() == ["alert", "alert_over", "alert"]


@pytest.mark.parametrize("how", ["fails", "hangs"])
def test_one_old_answer_of_the_database_is_no_wrong_clock(clock: Stepping, how: str):
    """The code review's finding 5. Catches clocks_apart from a reading that nothing confirms: Docker's clock is behind
    for one answer after a wake-up, then the database is gone."""
    def scenario(w: World, _t: int) -> None:
        w.database.value, w.database.good_at = -30.0, w.began
        w.database.error = psycopg.OperationalError("connection refused") if how == "fails" else None
    assert [one for _, one in found_in(World(clock), scenario, 200) if one.kind == "clocks_apart"] == []


def test_what_failed_during_the_start_is_an_alert(clock: Stepping):
    """The code review's finding 6. Catches a hook that failed after a COMMIT of the start, or a write it was refused,
    taken for what the count stood at: the watchdog starts last. What another server of the process counted stays out."""
    world = World(clock)
    kinds = [one.kind for _, one in found_in(world, _nothing, 0, checks=checks_of(world.parts()))]
    assert kinds == []
    checks = checks_of(replace(world.parts(), counted=Troubles(3, "", 4, "")))
    assert [one.kind for _, one in found_in(world, _nothing, 0, checks=checks)] == [
        "log_not_written", "database_refuses_writes", "after_commit_failed"]


def test_a_server_log_that_cannot_be_rotated_is_said_until_it_can(clock: Stepping):
    """The silent failure review's finding 1. Catches a log that grows past its bound for as long as somebody holds it open."""
    def scenario(w: World, t: int) -> None:
        w.not_rotated = "PermissionError: in use" if 3 <= t < 200 else ""
    found = [(second, one) for second, one in found_in(World(clock), scenario, 210) if one.kind == "log_not_written"]
    assert [second for second, _ in found] == list(range(3, 200))
    assert found[0][1].detail == "it cannot be rotated and grows on: PermissionError: in use"


def _loop_stops(w: World, _t: int) -> None:
    w.stuck = True


def _database_gone(w: World, _t: int) -> None:
    w.database.error = psycopg.OperationalError("connection refused")


def _sweep_fails(w: World, _t: int) -> None:
    w.sweep.turn(w.clock.monotonic(), True)


def _paused_now(w: World, _t: int) -> None:
    w.e2(paused=True, reason="sandbox failing")


BLIND: list[tuple[str, Scenario, Scenario]] = [  # the alert, its cause, and what then keeps its check from judging it
    ("hub_ticker_silent", _old_tick, _loop_stops),
    ("requests_waiting", ROWS["requests_waiting"].past, _loop_stops),
    ("requests_failing", _failed_requests(1, 2, 3), _loop_stops),
    ("connections_refused", ROWS["connections_refused"].past, _loop_stops),
    ("clocks_apart", ROWS["clocks_apart"].past, _database_gone),
    ("sweep_silent", ROWS["sweep_silent"].past, _sweep_fails),
    ("admission_in_doubt", ROWS["admission_in_doubt"].past, _paused_now)]


@pytest.mark.parametrize(("kind", "cause", "blind"), BLIND, ids=[row[0] for row in BLIND])
def test_an_alert_is_not_over_while_its_check_cannot_tell(clock: Stepping, board: Board, kind: str, cause: Scenario,
                                                          blind: Scenario):
    """The silent failure review's finding 3. Catches "over" said because nobody could look for 20 s, and an alert that then
    comes back with a new beginning; and one that outlives its cause."""
    world = World(clock)
    dog = Watchdog(checks_of(world.parts()), clock, board.publish)

    def live(seconds: int, *scenarios: Scenario) -> None:
        for _ in range(seconds):
            world.turn()
            for scenario in scenarios:
                scenario(world, int(clock.monotonic() - world.began))
            world.run_posted()
            dog.look()
            clock.advance(1.0)

    def said() -> list[str]:
        return [event["type"] for event in board.events if event["kind"] == kind and event["type"] == "alert_over"]

    live(10 if kind == "requests_failing" else ROWS[kind].second + 2, cause)
    assert ("alert", kind) in board.kinds()
    live(20, cause, blind)
    assert said() == []
    world.stuck, world.database.error = False, None
    world.sweep.turn(clock.monotonic(), False)
    world.e2(paused=False, reason=None)
    live(25, cause)
    assert said() == []
    if kind not in ("requests_failing", "connections_refused"):  # whose end is their own window's
        live(40, _healed)
        assert said() == ["alert_over"]


def test_a_check_that_cannot_tell_raises_nothing(clock: Stepping):
    """Catches the rule above taken for a finding: with no alert before, a loop that stands still says that alone."""
    found = found_in(World(clock), _loop_stops, 100)
    assert {one.kind for _, one in found} == {"event_loop_stuck"}


def test_after_a_callback_that_failed_nothing_is_judged_by_the_old_copy(clock: Stepping, board: Board):
    """The silent failure review's finding 4. Catches a hub called silent because its copied tick is old."""
    world = World(clock)
    broken = False

    def seen() -> Seen:
        if broken:
            raise RuntimeError("test: no such count")
        return world.seen

    dog = Watchdog(checks_of(replace(world.parts(), seen=seen)), clock, board.publish)
    for second in range(75):
        broken = second >= 5
        world.turn()
        dog.look()
        clock.advance(1.0)
    assert board.kinds() == [("alert", "check_failing")]


def test_a_check_that_fails_every_other_look_is_failing(clock: Stepping, board: Board, json_log: Path):
    """The silent failure review's finding 11. Catches a check that is well after one good look: 60 s are never reached, and
    each failure writes its traceback."""
    flaky = Switch()
    dog = dog_of(clock, board, flaky)
    for second in range(int(CHECK_FAILING_S) + 2):
        flaky.broken = RuntimeError("test: now and then") if second % 2 == 0 else None
        look(dog, clock, 1)
    assert board.kinds() == [("alert", "check_failing")]
    assert len(logged(json_log, "watchdog_check_failed")) == 1
    flaky.broken = None
    look(dog, clock, 30)
    assert board.kinds() == [("alert", "check_failing"), ("alert_over", "check_failing")]


def _wired(clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **given: Any) -> Parts:
    """The Parts that app/main.py makes of a server whose lock and edge are the test's."""
    made: list[Parts] = []

    def checks(parts: Parts) -> list[tuple[str, Check]]:
        made.append(parts)
        return []

    monkeypatch.setattr(main_module, "checks_of", checks)
    monkeypatch.setattr(main_module, "Probe", lambda name, ask, _clock: SimpleNamespace(name=name, ask=ask))
    state = SimpleNamespace(uploads=Uploads(), failed_requests=(5, "GET /api/jobs"))
    app: Any = SimpleNamespace(state=SimpleNamespace(e4=state, edge=given.get("edge")))
    running: Any = SimpleNamespace(e1=SimpleNamespace(supervised=lambda: [1, 2], faults=lambda: (0, 0)), e2=World(clock),
                                   hub=SimpleNamespace(last_tick=lambda: 12.5, publish=None), recovery=Repair(),
                                   lock=given.get("lock", SimpleNamespace(lost=False)))
    running.e2.admission_state = lambda: running.e2.state

    async def wire() -> None:
        loops: Any = Loop()
        main_module._watchdog(app, running, loops, loops, loops, replace(Config(), data_dir=tmp_path), clock,
                              Troubles(0, "", 0, ""))

    asyncio.run(wire())
    return made[0]


@pytest.mark.parametrize(("ahead", "took", "said"), [
    (5.0, 0.0, 5.0), (-5.0, 0.0, -5.0), (5.0, 2.0, 5.0), (-5.0, 2.0, -5.0), (0.0, 8.0, 0.0), (0.0, 0.0, 0.0)])
def test_the_database_clock_is_compared_less_what_the_question_took(clock: Stepping, tmp_path: Path, ahead: float,
                                                                   took: float, said: float,
                                                                   monkeypatch: pytest.MonkeyPatch):
    """The code review's finding 10. Catches a wrong sign, asked and answered mixed up, and a slow answer taken for a wrong
    clock. The database looks at its clock in the middle of the question; half its time is what nobody can tell."""
    def check() -> datetime:
        clock.advance(took / 2)
        there = datetime.fromtimestamp(clock.time() + ahead, UTC)
        clock.advance(took / 2)
        return there

    parts = _wired(clock, tmp_path, monkeypatch, lock=SimpleNamespace(lost=True, check=check))
    ask: Any = parts.database
    lost = -took / 2 if ahead > 0 else took / 2 if ahead < 0 else 0.0
    assert ask.ask() == pytest.approx(said + lost)
    assert parts.lock_lost()


def test_what_the_edge_took_and_refused_and_the_threads_reach_the_checks(clock: Stepping, tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch):
    """The code review's finding 10. Catches connections_refused that counts only one of the two ends of a place, and the
    threads' numbers in each other's place."""
    edge = SimpleNamespace(stats=SimpleNamespace(taken=3, refused=4),
                           places=SimpleNamespace(busiest=lambda: ("10.0.0.9", 70)))
    seen = _wired(clock, tmp_path, monkeypatch, edge=edge).seen()
    assert (seen.hub_ticked_at, seen.busy, seen.places, seen.waiting) == (12.5, 0, 40, 0)
    assert (seen.failed, seen.failed_at, seen.refused, seen.busiest) == (5, "GET /api/jobs", 7, ("10.0.0.9", 70))
    bare = _wired(clock, tmp_path, monkeypatch).seen()
    assert (bare.refused, bare.busiest) == (0, None)


def test_the_disks_question_is_for_data_dirs_disk_and_waits_for_the_log(clock: Stepping, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch):
    asked: list[Any] = []
    monkeypatch.setattr(main_module.shutil, "disk_usage", lambda path: asked.append(path) or SimpleNamespace(
        total=100, used=70, free=30))
    monkeypatch.setattr(main_module, "wait_written", lambda: asked.append("the log"))
    ask: Any = _wired(clock, tmp_path, monkeypatch).disk
    assert (ask.ask(), asked) == (Disk(100, 30), [tmp_path, "the log"])


def test_a_callback_that_fails_on_the_loop_is_the_checks_failure(clock: Stepping):
    """Catches an error swallowed on the event loop, after which the loop would look stuck for ever."""
    world = World(clock)

    def broken() -> Seen:
        raise RuntimeError("test: no such count")

    checks = dict(checks_of(replace(world.parts(), seen=broken)))
    assert list(checks["event_loop_stuck"](Look(1000.0, 0.0))) == []
    with pytest.raises(RuntimeError, match="no such count"):
        list(checks["event_loop_stuck"](Look(1001.0, 0.0)))


def test_one_callback_at_a_time_waits_on_a_loop_that_is_stuck(clock: Stepping):
    """Catches a callback a second piling up on it."""
    world = World(clock)
    found_in(world, _stuck_for(60), 50)
    assert len(world.posted) == 1


def test_a_publish_that_fails_after_a_commit_is_one_alert_tried_and_no_loop(db: TempDb, clock: Stepping,
                                                                            json_log: Path):
    """Question f. Catches after_commit_failed raised through the hub that has just failed a hook, whose failure would be
    a hook's again: the alert is tried once, one line says that it failed, and nothing tries again within REPEAT_S."""
    tried: list[str] = []

    def publish(event: dict[str, Any]) -> None:
        tried.append(event["type"])
        raise RuntimeError("test: the hub is broken")

    dog = Watchdog(checks_of(replace(World(clock).parts(), troubles=db_module.troubles)), clock, publish)
    dog.look()
    with tx("E2") as cur:
        cur.after_commit(partial(publish, {"type": "job_state"}))
    assert tried == ["job_state"]
    for _ in range(5):
        clock.advance(1.0)
        dog.look()
    assert tried == ["job_state", "alert"]
    [line] = logged(json_log, "alert_failed")
    assert (line["type"], line["kind"], line["error"]) == ("alert", "after_commit_failed",
                                                           "RuntimeError: test: the hub is broken")
    assert db.stubs.hub.events == []
    assert_invariants()


def test_the_hubs_last_good_tick_is_one_whose_parts_all_went_well(clock: Stepping, driver: Driver, json_log: Path,
                                                                  monkeypatch: pytest.MonkeyPatch):
    """Catches a hub that ticks but no longer checks its pages, taken for one that does."""
    tick(driver, clock, 1.0)
    good = clock.monotonic()
    assert driver.hub.last_tick() == good

    def broken(_now: float) -> None:
        raise RuntimeError("test: the timers are broken")

    with monkeypatch.context() as patch:
        patch.setattr(driver.hub, "_timers", broken)
        tick(driver, clock, 1.0)
        tick(driver, clock, 1.0)
        assert driver.hub.last_tick() == good
    tick(driver, clock, 1.0)
    assert driver.hub.last_tick() == clock.monotonic()
    assert len(logged(json_log, "hub_tick_failed")) == 1
