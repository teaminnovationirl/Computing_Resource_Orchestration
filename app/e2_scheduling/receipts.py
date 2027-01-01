"""E2's receipts (slice E2-8, D-209 and R3 of D-392): what a sitting's Submit that the server turned away leaves behind, so
that the same file sent again counts as of its first arrival, whatever the clock says by then.

They live in memory alone: the database may be what failed. One lasts KEPT_S from the last refusal, and behind another
Submit of the student KEPT_S from that one's end, which the caller reads; none is older than KEPT_AT_MOST_S. A student has
OF_ONE_STUDENT at most and pushes out only their own, so nobody can take another's place, by made-up sittings either: a
receipt may be made while nobody can say whose a sitting is.
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NamedTuple

from app.common.clock import Clock

KEPT_S: Final = 120.0
KEPT_AT_MOST_S: Final = 900.0
OF_ONE_STUDENT: Final = 20
IN_ALL: Final = 5000


class Sent(NamedTuple):
    """What has to be the same for a Submit to be the same one."""
    user_id: str
    sitting_id: int
    problem_id: int
    digest: bytes  # of the file


@dataclass(frozen=True, slots=True)
class _Receipt:
    arrived: float  # the first arrival
    noted: float  # the last refusal
    behind: int | None  # the active Submit that refused it, None after a 503, a database error or the disk's


def digest_of(source: Path, most_bytes: int) -> bytes | None:
    """The SHA-256 of an upload, None for one that is longer than a Submit may be: it is refused, and not read here."""
    return hashlib.sha256(source.read_bytes()).digest() if source.stat().st_size <= most_bytes else None


class Receipts:
    """Every moment is monotonic() of clock. The lock is a leaf: nothing is called and nobody waited for while it is held."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._kept: dict[str, dict[Sent, _Receipt]] = {}  # by student, the longest untouched first; no empty ones

    def __len__(self) -> int:
        with self._lock:
            return self._count()

    def note(self, sent: Sent, arrived: float, behind: int | None = None) -> bool:
        """A Submit was turned away, behind the active job of that number if one is given. A receipt that is there keeps its
        arrival. False when none could be kept: IN_ALL are held, and none of them is this student's."""
        now = self._clock.monotonic()
        with self._lock:
            earlier = self._kept.get(sent.user_id, {}).get(sent)
            if earlier is not None:
                if _current(earlier, now):
                    arrived = min(arrived, earlier.arrived)
                self._drop(sent)
            if self._count() >= IN_ALL:
                self._drop_old(now)
            own = self._kept.get(sent.user_id, {})
            if own and (len(own) >= OF_ONE_STUDENT or self._count() >= IN_ALL):
                self._drop(next(iter(own)))
            if self._count() >= IN_ALL:
                return False
            self._kept.setdefault(sent.user_id, {})[sent] = _Receipt(arrived, now, behind)
            return True

    def first_arrival(self, sent: Sent, arrived: float, ended_ago: Callable[[int], float | None]) -> float:
        """When a Submit that arrives at arrived counts as having arrived: at its receipt's moment, if it has one. ended_ago
        is asked only for a receipt behind a job: the seconds since that job ended, None while it is active."""
        with self._lock:
            receipt = self._kept.get(sent.user_id, {}).get(sent)
        if receipt is None or not _current(receipt, self._clock.monotonic()):
            return arrived
        if receipt.behind is not None:
            ago = ended_ago(receipt.behind)
            if ago is not None and ago > KEPT_S:
                return arrived
        return min(arrived, receipt.arrived)

    def used(self, sent: Sent) -> None:
        """The Submit is a job now: it counts once."""
        with self._lock:
            self._drop(sent)

    def drop_old(self) -> None:
        with self._lock:
            self._drop_old(self._clock.monotonic())

    def _count(self) -> int:
        return sum(map(len, self._kept.values()))

    def _drop(self, sent: Sent) -> None:
        own = self._kept.get(sent.user_id, {})
        own.pop(sent, None)
        if not own:
            self._kept.pop(sent.user_id, None)

    def _drop_old(self, now: float) -> None:
        for sent in [sent for own in self._kept.values() for sent, receipt in own.items() if not _current(receipt, now)]:
            self._drop(sent)


def _current(receipt: _Receipt, now: float) -> bool:
    """Whether the clock alone leaves it standing. The end of the job that one stands behind is the caller's to read."""
    return (now - receipt.arrived <= KEPT_AT_MOST_S
            and (receipt.behind is not None or now - receipt.noted <= KEPT_S))
