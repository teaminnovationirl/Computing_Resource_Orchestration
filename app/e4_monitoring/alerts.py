"""The alerts for staff (PRODUCT_SPEC section 20; slice C-1c, D-359): the list that every staff page shows, and the words
of each kind.

AlertBoard keeps the list in memory, from the server's start on. An alert whose kind can hold (Words.holds) stays
"holds" until an alert_over of the same kind and job ends it: it is then "over", with both times. Any other alert
"happened". The ones that hold are never pushed out; of the others the last OTHERS_KEPT of the last KEPT_S stay, at most
KIND_KEPT of a kind, and more counts the rest. The same alert again counts up in its entry. The hub sends the list as one
message (hub.py), and GET /api/admin/status carries it too.

The board has a lock of its own, a leaf held for a few dictionary steps, so an engine may raise an alert under its own
locks. It never raises for what an event holds, and a text from outside is cut at TEXT_MAX. The numbers are proposals.
"""
from __future__ import annotations

import itertools
import threading
from collections import OrderedDict
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from app.common.clock import Clock

HOLDING_SENT: Final = 64      # of those that hold, the server's own first
OTHERS_KEPT: Final = 32
KIND_KEPT: Final = 8          # of the others, so that one kind never fills the list
KEPT_S: Final = 24 * 3600.0
TEXT_MAX: Final = 300         # characters of a text from outside: a path, an error, an address
KIND_MAX: Final = 64
_HOUR_S: Final = 3600.0

State = Literal["holds", "over", "happened"]


@dataclass(frozen=True)
class Words:
    """What a page says of a kind: what happened, what to do, and whether it can hold (else it happened once)."""
    what: str
    do: str
    holds: bool = False


GENERAL: Final = Words("Something went wrong in the server.", "Keep server.log.")

_SWEEP: Final = Words("The server no longer notices when a running program dies.", "Restart the server program.", True)
_CLEANUP: Final = Words("Jobs that got stuck are no longer cleaned up.",
                        "Check the database first, then restart the server program.", True)

