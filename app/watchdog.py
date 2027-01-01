"""The watchdog (PRODUCT_SPEC section 20; slice C-1c, docs/plans/C-1c.md): one thread that looks once a second whether the
server still does its work, and tells staff when it does not.

It imports no engine. A check is a function that gets a Look and gives what it found wrong; checks_of() makes them all from
the Parts that app/main.py hands over. A look reads memory only: what may hang, the disk and the database, is asked by a
Probe on a thread of its own, and a check reads how old the last good answer is; what belongs to the event loop is copied
by a callback there. No look waits for a lock that somebody may hold long, E2's above all. So nothing that the watchdog
looks at can stop it.

What a check finds is an alert at once, again every REPEAT_S while it holds, and over after CLEAR_S without it. The alerts
of a look go out first and the log is written after them, because the log may be on the disk that hangs. A look that
comes more than LATE_S late means that the process stood still (the PC slept, or was overloaded): that is one alert,
server_stalled, and every age starts again, so a laptop that wakes up does not raise all the others.

Who watches the watchdog: the hub reads last_look() at each of its ticks and raises watchdog_silent itself; the console
shows how long ago the last look ended. The numbers are proposals (the plan's table of checks).
"""
from __future__ import annotations

import threading
import traceback
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Generic, NamedTuple, Protocol, TypeVar

from app.common.clock import Clock, RealClock
from app.common.db import Troubles, troubles
from app.common.logging import log, not_rotated, unwritten
from app.common.types import LOCK_RECENT_S, SANDBOX_FAILING, AdmissionState, Failing

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)

LOOK_EVERY_S: Final = 1.0
REPEAT_S: Final = 60.0
CLEAR_S: Final = 10.0
LATE_S: Final = 5.0           # a look this much later than due: the process stood still
CHANGED_S: Final = 5.0        # between two alerts of a kind that only happens, when the second says something else
HAPPENS: Final = frozenset({"server_stalled", "clock_step", "after_commit_failed"})  # those; the others hold
CLOCK_STEP_S: Final = 2.0     # the wall clock against the steady one, from one look to the next
CHECK_FAILING_S: Final = 60.0
PROBE_EVERY_S: Final = 10.0
ANSWER_OLD_S: Final = 30.0    # an answer of a probe that three questions have not confirmed
# The checks' limits (the plan's table, where each has its closest normal event).
FAILED_LATELY_S: Final = 15.0       # a loop that failed so lately still fails: failures that come and go count
FAILING_S: Final = 60.0
NO_CYCLE_S: Final = 5.0
LOCK_HELD_S: Final = 5.0            # more than this
LOCK_WAITED_S: Final = 2.0          # more than this
IN_DOUBT_S: Final = 30.0
PAUSED_S: Final = 60.0
STANDING_S: Final = 60.0
FAULTY_USERS: Final = 3
UPLOADS_FULL_S: Final = 15.0
SWEEP_SILENT_S: Final = 30.0
PASSES_FAILED: Final = 3
PASS_SILENT_S: Final = 300.0        # since the last pass or the last stall
PASS_MISSING_S: Final = 1200.0      # since the last pass, however often the sweep stalled; a stall of the process is a late look
RECOVER_STUCK_S: Final = 240.0
CLOCKS_APART_S: Final = 2.0         # more than this
CLOCKS_APART_FOR_S: Final = 60.0
GIB: Final = 1 << 30
DISK_LOW: Final = (15, 20 * GIB)    # under this per cent and under these bytes
DISK_FINE: Final = (16, 22 * GIB)   # from one of the two on it is over
DISK_SILENT_S: Final = 30.0
LAST_MINUTE_S: Final = 60.0
DATABASE_SILENT_S: Final = 45.0
LOOP_STUCK_S: Final = 5.0
TICK_SILENT_S: Final = 30.0
REQUESTS_WAITING_S: Final = 15.0
REQUESTS_FAILED: Final = 3
REQUESTS_FAILED_IN_S: Final = 600.0
REQUESTS_FINE_S: Final = 120.0      # without another one it is over
_REFUSED: Final = {"53100": "its disk is full", "58030": "it cannot read or write its files", "25006": "it only reads",
                   "XX001": "its files are damaged", "XX002": "its files are damaged"}  # db.WRITES_REFUSED in words
_REAL: Final = RealClock()    # stop() is bounded in real time, whatever clock the looks run on


