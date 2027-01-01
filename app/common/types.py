"""Value types shared by the engines (plan 5.3). Integer units only: millicores and MiB (invariant 7).

SubmitRequest and SubmitResult follow the POST /api/jobs body and its 201 reply (context §12,
docs/decisions.md D-52); QueueEntry is a proposal (D-53).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, NamedTuple

Language = Literal["c", "cpp", "java", "py"]  # jobs.language (D-317)


@dataclass(frozen=True)
class Vector:
    """A resource vector in integer units."""
    cpu_millicores: int
    ram_mib: int
    vram_mib: int = 0


@dataclass(frozen=True)
class Snapshot:
    """Free capacity per resource (message 3)."""
    cpu_free: int
    ram_free: int
    gpu_free: dict[int, int]  # gpu_index -> free VRAM MiB

    def fits(self, v: Vector) -> bool:
        return (v.cpu_millicores <= self.cpu_free and v.ram_mib <= self.ram_free and
                (v.vram_mib == 0 or any(f >= v.vram_mib for f in self.gpu_free.values())))


@dataclass(frozen=True)
class Limits:
    """What E1 enforces (message 5)."""
    cpu_millicores: int
    ram_mib: int
    gpu_index: int | None
    time_limit_s: int


@dataclass(frozen=True)
class Committed:
    allocation_id: int
    gpu_index: int | None


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Released:
    allocation_id: int


@dataclass(frozen=True)
class AlreadyReleased:
    pass


@dataclass(frozen=True)
class User:
    user_id: str
    role: Literal["student", "faculty", "administrator"]


@dataclass(frozen=True)
class RunInput:
    """One input of a Run (PRODUCT_SPEC section 7, D-163): the spooled file part (D-90) and the sample number it
    claims, None for a custom input. E1 gives AC or WA only when it equals samples/<sample>.in byte for byte."""
    path: Path
    sample: int | None = None


@dataclass(frozen=True)
class SubmitRequest:
    """An authenticated job request (message 2) without its source, which travels as the path of the
    spooled upload (D-90). The four vector fields are None when not sent: code_eval, code_run and python_ml
    then get their profile, the benchmark types refuse (PRODUCT_SPEC section 12, D-165). source_name is the
    uploaded file's name; E2 uses only its extension and never stores it or puts it in a path, and "" means
    the name was not given (D-76). inputs are a Run's (code_run only, section 7), spooled like the source;
    ml_profile is python_ml's "cpu" or "gpu", None for the default. Neither the name nor the inputs appear
    in the repr, so neither reaches a log line.

    sitting_id names the student's sitting of an evaluation, None outside one (section 15). arrived is monotonic() of
    the server's clock when the request reached the server, None for when submit() begins: a sitting's Submit is judged
    by it (D-392)."""
    workload_type: str
    cpu_millicores: int | None = None
    ram_mib: int | None = None
    vram_mib: int | None = None
    time_limit_s: int | None = None
    problem_id: int | None = None
    sitting_id: int | None = None
    source_name: str = field(default="", kw_only=True, repr=False)  # repr=False: never in a log (D-76)
    inputs: tuple[RunInput, ...] = field(default=(), kw_only=True, repr=False)
    ml_profile: str | None = field(default=None, kw_only=True)
    arrived: float | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class SubmitResult:
    """The 201 reply of POST /api/jobs."""
    job_id: int
    state: str
    need_class: int


@dataclass(frozen=True)
class Sitting:
    """One student in one evaluation, as E2's calls answer it (PRODUCT_SPEC section 11; E2-8). It is open while ended_at is
    None and the deadline lies ahead of server_now, the database's clock at the answer, from which a page counts."""
    sitting_id: int
    lab_session_id: int
    kind: str  # "exam" or "practice"
    deadline: datetime
    ended_at: datetime | None
    server_now: datetime


@dataclass(frozen=True)
class Extended:
    """What a control that gives time did (PRODUCT_SPEC section 13; E2-8): the end of the evaluation now, and how many
    sittings go on with a new deadline, were opened again, and were left as they are because their student sits another
    lab evaluation by now."""
    closes_at: datetime
    extended: int
    reopened: int
    skipped: int


# How far back E2's lock remembers the longest hold and wait for admission_state() (C-1c, a proposal)
LOCK_RECENT_S: Final = 10.0
SANDBOX_FAILING: Final = "sandbox failing"  # the reason of a pause that E1's breaker asks for (D-216)


@dataclass(frozen=True)
class AdmissionState:
    """E2Port.admission_state() (PRODUCT_SPEC section 17): the admission event's fields (D-123) and how long
    E2's lock has been held (None while it is free) and since the last admission cycle ended (None before
    the first), in seconds of E2's clock, for the admin status and C-1's watchdog. held_recent_s and waited_recent_s are
    the longest that anyone held E2's lock and waited for it in the last LOCK_RECENT_S, what is going on included, so that
    nothing between two looks is missed; queued counts the queued jobs (C-1c)."""
    paused: bool
    reason: str | None
    policy: str
    in_doubt: int | None
    lock_held_s: float | None
    last_cycle_s: float | None
    held_recent_s: float = 0.0
    waited_recent_s: float = 0.0
    queued: int = 0


class Failing(NamedTuple):
    """What a loop says of its failed turns (C-1c): when one last failed, on the loop's clock, and whether none has
    succeeded since. A failure that comes and goes is so seen as well."""
    at: float
    still: bool


@dataclass(frozen=True)
class QueueEntry:
    """One queued job, in queue order (need_class, submitted_at, job_id)."""
    job_id: int
    user_id: str
    need_class: int
    submitted_at: datetime
    vector: Vector