WORDS: Final[dict[str, Words]] = {
    # the watchdog's (app/watchdog.py)
    "admission_loop_died": Words(
        "Waiting jobs are not started any more: the part that starts them has stopped.",
        "Restart the server program. Waiting jobs are kept.", True),
    "admission_cycle_failed": Words(
        "Starting jobs keeps failing.",
        "If the database alert is here too, start the database. Otherwise restart the server program and keep "
        "server.log.", True),
    "admission_stalled": Words(
        "Waiting jobs are not being started.",
        "Wait a minute, then restart the server program. Waiting jobs are kept.", True),
    "e2_lock_held": Words(
        "One step of the queue took far too long.",
        "If this comes often, close other programs and check the disk and the database.", True),
    "submit_waiting": Words(
        "A Run, a Submit or another step had to wait for the queue.", "Nothing, once it is over.", True),
    "admission_in_doubt": Words(
        "A job got its place, but the server could not confirm it. No other job starts until then.",
        "Check the database. After 2 minutes restart the server program.", True),
    "admission_paused": Words(
        "Starting jobs is paused, and jobs wait.",
        'If the reason is "sandbox failing": start Docker, or free the disk if its alert is here too. Then press Resume.',
        True),
    "queue_standing": Words(
        "Jobs wait, none runs, and nothing is paused.", "Wait 4 minutes, then restart the server program.", True),
    "jobs_failing": Words(
        "Programs end by a fault of the server, not of the students.",
        "Check that Docker runs and that the disk is not full, then run a small program yourself. If it fails too, "
        "restart the server program.",
        True),
    "uploads_full": Words(
        "All places for sending programs are taken, so others cannot send theirs.",
        "It is usually over in seconds. If it holds, look for an alert that names an address.", True),
    "sitting_sweep_died": Words(
        "Evaluations are no longer looked after: a sitting whose time is up stays open, and hidden cases do not come out.",
        "Restart the server program. Nobody loses time: a Submit after the deadline is refused all the same.", True),
    "sitting_sweep_failing": Words(
        "Ending the sittings whose time is up keeps failing.",
        "If the database alert is here too, start the database. Otherwise restart the server program and keep "
        "server.log.", True),
    "liveness_sweep_died": _SWEEP,
    "sweep_silent": _SWEEP,
    "sweep_failing": Words(
        "The server cannot tell whether running programs are alive.",
        "Check the database first, then restart the server program.", True),
    "recovery_pass_failing": _CLEANUP,
    "recovery_pass_silent": _CLEANUP,
    "recovery_closed": _CLEANUP,
    "recover_stuck": Words(
        "A lost job is stuck on its way back to the queue and keeps its CPU and memory.",
        "Restart the server program.", True),
    "clock_step": Words(
        "The PC's clock jumped: somebody set it, or the PC slept.",
        "Check its date and time, and the deadlines if an evaluation runs."),
    "clocks_apart": Words(
        "The database's clock and the server's do not agree. Deadlines may be wrong.",
        "On a laptop restart Docker Desktop. Otherwise set the time sync.", True),
    "server_stalled": Words(
        "The server stood still: the PC slept or was overloaded.",
        "Keep the PC from sleeping. A program that ran may have ended with its time limit: then it has to be sent again."),
    "disk_low": Words("The disk with the server's files is almost full.", "Free some space.", True),
    "disk_silent": Words(
        "The disk with the server's files does not answer.", "Check the disk, then restart the PC.", True),
    "log_not_written": Words(
        "The server cannot write its log.",
        "Free some space, and close programs that have server.log open.", True),
    "database_unreachable": Words(
        "The database does not answer.", "Start it. Waiting jobs are kept. Programs that ran may run again.", True),
    "database_refuses_writes": Words(
        "The database cannot save anything: its disk is full, it only reads, or its files are damaged.",
        "Free space on its disk (on a laptop Docker Desktop's) and restart it. If the files are damaged, stop the "
        "server program.", True),
    "instance_lock_lost": Words(
        "Another server program uses the same database.", "Stop one of the two now.", True),
    "event_loop_stuck": Words("No page got an answer.", "If it holds, restart the server program.", True),
    "hub_ticker_silent": Words(
        "Live pages are no longer checked.", "Restart the server program when no evaluation runs.", True),
    "requests_waiting": Words(
        "Pages are slow: every place for requests is taken.",
        "Wait a minute, then look for an alert that names an address.", True),
    "requests_failing": Words(
        "Pages got internal errors.",
        "If the database alert is here too, start with that. Otherwise keep server.log.", True),
    "connections_refused": Words(
        "There is no place left for new connections.", "Look at the PC with the address below.", True),
    "requests_refused": Words(
        "Too many requests came at once, and some were turned away.", "Look at the PC with the address below.", True),
    "check_failing": Words(
        "One of the server's own checks does not work.", "Keep server.log and restart the server program.", True),
    "after_commit_failed": Words(
        "A step after a saved change failed. A job may start late, or a page may show old data.",
        "Load the page again. A job that did not start is put right within about 4 minutes."),
    # the hub's
    "watchdog_silent": Words(
        "The server's own checks have stopped. New problems may not show here, and those shown may be over.",
        "Restart the server program.", True),
    # E2's
    "submit_commit_unknown": Words(
        "A Run or a Submit may or may not have been accepted.", "Look at the job list before it is sent again."),
    "queue_resync": Words(
        "Jobs were missing from the queue and are back.", "Nothing. If this comes often, keep server.log."),
    "evaluation_downtime": Words(
        "The server was gone during an evaluation, so its students lost time.",
        "Give the time back on the evaluation's page. Its hidden cases stay hidden until then."),
    "evaluation_ended_now": Words(
        "A teacher ended an evaluation with End now.",
        "If it was a mistake, undo it on the evaluation's page before its hidden cases come out."),
    "evaluation_extended": Words(
        "An evaluation got over 30 minutes more.",
        "If it was a mistake, extend it by a negative time on its page."),
    # the start's
    "server_restarted": Words(
        "The server program started again and found jobs that were cut off.",
        "Jobs that had not ended start again by themselves, up to 2 times. If the line below names a broken rule, keep "
        "server.log."),
    "restart_during_evaluation": Words(
        "The server program restarted while a lab session was open.", "Ask whether students lost time."),
    # E1's
    "sandbox_failing": Words(
        "3 programs in a row could not start, so starting jobs is paused.",
        "The line below says why: start Docker, build the missing image or free the disk. Then press Resume."),
    "admission_pause_failed": Words(
        "Programs cannot start, and the pause failed too.",
        "The line below says why. Put that right, then restart the server program."),
    "dispatch_failed": Words("A job could not start and was cancelled.", "It has to be sent again."),
    "supervisor_failed": Words(
        "The server lost hold of a running job.",
        "Look at the job's page in a minute. If it failed, it has to be sent again."),
    "attempt_end_refused": Words("Another part of the server had already ended this job.", "Nothing."),
    "attempt_left_for_recovery": Words(
        "A job's end could not be saved.",
        "Check the database. The job is settled later, at the latest at the next start."),
    "attempt_given_back": Words(
        "A job's end could not be saved.", "Check the database. The job runs again by itself, up to 2 times."),
    "release_failed": Words(
        "A job has ended, but its CPU and memory are still booked.",
        "Nothing: they are freed by themselves within about 4 minutes."),
    "job_files_refused": Words(
        "The files of a job or of its problem are broken.", "Check the problem's test files."),
    "sandbox_not_removed": Words(
        "A container of an old job was left behind.", "Nothing: it is removed at the next start."),
    # E1's and Recovery's, ended by Recovery
    "stop_not_confirmed": Words(
        "The server could not make sure that a job's program has stopped.",
        "Check Docker. The server tries again by itself, the first time within about 4 minutes.", True),
    "recover_failing": Words(
        "A lost job cannot be put back in the queue.", "Check the database, then restart the server program.", True),
    "allocation_leak": Words(
        "A job has ended, but its CPU and memory are still booked.",
        "Nothing: the server frees them. After 5 minutes restart the server program.", True),
    "job_stuck": Words(
        "A job got stuck.",
        "Nothing: the server settles it. After 5 minutes restart the server program.", True),
    "workers_lost": Words(
        "Several running programs lost contact at once.",
        "The PC may be overloaded. The jobs run again by themselves, up to 2 times."),
    "login_failures": Words("Many wrong passwords came from one address.", "Look at who sits there."),
}