class Found(NamedTuple):
    """What a check found: the alert's kind, the numbers behind it, and the address or the job it is about."""
    kind: str
    detail: str = ""
    address: str | None = None
    job_id: int | None = None


@dataclass(frozen=True)
class Look:
    """One look: when it began, since when ages count (the watchdog's start or the last late look), the alerts that held
    when that late look came, and those that a check says go on if they hold now (goes_on())."""
    now: float
    since: float
    held: frozenset[tuple[str, int | None]] = frozenset()
    going_on: set[tuple[str, int | None]] = field(default_factory=set)

    def age(self, at: float | None) -> float:
        """Seconds since at, or since ages count when that is later or at is None (it has not happened yet)."""
        return self.now - (self.since if at is None else max(self.since, at))

    def still(self, kind: str, at: float | None, job_id: int | None = None) -> bool:
        """Whether an alert from before the last late look goes on: nothing newer than that look says that its cause, which
        began or was last well at at, has ended. Without it every alert whose limit is over CLEAR_S would be over soon after
        a wake-up, and come back (the code review's finding 1)."""
        return (kind, job_id) in self.held and (at is None or at < self.since)

    def goes_on(self, kind: str, job_id: int | None = None) -> None:
        """Said by a check that cannot tell: an alert that holds is not over, and none begins. Without it "over" is said
        because nobody could look (the silent failure review's finding 3)."""
        self.going_on.add((kind, job_id))


Check = Callable[[Look], Iterable[Found]]


class Held:
    """How long something has been true at every look."""

    def __init__(self) -> None:
        self._since: float | None = None
        self._again = False  # nothing has said that it ended since cannot_tell()

    def __call__(self, look: Look, true: bool) -> float:
        """Seconds since it became true; 0 while it is not."""
        if not true:
            self._since, self._again = None, False
            return 0.0
        if self._since is None:
            self._since = look.now
        return look.age(self._since)

    def over(self, look: Look, limit: float, kind: str, job_id: int | None = None) -> bool:
        """After the call of this look: whether it has been true for limit, or its alert goes on after a late look."""
        if self._since is None:
            return False
        if self._again:
            look.goes_on(kind, job_id)
        return look.age(self._since) >= limit or look.still(kind, self._since, job_id)

    def cannot_tell(self, look: Look, kind: str, job_id: int | None = None) -> None:
        """In place of the call: nobody could look. An alert that holds goes on, also while it is true again for less than
        the limit; a new one needs the whole time."""
        self._since, self._again = None, True
        look.goes_on(kind, job_id)


class Rise:
    """How much a count grew in the last window_s, from what it stood at: at the first look, unless given."""

    def __init__(self, window_s: float, last: int | None = None) -> None:
        self._window_s = window_s
        self._last = last
        self._grown: deque[tuple[float, int]] = deque()  # one entry a look in which it grew

    def __call__(self, look: Look, count: int) -> int:
        if self._last is not None and count > self._last:
            self._grown.append((look.now, count - self._last))
        self._last = count
        while self._grown and look.now - self._grown[0][0] >= self._window_s:
            self._grown.popleft()
        return sum(grown for _, grown in self._grown)


class Probe(threading.Thread, Generic[T]):
    """Asks one question that may hang, every every_s on the clock, on a thread of its own: value is the last good
    answer and good_at when it came (the start until there is one), error why the last question failed, None when it did
    not. While a question hangs no other is asked."""

    def __init__(self, name: str, ask: Callable[[], T], clock: Clock, every_s: float = PROBE_EVERY_S) -> None:
        super().__init__(name=f"probe-{name}", daemon=True)
        self._probe = name
        self._ask = ask
        self._clock = clock
        self._every_s = every_s
        self._stopping = threading.Event()
        self._failure: str | None = None
        self.value: T | None = None
        self.good_at = clock.monotonic()
        self.error: Exception | None = None

    def run(self) -> None:
        while True:
            try:
                value = self._ask()
            except Exception as exc:  # noqa: BLE001 (kept for the check, logged when it starts or changes)
                self.error = exc
                if self._failure != _failure(exc):
                    self._failure = _failure(exc)
                    log.warning("watchdog_probe_failed", probe=self._probe, error=self._failure)
            else:
                self.value, self.error, self._failure = value, None, None
                self.good_at = self._clock.monotonic()
            if self._clock.wait(self._stopping, self._every_s):
                return

    def ask_no_more(self) -> None:
        self._stopping.set()

    def stop(self, timeout: float) -> bool:
        """No further question, and up to timeout real seconds for the one asked; False when it still hangs (the thread
        is a daemon, so it holds no exit up)."""
        self.ask_no_more()
        if self.ident is not None:
            self.join(timeout)
        return not self.is_alive()


