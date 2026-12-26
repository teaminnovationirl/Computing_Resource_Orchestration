"""The watchdog (PRODUCT_SPEC section 20; slice C-1c, docs/plans/C-1c.md): one thread that looks once a second whether the
server still does its work, and tells staff when it does not.

It imports no engine. A check is a function that gets a Look and gives what it found wrong; app/main.py hands over the
checks and what they read. A look reads memory only: what may hang, the disk and the database, is asked by a Probe on a
thread of its own, and a check reads how old the last good answer is. So nothing that the watchdog looks at can stop it.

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
from dataclasses import dataclass
from typing import Any, Final, Generic, NamedTuple, TypeVar

from app.common.clock import Clock, RealClock
from app.common.logging import log

T = TypeVar("T")

LOOK_EVERY_S: Final = 1.0
REPEAT_S: Final = 60.0
CLEAR_S: Final = 10.0
LATE_S: Final = 5.0           # a look this much later than due: the process stood still
CLOCK_STEP_S: Final = 2.0     # the wall clock against the steady one, from one look to the next
CHECK_FAILING_S: Final = 60.0
PROBE_EVERY_S: Final = 10.0
_REAL: Final = RealClock()    # stop() is bounded in real time, whatever clock the looks run on


class Found(NamedTuple):
    """What a check found: the alert's kind, the numbers behind it, and the address or the job it is about."""
    kind: str
    detail: str = ""
    address: str | None = None
    job_id: int | None = None


@dataclass(frozen=True)
class Look:
    """One look: when it began, and since when ages count (the watchdog's start or the last late look)."""
    now: float
    since: float

    def age(self, at: float | None) -> float:
        """Seconds since at, or since ages count when that is later or at is None (it has not happened yet)."""
        return self.now - (self.since if at is None else max(self.since, at))


Check = Callable[[Look], Iterable[Found]]


class Held:
    """How long something has been true at every look."""

    def __init__(self) -> None:
        self._since: float | None = None

    def __call__(self, look: Look, true: bool) -> float:
        """Seconds since it became true; 0 while it is not."""
        if not true:
            self._since = None
            return 0.0
        if self._since is None:
            self._since = look.now
        return look.age(self._since)


class Rise:
    """How much a count grew in the last window_s; what it stood at when the first look came does not count."""

    def __init__(self, window_s: float) -> None:
        self._window_s = window_s
        self._last: int | None = None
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


@dataclass
class _Failing:
    since: float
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
        look = Look(now, self._since)
        lines: list[Callable[[], None]] = []  # what the log gets, once every alert is out
        for name, check in self._checks:
            try:
                found += [(name, one) for one in check(look)]
            except Exception as exc:  # noqa: BLE001 (the others go on; logged when it starts or changes, then an alert)
                self._raised(name, now, exc, lines)
            else:
                self._failing.pop(name, None)
        broken = [f"{name}: {one.failure}" for name, one in self._failing.items()
                  if look.age(one.since) >= CHECK_FAILING_S]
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
            self._since = now
            return [("watchdog", Found("server_stalled", f"it stood still for {late:.0f} s"))]
        if abs(stepped) > CLOCK_STEP_S:
            return [("watchdog", Found("clock_step", f"by {stepped:+.1f} s"))]
        return []

    def _raised(self, name: str, now: float, exc: Exception, lines: list[Callable[[], None]]) -> None:
        """A check that raised says nothing about its alerts: those that hold go on holding."""
        failure = _failure(exc)
        failing = self._failing.setdefault(name, _Failing(now, ""))
        if failing.failure != failure:
            failing.failure = failure
            stack = "".join(traceback.format_exception(exc))
            lines.append(lambda: log.error("watchdog_check_failed", check=name, error=failure, traceback=stack))
        for alert in self._alerts.values():
            if alert.check == name:
                alert.seen = now

    def _tell(self, look: Look, found: list[tuple[str, Found]], lines: list[Callable[[], None]]) -> None:
        """The alerts that begin, those that hold for another REPEAT_S, and the ends."""
        now = look.now
        for name, one in found:
            key = (one.kind, one.job_id)
            alert = self._alerts.get(key)
            if alert is None:
                alert = self._alerts[key] = _Alert(name, now, now, now)
            else:
                alert.seen = now
                if now - alert.sent < REPEAT_S:
                    continue
                alert.sent = now
            self._send({"type": "alert", "kind": one.kind, "detail": one.detail or None, "address": one.address,
                        "job_id": one.job_id}, lines)
            lines.append(_line_of(one, now - alert.first))
        for (kind, job_id), alert in list(self._alerts.items()):
            if look.age(alert.seen) < CLEAR_S:
                continue
            del self._alerts[kind, job_id]
            self._send({"type": "alert_over", "kind": kind, "job_id": job_id}, lines)
            lines.append(_cleared(kind, job_id, alert.seen - alert.first))

    def _send(self, event: dict[str, Any], lines: list[Callable[[], None]]) -> None:
        try:
            self._publish(event)
        except Exception as exc:  # noqa: BLE001 (logged; not tried again before the alert's next REPEAT_S)
            failure, stack = _failure(exc), "".join(traceback.format_exception(exc))
            lines.append(lambda: log.error("alert_failed", type=event["type"], kind=event["kind"], error=failure,
                                           traceback=stack))


def _line_of(one: Found, held_s: float) -> Callable[[], None]:
    return lambda: log.error("watchdog_alert", kind=one.kind, detail=one.detail, address=one.address,
                             job_id=one.job_id, held_s=round(held_s, 1))


def _cleared(kind: str, job_id: int | None, held_s: float) -> Callable[[], None]:
    return lambda: log.info("watchdog_cleared", kind=kind, job_id=job_id, held_s=round(held_s, 1))


def _failure(exc: Exception) -> str:
    """A failure as its line and its alert name it, and by which a changed one is told from the same one again."""
    text = str(exc).strip().splitlines()
    return f"{type(exc).__qualname__}: {text[0]}" if text else type(exc).__qualname__