@dataclass
class _Entry:
    """One line of the list. since and until are wall times; last is the steady time it was raised or ended last."""
    id: int
    kind: str
    job_id: int | None
    address: str | None
    detail: str | None
    state: State
    since: float
    until: float | None  # when it was over, or happened last; None while it holds
    last: float
    times: int = 1

    def shown(self) -> dict[str, object]:
        words = WORDS.get(self.kind, GENERAL)
        return {"id": self.id, "kind": self.kind, "state": self.state, "since": _stamp(self.since),
                "until": None if self.until is None else _stamp(self.until), "times": self.times,
                "job_id": self.job_id, "address": self.address, "detail": self.detail, "what": words.what,
                "do": words.do}


class AlertBoard:
    """The list, one per process; every method may be called from any thread. Its memory is bounded: one entry a
    watchdog's check, at most four a job that holds an allocation, one a job that Recovery keeps because it cannot be put back
    in the queue, OTHERS_KEPT others and a count an hour."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()  # a leaf: held for dictionary steps only
        self._ids = itertools.count(1)
        self._started_at = clock.time()
        self._rev = 0
        self._holding: OrderedDict[tuple[str, int | None], _Entry] = OrderedDict()  # oldest first
        self._others: OrderedDict[Hashable, _Entry] = OrderedDict()                 # the longest quiet first
        self._left_out: dict[int, int] = {}  # steady hour -> others pushed out in it, for more

    @property
    def rev(self) -> int:
        """The list's number, one more with every change."""
        return self._rev

    def add(self, event: Mapping[str, Any]) -> bool:
        """An alert, or the end of one that holds (alert_over); True when the list changed."""
        given = event.get("kind")
        kind = given[:KIND_MAX] if isinstance(given, str) else "unknown"
        job = event.get("job_id")
        job_id = job if type(job) is int else None
        ends = event.get("type") == "alert_over"
        with self._lock:
            now, at = self._clock.monotonic(), self._clock.time()
            if ends:
                entry = self._holding.pop((kind, job_id), None)
                if entry is None:
                    return False
                entry.state, entry.until, entry.last = "over", max(at, entry.since), now  # a clock set back
                self._keep(("over", entry.id), entry)
            else:
                address, detail = _text(event.get("address")), _text(event.get("detail"))
                holds = WORDS.get(kind, GENERAL).holds
                key: Hashable = (kind, job_id) if holds else (kind, job_id, address, detail)
                entry = self._holding.get((kind, job_id)) if holds else self._others.get(key)
                if entry is None:
                    entry = _Entry(next(self._ids), kind, job_id, address, detail, "holds" if holds else "happened",
                                   at, None if holds else at, now)
                    if holds:
                        self._holding[kind, job_id] = entry
                    else:
                        self._keep(key, entry)
                else:
                    entry.times += 1
                    entry.address, entry.detail, entry.last = address, detail, now
                    if not holds:
                        entry.until = max(at, entry.since)
                        self._others.move_to_end(key)
            self._rev += 1
            return True

    def snapshot(self) -> dict[str, Any]:
        """The whole list as the pages get it: those that hold first, the server's own before the jobs', the oldest
        first; then the others, the newest first. more counts those not in it."""
        with self._lock:
            self._forget(self._clock.monotonic())
            holding = sorted(self._holding.values(), key=lambda entry: entry.job_id is not None)
            sent = [*holding[:HOLDING_SENT], *reversed(self._others.values())]
            return {"type": "alerts", "at": _stamp(self._clock.time()), "rev": self._rev,
                    "started_at": _stamp(self._started_at), "alerts": [entry.shown() for entry in sent],
                    "more": max(0, len(holding) - HOLDING_SENT) + sum(self._left_out.values())}

    def _keep(self, key: Hashable, entry: _Entry) -> None:
        """Under the lock: one more of the others, the newest; the oldest of its kind goes past KIND_KEPT, the oldest of
        all past OTHERS_KEPT."""
        self._others[key] = entry
        of_kind = [old for old, kept in self._others.items() if kept.kind == entry.kind]
        if len(of_kind) > KIND_KEPT:
            self._leave_out(of_kind[0], entry.last)
        if len(self._others) > OTHERS_KEPT:
            self._leave_out(next(iter(self._others)), entry.last)

    def _leave_out(self, key: Hashable, now: float) -> None:
        del self._others[key]
        hour = int(now // _HOUR_S)
        self._left_out[hour] = self._left_out.get(hour, 0) + 1
        self._forget(now)

    def _forget(self, now: float) -> None:
        """Under the lock: what is older than KEPT_S leaves, the counts of left out ones by the hour. A change of its
        own, so that a page never keeps an older list under the same number."""
        old = [key for key, entry in self._others.items() if now - entry.last >= KEPT_S]
        hours = [hour for hour in self._left_out if (hour + 1) * _HOUR_S <= now - KEPT_S]
        for key in old:
            del self._others[key]
        for hour in hours:
            del self._left_out[hour]
        if old or hours:
            self._rev += 1


def _text(value: object) -> str | None:
    return value[:TEXT_MAX] if isinstance(value, str) else None


def _stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()