@dataclass
class _Alert:
    """An alert that holds."""
    check: str
    first: float
    sent: float
    seen: float  # when it was last found
    said: str    # the detail sent last
    later: Found | None = None  # of HAPPENS: a newer one that says something else, for CHANGED_S after the last


@dataclass
class _Failing:
    """A check that raises, or did so within FAILED_LATELY_S: one that fails now and then is not well."""
    since: float
    last: float
    failure: str


class Watchdog(threading.Thread):
    """The one watchdog of the process. checks are named, in the order they run; publish is the hub's. It starts after
    the loops it watches and stops before them, so a stop raises nothing."""

    def __init__(self, checks: Sequence[tuple[str, Check]], clock: Clock, publish: Callable[[dict[str, Any]], None],
                 probes: Sequence[Probe[Any]] = ()) -> None:
        super().__init__(name="watchdog", daemon=True)
        self._checks = list(checks)
        self._clock = clock
        self._publish = publish
        self._probes = list(probes)
        self._stopping = threading.Event()
        self._last_look = self._since = clock.monotonic()
        self._began: float | None = None       # the last look, when it began
        self._ahead = 0.0                       # the wall clock's lead over the steady one, at the last look
        self._alerts: dict[tuple[str, int | None], _Alert] = {}
        self._held: frozenset[tuple[str, int | None]] = frozenset()  # those that held at the last late look
        self._failing: dict[str, _Failing] = {}  # the checks that raise

    def last_look(self) -> float:
        """When the last look ended, on the clock; the start before the first. From any thread."""
        return self._last_look

    def start(self) -> None:
        for probe in self._probes:
            probe.start()
        super().start()

    def run(self) -> None:
        while True:
            self.look()
            if self._clock.wait(self._stopping, LOOK_EVERY_S):
                return

    def stop(self, timeout: float) -> bool:
        """No further look or question, and up to timeout real seconds for those under way. True when all ended; those
        that did not are named (watchdog_stop_late) and end with the process."""
        self._stopping.set()
        for probe in self._probes:
            probe.ask_no_more()
        deadline = _REAL.monotonic() + timeout
        if self.ident is not None:
            self.join(timeout)
        for probe in self._probes:
            probe.stop(max(0.0, deadline - _REAL.monotonic()))
        still = [thread.name for thread in (self, *self._probes) if thread.is_alive()]
        if still:
            log.warning("watchdog_stop_late", timeout_s=timeout, still=still)
        return not still

    def look(self) -> None:
        """One look, on the calling thread: run() calls it, and tests do."""
        now = self._clock.monotonic()
        found = self._itself(now)
        look = Look(now, self._since, self._held)
        lines: list[Callable[[], None]] = []  # what the log gets, once every alert is out
        for name, check in self._checks:
            try:
                found += [(name, one) for one in check(look)]
            except Exception as exc:  # noqa: BLE001 (the others go on; logged when it starts or changes, then an alert)
                self._raised(name, now, exc, lines)
            else:
                failing = self._failing.get(name)
                if failing is not None and now - failing.last > FAILED_LATELY_S:
                    del self._failing[name]
        broken = [f"{name}: {one.failure}" for name, one in self._failing.items()
                  if one.last == now and look.age(one.since) >= CHECK_FAILING_S]
        if broken:
            found.append(("watchdog", Found("check_failing", "; ".join(broken))))
        self._tell(look, found, lines)
        for write in lines:
            write()
        self._last_look = self._clock.monotonic()

    def _itself(self, now: float) -> list[tuple[str, Found]]:
        """What the look sees of its own time: a look that came late (ages start again, and the clocks are compared
        anew: over a sleep they may part), or a wall clock that stepped since the last look."""
        began, self._began = self._began, now
        ahead = self._clock.time() - now
        stepped, self._ahead = ahead - self._ahead, ahead
        if began is None:
            return []
        late = now - began - LOOK_EVERY_S
        if late > LATE_S:
            self._since, self._held = now, frozenset(self._alerts)
            return [("watchdog", Found("server_stalled", f"it stood still for {late:.0f} s"))]
        if abs(stepped) > CLOCK_STEP_S:
            return [("watchdog", Found("clock_step", f"by {stepped:+.1f} s"))]
        return []

    def _raised(self, name: str, now: float, exc: Exception, lines: list[Callable[[], None]]) -> None:
        """A check that raised says nothing about its alerts: those that hold go on holding."""
        failure = _failure(exc)
        failing = self._failing.setdefault(name, _Failing(now, now, ""))
        failing.last = now
        if failing.failure != failure:
            failing.failure = failure
            lines.append(lambda: log.error("watchdog_check_failed", check=name, error=failure, traceback=_stack(exc)))
        for alert in self._alerts.values():
            if alert.check == name:
                alert.seen = now

    def _tell(self, look: Look, found: list[tuple[str, Found]], lines: list[Callable[[], None]]) -> None:
        """The alerts that begin, those that hold for another REPEAT_S, and the ends. A kind that only happens may happen
        again and say something else: the newest such one goes out CHANGED_S after the last, so none that lasts is lost."""
        now = look.now
        for name, one in found:
            key = (one.kind, one.job_id)
            alert = self._alerts.get(key)
            if alert is None:
                self._alerts[key] = alert = _Alert(name, now, now, now, one.detail)
                self._out(alert, one, now, lines)
                continue
            alert.seen = now
            if one.kind in HAPPENS and one.detail != alert.said:
                alert.later = one
            if now - alert.sent >= REPEAT_S:
                self._out(alert, one, now, lines)
        for key in look.going_on & self._alerts.keys():
            self._alerts[key].seen = now
        for alert in self._alerts.values():
            if alert.later is not None and now - alert.sent >= CHANGED_S:
                self._out(alert, alert.later, now, lines)
        for (kind, job_id), alert in list(self._alerts.items()):
            if look.age(alert.seen) < CLEAR_S:
                continue
            del self._alerts[kind, job_id]
            self._send({"type": "alert_over", "kind": kind, "job_id": job_id}, lines)
            lines.append(_cleared(kind, job_id, alert.seen - alert.first))

    def _out(self, alert: _Alert, one: Found, now: float, lines: list[Callable[[], None]]) -> None:
        alert.sent, alert.said, alert.later = now, one.detail, None
        self._send(_event(*one), lines)
        lines.append(_line_of(one, now - alert.first))

    def _send(self, event: dict[str, Any], lines: list[Callable[[], None]]) -> None:
        try:
            self._publish(event)
        except Exception as exc:  # noqa: BLE001 (logged; not tried again before the alert's next REPEAT_S)
            failed = exc
            lines.append(lambda: log.error("alert_failed", type=event["type"], kind=event["kind"], error=_failure(failed),
                                           traceback=_stack(failed)))


def _event(kind: str, detail: str, address: str | None, job_id: int | None) -> dict[str, Any]:
    return {"type": "alert", "kind": kind, "detail": detail or None, "address": address, "job_id": job_id}


def _line_of(one: Found, held_s: float) -> Callable[[], None]:
    return lambda: log.error("watchdog_alert", kind=one.kind, detail=one.detail, address=one.address,
                             job_id=one.job_id, held_s=round(held_s, 1))


def _cleared(kind: str, job_id: int | None, held_s: float) -> Callable[[], None]:
    return lambda: log.info("watchdog_cleared", kind=kind, job_id=job_id, held_s=round(held_s, 1))


def _failure(exc: Exception) -> str:
    """A failure as its line and its alert name it, and by which a changed one is told from the same one again."""
    try:
        text = str(exc).strip().splitlines()
    except Exception:  # noqa: BLE001 (an exception that cannot be read must not end the watchdog; its type says enough)
        text = []
    return f"{type(exc).__qualname__}: {text[0]}" if text else type(exc).__qualname__


def _stack(exc: Exception) -> str:
    """For a line only, never before the alerts are out: it reads the source files from the disk."""
    return "".join(traceback.format_exception(exc))


# --- the checks -------------------------------------------------------------------------------------------------------------

class Turning(Protocol):
    """A loop on a thread of its own that says whether its turns fail."""

    def is_alive(self) -> bool: ...
    def failing(self) -> Failing | None: ...


class Sweeping(Turning, Protocol):
    def last_look(self) -> float: ...
    def calm_since(self) -> float: ...


class Recovering(Protocol):
    @property
    def closed(self) -> bool: ...
    def pass_ran_at(self) -> float | None: ...
    def failed_passes(self) -> int: ...
    def longest_recover(self) -> tuple[int, float] | None: ...


class Slots(Protocol):
    @property
    def most(self) -> int: ...
    @property
    def free(self) -> int: ...


class Asked(Protocol[T_co]):
    """A Probe, as a check reads it."""

    @property
    def value(self) -> T_co | None: ...
    @property
    def good_at(self) -> float: ...
    @property
    def error(self) -> Exception | None: ...


class Disk(NamedTuple):
    """DATA_DIR's disk, in bytes."""
    total: int
    free: int


class Seen(NamedTuple):
    """What belongs to the event loop, as a callback there copied it."""
    hub_ticked_at: float                # the hub's last good tick
    busy: int                           # request threads in use, of places; and requests that wait for one
    places: int
    waiting: int
    failed: int                         # requests that ended in an internal error, and the last one's method and route
    failed_at: str
    refused: int                        # connections that the edge took or refused a place
    busiest: tuple[str, int] | None     # the address with the most connections, and their number


@dataclass(frozen=True)
class Parts:
    """What the checks read; app/main.py fills it in. Each is asked at every look, from the watchdog's thread, and
    answers at once."""
    admission: Turning                              # E2's loop
    sittings: Turning                               # E2's SittingSweep
    sweep: Sweeping                                 # E4's
    recovery: Recovering                            # E4's
    uploads: Slots                                  # E4's places for uploads
    state: Callable[[], AdmissionState]             # E2's, read without E2's lock
    running: Callable[[], int]                      # how many programs E1 supervises
    faults: Callable[[], tuple[int, int]]           # E1's: attempts in a row ended by the server's fault, their users
    disk: Asked[Disk]
    database: Asked[float]                          # how far its clock is ahead of the server's, in seconds
    lock_lost: Callable[[], bool]                   # another server holds the instance lock
    post: Callable[[Callable[[], None]], object]    # runs a callback on the event loop, soon
    seen: Callable[[], Seen]                        # called there
    troubles: Callable[[], Troubles] = troubles
    unwritten: Callable[[], tuple[int, str]] = unwritten    # from 0 at the server's start
    not_rotated: Callable[[], str] = not_rotated
    counted: Troubles | None = None                 # troubles() before the server's start; None: what the first look sees


class _EventLoop:
    """What the callback on the event loop copied, and how long the one under way has waited. One at a time: a loop that
    is stuck gets no second."""

    def __init__(self, parts: Parts) -> None:
        self._parts = parts
        self._asked = 0             # callbacks posted, by the watchdog
        self._answered = 0          # and run, by the loop, which writes its answer first
        self._asked_at = 0.0
        self._copy: Seen | None = None
        self._error: Exception | None = None
        self._stuck = False
        self.free_since = float("-inf")  # when it was first seen to run again after it had been stuck

    @property
    def seen(self) -> Seen | None:
        """None before the first answer, after one that failed, and while the loop is stuck: what it says then is old."""
        return None if self._stuck else self._copy

    def ask(self, look: Look) -> float:
        """Posts the next callback, or says how long the one under way has waited. Raises what the last one raised."""
        if self._answered != self._asked:
            waited = look.age(self._asked_at)
            self._stuck = self._stuck or waited >= LOOP_STUCK_S
            return waited
        if self._stuck:
            self._stuck, self.free_since = False, look.now
        error, self._error = self._error, None
        self._asked += 1
        self._asked_at = look.now
        self._parts.post(self._answer)
        if error is not None:
            raise error
        return 0.0

    def _answer(self) -> None:
        try:
            self._copy = self._parts.seen()
        except Exception as exc:  # noqa: BLE001 (raised by the next look, whose check then fails and says so)
            self._copy, self._error = None, exc
        self._answered += 1


class _Checks:
    """One public method a check, named after the kind it finds; checks_of() takes them in this order. A limit that is
    held for some time counts from the first look that saw it, and from none before a late look."""

    def __init__(self, parts: Parts) -> None:
        self._parts = parts
        self._loop = _EventLoop(parts)
        self._cycles_fail, self._sittings_fail, self._sweeps_fail = Held(), Held(), Held()
        self._doubt, self._paused, self._standing = Held(), Held(), Held()
        self._doubted: int | None = None
        self._uploads_full, self._apart, self._threads_busy = Held(), Held(), Held()
        self._disk_low = False
        counted = parts.counted
        self._unwritten = Rise(LAST_MINUTE_S, None if counted is None else 0)
        self._refused_writes = Rise(LAST_MINUTE_S, None if counted is None else counted.refused_writes)
        self._failed, self._failed_lately = Rise(REQUESTS_FAILED_IN_S), Rise(REQUESTS_FINE_S)
        self._refused = Rise(LAST_MINUTE_S)
        self._refusals: int | None = None
        self._busiest: tuple[str, int] | None = None
        self._hooks = Rise(LOOK_EVERY_S, None if counted is None else counted.failed_hooks)

    # --- E2's queue and E1's programs ---

    def admission_loop_died(self, _look: Look) -> Iterable[Found]:
        if not self._parts.admission.is_alive():
            yield Found("admission_loop_died", _wait(self._parts.state().queued))

    def admission_cycle_failed(self, look: Look) -> Iterable[Found]:
        held = self._cycles_fail(look, _fails(look, self._parts.admission.failing()))
        if self._cycles_fail.over(look, FAILING_S, "admission_cycle_failed"):
            yield Found("admission_cycle_failed", _for(held))

    def admission_stalled(self, look: Look) -> Iterable[Found]:
        state = self._parts.state()
        ended = None if state.last_cycle_s is None else look.now - state.last_cycle_s
        if state.queued and look.age(ended) >= NO_CYCLE_S:
            yield Found("admission_stalled", f"no try has ended {_for(look.age(ended))}; {_wait(state.queued)}")

    def e2_lock_held(self, look: Look) -> Iterable[Found]:
        state = self._parts.state()
        held = 0.0 if state.lock_held_s is None else look.age(look.now - state.lock_held_s)
        if _recent_counts(look, LOCK_HELD_S):
            held = max(held, state.held_recent_s)
        if held > LOCK_HELD_S:
            yield Found("e2_lock_held", _for(held))

    def submit_waiting(self, look: Look) -> Iterable[Found]:
        waited = self._parts.state().waited_recent_s
        if waited > LOCK_WAITED_S and _recent_counts(look, LOCK_WAITED_S):
            yield Found("submit_waiting", f"somebody waited {waited:.1f} s")

    def admission_in_doubt(self, look: Look) -> Iterable[Found]:
        state = self._parts.state()
        if state.in_doubt != self._doubted:  # another job's time begins anew
            self._doubted = state.in_doubt
            self._doubt(look, False)
        if state.in_doubt is not None and state.paused:  # no cycle settles it meanwhile
            self._doubt.cannot_tell(look, "admission_in_doubt", state.in_doubt)
            return
        held = self._doubt(look, state.in_doubt is not None)
        if self._doubt.over(look, IN_DOUBT_S, "admission_in_doubt", state.in_doubt):
            yield Found("admission_in_doubt", f"{_for(held)}; {_wait(state.queued)}", job_id=state.in_doubt)

    def admission_paused(self, look: Look) -> Iterable[Found]:
        state = self._parts.state()
        self._paused(look, state.paused)
        if self._paused.over(look, PAUSED_S, "admission_paused") and (state.queued or state.reason == SANDBOX_FAILING):
            yield Found("admission_paused", f"reason: {state.reason}; {_wait(state.queued)}")

    def queue_standing(self, look: Look) -> Iterable[Found]:
        state = self._parts.state()
        self._standing(look, state.queued > 0 and not state.paused and self._parts.running() == 0)
        if self._standing.over(look, STANDING_S, "queue_standing"):
            yield Found("queue_standing", _wait(state.queued))

    def jobs_failing(self, _look: Look) -> Iterable[Found]:
        attempts, users = self._parts.faults()
        if users >= FAULTY_USERS:
            yield Found("jobs_failing", f"the last {attempts} programs, of {users} users")

    def uploads_full(self, look: Look) -> Iterable[Found]:
        held = self._uploads_full(look, self._parts.uploads.free <= 0)
        if self._uploads_full.over(look, UPLOADS_FULL_S, "uploads_full"):
            yield Found("uploads_full", f"all {self._parts.uploads.most} {_for(held)}")

    def sitting_sweep_died(self, _look: Look) -> Iterable[Found]:
        if not self._parts.sittings.is_alive():
            yield Found("sitting_sweep_died")

    def sitting_sweep_failing(self, look: Look) -> Iterable[Found]:
        held = self._sittings_fail(look, _fails(look, self._parts.sittings.failing()))
        if self._sittings_fail.over(look, FAILING_S, "sitting_sweep_failing"):
            yield Found("sitting_sweep_failing", _for(held))

    # --- E4's sweep and recovery ---

    def liveness_sweep_died(self, _look: Look) -> Iterable[Found]:
        if not self._parts.sweep.is_alive():
            yield Found("liveness_sweep_died")

    def sweep_failing(self, look: Look) -> Iterable[Found]:
        held = self._sweeps_fail(look, _fails(look, self._parts.sweep.failing()))
        if self._sweeps_fail.over(look, FAILING_S, "sweep_failing"):
            yield Found("sweep_failing", _for(held))

    def sweep_silent(self, look: Look) -> Iterable[Found]:
        looked_at = self._parts.sweep.last_look()
        silent = look.age(looked_at)
        if silent < SWEEP_SILENT_S and not look.still("sweep_silent", looked_at):
            return
        if _fails(look, self._parts.sweep.failing()):  # sweep_failing's; but nobody has been looked at yet
            look.goes_on("sweep_silent")
        else:
            yield Found("sweep_silent", _for(silent))

    def recovery_pass_failing(self, _look: Look) -> Iterable[Found]:
        failed = self._parts.recovery.failed_passes()
        if failed >= PASSES_FAILED:
            yield Found("recovery_pass_failing", f"{failed} times in a row")

    def recovery_pass_silent(self, look: Look) -> Iterable[Found]:
        """A pass waits its grace from the last stall on, so each stall gives it more time, but not for ever."""
        ran_at = self._parts.recovery.pass_ran_at()
        missing = look.age(ran_at)
        if (missing >= PASS_MISSING_S or min(missing, look.age(self._parts.sweep.calm_since())) >= PASS_SILENT_S
                or look.still("recovery_pass_silent", ran_at)):
            yield Found("recovery_pass_silent", _for(missing))

    def recover_stuck(self, look: Look) -> Iterable[Found]:
        longest = self._parts.recovery.longest_recover()
        if longest is not None and (look.age(longest[1]) >= RECOVER_STUCK_S
                                    or look.still("recover_stuck", longest[1], longest[0])):
            yield Found("recover_stuck", _for(look.age(longest[1])), job_id=longest[0])

    def recovery_closed(self, _look: Look) -> Iterable[Found]:
        if self._parts.recovery.closed:
            yield Found("recovery_closed")

    # --- the disk and the database ---

    def disk_low(self, _look: Look) -> Iterable[Found]:
        disk = self._parts.disk.value
        if disk is None:
            return
        percent, size = DISK_FINE if self._disk_low else DISK_LOW
        self._disk_low = disk.free * 100 < percent * disk.total and disk.free < size
        if self._disk_low:
            yield Found("disk_low", f"{disk.free / GIB:.1f} of {disk.total / GIB:.1f} GiB free")

    def disk_silent(self, look: Look) -> Iterable[Found]:
        silent = look.age(self._parts.disk.good_at)
        if silent >= DISK_SILENT_S or look.still("disk_silent", self._parts.disk.good_at):
            yield Found("disk_silent", _for(silent) + _because(self._parts.disk.error))

    def log_not_written(self, look: Look) -> Iterable[Found]:
        count, why = self._parts.unwritten()
        lost = self._unwritten(look, count)
        stuck = self._parts.not_rotated()
        if lost:
            yield Found("log_not_written", f"{lost} {'line' if lost == 1 else 'lines'}: {why}")
        elif stuck:
            yield Found("log_not_written", f"it cannot be rotated and grows on: {stuck}")

    def database_unreachable(self, look: Look) -> Iterable[Found]:
        silent = look.age(self._parts.database.good_at)
        if silent >= DATABASE_SILENT_S or look.still("database_unreachable", self._parts.database.good_at):
            yield Found("database_unreachable", _for(silent) + _because(self._parts.database.error))

    def database_refuses_writes(self, look: Look) -> Iterable[Found]:
        seen = self._parts.troubles()
        if self._refused_writes(look, seen.refused_writes):
            yield Found("database_refuses_writes", f"{_REFUSED.get(seen.sqlstate, 'an error')} ({seen.sqlstate})")

    def clocks_apart(self, look: Look) -> Iterable[Found]:
        """Only an answer that the next questions confirm counts: right after a wake-up one may be wrong, and with the
        database gone nothing would correct it."""
        database = self._parts.database
        ahead, good_at = database.value or 0.0, database.good_at
        fresh = database.error is None and (look.now - good_at < ANSWER_OLD_S or look.still("clocks_apart", good_at))
        if not fresh:
            self._apart.cannot_tell(look, "clocks_apart")
            return
        self._apart(look, abs(ahead) > CLOCKS_APART_S)
        if self._apart.over(look, CLOCKS_APART_FOR_S, "clocks_apart"):
            yield Found("clocks_apart", f"the database's is {abs(ahead):.1f} s {'ahead' if ahead > 0 else 'behind'}")

    def instance_lock_lost(self, _look: Look) -> Iterable[Found]:
        if self._parts.lock_lost():
            yield Found("instance_lock_lost")

    def after_commit_failed(self, look: Look) -> Iterable[Found]:
        """db.py only counts: raised there, the alert of a hook that failed to publish would go through the same hub."""
        seen = self._parts.troubles()
        if self._hooks(look, seen.failed_hooks):
            yield Found("after_commit_failed", seen.last_hook)

    # --- the event loop and the pages; the first one asks the loop, the others read its last answer ---

    def event_loop_stuck(self, look: Look) -> Iterable[Found]:
        waited = self._loop.ask(look)
        if waited >= LOOP_STUCK_S:
            yield Found("event_loop_stuck", _for(waited))

    def hub_ticker_silent(self, look: Look) -> Iterable[Found]:
        """Counted anew once a loop that was stuck runs again: the hub could not tick either."""
        seen = self._loop.seen
        if seen is None or seen.hub_ticked_at < self._loop.free_since:
            look.goes_on("hub_ticker_silent")
        if seen is None:
            return
        ticked_at = max(seen.hub_ticked_at, self._loop.free_since)
        silent = look.age(ticked_at)
        if silent >= TICK_SILENT_S or look.still("hub_ticker_silent", ticked_at):
            yield Found("hub_ticker_silent", _for(silent))

    def requests_waiting(self, look: Look) -> Iterable[Found]:
        seen = self._loop.seen
        if seen is None:
            self._threads_busy.cannot_tell(look, "requests_waiting")
            return
        held = self._threads_busy(look, seen.busy >= seen.places and seen.waiting > 0)
        if self._threads_busy.over(look, REQUESTS_WAITING_S, "requests_waiting"):
            yield Found("requests_waiting", f"all {seen.places} {_for(held)}; {_wait(seen.waiting, 'request')}")

    def requests_failing(self, look: Look) -> Iterable[Found]:
        seen = self._loop.seen
        if seen is None:
            look.goes_on("requests_failing")
            return
        failed, lately = self._failed(look, seen.failed), self._failed_lately(look, seen.failed)
        if failed >= REQUESTS_FAILED and lately:
            yield Found("requests_failing", f"{failed} in 10 minutes, the last at {seen.failed_at}")

    def connections_refused(self, look: Look) -> Iterable[Found]:
        """The address is the busiest one when a place was last taken or refused."""
        seen = self._loop.seen
        if seen is None:
            look.goes_on("connections_refused")
            return
        if seen.refused != self._refusals:
            self._refusals, self._busiest = seen.refused, seen.busiest
        refused = self._refused(look, seen.refused)
        if refused:
            address, most = self._busiest or (None, 0)
            yield Found("connections_refused", f"{refused} in the last minute; {most} open", address)


def checks_of(parts: Parts) -> list[tuple[str, Check]]:
    """Every check of the plan's table, by the name of its kind, but for those that the watchdog raises itself
    (server_stalled, clock_step, check_failing) and the hub's watchdog_silent. They keep what they saw: one set for one
    Watchdog."""
    checks = _Checks(parts)
    return [(name, getattr(checks, name)) for name in vars(_Checks) if not name.startswith("_")]


def _fails(look: Look, failing: Failing | None) -> bool:
    """Its last turn failed, or one did a moment ago: turns that fail now and then are not well."""
    return failing is not None and (failing.still or look.now - failing.at <= FAILED_LATELY_S)


def _recent_counts(look: Look, limit: float) -> bool:
    """Whether what E2's lock remembers of its last LOCK_RECENT_S may count. After a late look not yet: a hold or a wait
    that spans it is as long as the sleep. What is remembered later either began after it or passed limit since."""
    return look.now - look.since >= LOCK_RECENT_S + limit


def _for(seconds: float) -> str:
    return f"for {seconds:.0f} s" if seconds < 120 else f"for {seconds // 60:.0f} minutes"


def _wait(count: int, what: str = "job") -> str:
    return f"1 {what} waits" if count == 1 else f"{count} {what}s wait"


def _because(error: Exception | None) -> str:
    return "" if error is None else f": {_failure(error)}"
