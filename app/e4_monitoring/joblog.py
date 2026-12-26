"""The job log (slice C-3; D-316, D-320, D-324 to D-326): the one read behind GET /api/jobs and its CSV export.

read_jobs() is one statement: a scope, then one fixed condition per filter given, each value bound. The scope is the
caller's own jobs unless the caller is staff and asked for everyone's, and filters are only added to it with AND, so
none can widen it. JobFilter and JobPage are the query strings: a parameter they do not know, and a value they cannot
read, is a 400 that names it, since a mistyped filter must never give a wider list. A job's outcome is how it last ended
(completed, failed or cancelled), because every job that ran is stored as released in the end.

export() writes the same jobs as a CSV file for a spreadsheet: every text goes through cell(), so none starts a formula.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from typing import Annotated, Final, Literal

from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field
from pydantic_core import PydanticCustomError

from app.common.db import Tx, tx
from app.common.errors import ApiError
from app.common.types import Language, User
from app.e4_monitoring.auth import STAFF, USER_ID, canonical

MAX_ID: Final = 2**63 - 1            # bigint: a larger id is a 400, never a database error
_DIGITS: Final = re.compile(r"[0-9]{1,19}")  # MAX_ID's length
_DATED: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]")
Shown = Literal["queued", "running", "completed", "failed", "cancelled"]
EXPORT_MAX: Final = 10_000           # jobs in one file: one more is refused, never cut (D-323)
TOO_MANY: Final = f"more than {EXPORT_MAX:,} jobs match: narrow the filters"
# The words of the pages (web/js/words.js; a test compares the two); a benchmark type is its own name
KINDS: Final = {"code_run": "Run", "code_eval": "Submit", "python_ml": "Python ML"}
LANGUAGES: Final[dict[Language, str]] = {"c": "C", "cpp": "C++", "java": "Java", "py": "Python"}
# Control characters and the two Unicode line breaks: a space each, so a text keeps its one line
_BREAKS: Final = dict.fromkeys([*range(32), *range(127, 160), 0x2028, 0x2029], " ")
# What a spreadsheet reads as a formula, full-width and small forms too, at the start of a text or after a semicolon, which starts
# a cell where the list separator is one. Spaces, quotes and characters that show nothing do not hide it. Possessive,
# so the text is read once.
_HIDDEN: Final = ("\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
                  "\u2800\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
                  "\U000e0000-\U000e0fff")
_SIGNS: Final = "=+\\-@\uff1d\uff0b\uff0d\uff20\ufe66\ufe62\ufe63\ufe6b"
_FORMULA: Final = re.compile(f"(^|;)([\\s\"{_HIDDEN}]*+)([{_SIGNS}])")


def _user_id(value: str) -> str:
    """As the server counts it (canonical()), so every spelling finds the one account's jobs."""
    typed = canonical(value)
    if USER_ID.fullmatch(typed) is None:
        raise PydanticCustomError("user_id", "must be 3 to 32 letters, digits, dots, hyphens or underscores")
    return typed


def _digits(value: object) -> object:
    """A number in a query string is digits alone: 1_2, +12 and 12.0 would be read as another number than was typed."""
    if isinstance(value, str) and _DIGITS.fullmatch(value) is None:
        raise PydanticCustomError("id", "must be a whole number, in digits")
    return value


def _dated(value: object) -> object:
    """A time in a query string starts with its date: digits alone would be read as seconds since 1970, and a mistyped
    since=20261211 would then match every job."""
    if isinstance(value, str) and _DATED.match(value) is None:
        raise PydanticCustomError("time", "must be a date and a time with its zone, as 2026-12-11T00:00:00Z")
    return value


def _utc(value: datetime) -> datetime:
    """In UTC: PostgreSQL refuses zones that Python takes (+23:59), and a time no year 1 to 9999 holds is no time."""
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise PydanticCustomError("time", "is not a time") from None


Id = Annotated[int, BeforeValidator(_digits), Field(ge=1, le=MAX_ID)]
When = Annotated[AwareDatetime, BeforeValidator(_dated), AfterValidator(_utc)]


class JobFilter(BaseModel):
    """The filters of the list and of the export: each one given is a condition every job shown meets."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    user_id: Annotated[str, AfterValidator(_user_id)] | None = None
    language: Language | None = None
    problem_id: Id | None = None
    state: Shown | None = None
    since: When | None = None   # included
    until: When | None = None   # not included


class JobPage(JobFilter):
    """GET /api/jobs: whose jobs, and the page before a job_id."""
    owner: Literal["me", "all"] = "me"
    before: Id = MAX_ID


# The last ending of a job that has ended, and the latest attempt of a job that has started: a job that waits again after
# a lost worker shows neither the lost attempt nor its failure, and one cancelled while it waited (from queued) no
# attempt. The columns are schemas.job_summary()'s.
_JOBS: Final = sql.SQL(
    "SELECT j.job_id, j.user_id, u.name, j.type_code, j.language, j.problem_id, p.title, j.state, e.to_state, j.need_class, "
    "j.submitted_at, a.started_at, e.at, j.cpu_millicores, j.ram_mib, j.vram_mib, a.peak_ram_mib, "
    "a.end_reason, a.verdict "
    "FROM jobs j LEFT JOIN users u ON u.user_id = j.user_id LEFT JOIN problems p ON p.problem_id = j.problem_id "
    "LEFT JOIN LATERAL (SELECT h.from_state, h.to_state, h.at FROM job_state_history h WHERE h.job_id = j.job_id "
    "AND h.to_state IN ('completed', 'failed', 'cancelled') ORDER BY h.event_id DESC LIMIT 1) e "
    "ON j.state IN ('completed', 'failed', 'cancelled', 'released') "
    "LEFT JOIN LATERAL (SELECT x.started_at, x.peak_ram_mib, x.end_reason, x.verdict FROM attempts x "
    "WHERE x.job_id = j.job_id ORDER BY x.attempt_no DESC LIMIT 1) a ON j.state NOT IN ('queued', 'admitted', 'allocated') "
    "AND e.from_state IS DISTINCT FROM 'queued' "
    "WHERE {} ORDER BY j.job_id DESC LIMIT %s")
# Failed and cancelled jobs are few among many, so those two also name the state on its own: history_ended_idx then
# finds the jobs that ever ended so, and e that it was their last ending (D-337).
_STATE: Final[dict[Shown, sql.SQL]] = {
    "queued": sql.SQL("j.state IN ('queued', 'admitted')"),
    "running": sql.SQL("j.state IN ('allocated', 'running')"),
    "completed": sql.SQL("e.to_state = 'completed'"),
    "failed": sql.SQL("e.to_state = 'failed' AND EXISTS (SELECT 1 FROM job_state_history f "
                      "WHERE f.job_id = j.job_id AND f.to_state = 'failed')"),
    "cancelled": sql.SQL("e.to_state = 'cancelled' AND EXISTS (SELECT 1 FROM job_state_history f "
                         "WHERE f.job_id = j.job_id AND f.to_state = 'cancelled')"),
}


# One lookup before the scan, so jobs_user_idx still serves the filter; an unknown ID is NULL and matches no job
_WHOSE: Final = sql.SQL('j.user_id = (SELECT user_id FROM users WHERE upper(user_id COLLATE "C") = %s)')


def _scope(user: User, everyone: bool) -> tuple[sql.SQL, list[object]]:
    """The first condition of every list and export (D-325): staff who ask for every job get no condition; anyone else,
    a role unknown here included, gets their own jobs."""
    if everyone and user.role in STAFF:
        return sql.SQL("true"), []
    return sql.SQL("j.user_id = %s"), [user.user_id]


def read_jobs(t: Tx, user: User, everyone: bool, want: JobFilter, before: int, limit: int) -> list[TupleRow]:
    """At most limit jobs with a job_id below before that user may see and want matches, newest first."""
    scope, values = _scope(user, everyone)
    where: list[sql.SQL] = [scope, sql.SQL("j.job_id < %s")]
    values.append(before)
    given: list[tuple[sql.SQL, object]] = [
        (_WHOSE, want.user_id), (sql.SQL("j.language = %s"), want.language),
        (sql.SQL("j.problem_id = %s"), want.problem_id), (sql.SQL("j.submitted_at >= %s"), want.since),
        (sql.SQL("j.submitted_at < %s"), want.until)]
    for condition, value in given:
        if value is not None:
            where.append(condition)
            values.append(value)
    if want.state is not None:
        where.append(_STATE[want.state])
    return t.execute(_JOBS.format(sql.SQL(" AND ").join(where)), [*values, limit]).fetchall()


@dataclass(frozen=True)
class Exported:
    """An export's file, and how many jobs it holds."""
    data: bytes
    rows: int


def cell(text: str) -> str:
    """text as a cell of the export (D-326): control characters become spaces, and a ' goes before a sign that would
    start a formula. Quoting is the writer's."""
    return _FORMULA.sub(r"\1\2'\3", text.translate(_BREAKS))


def server_zone() -> timezone:
    """The server's offset from UTC now: one for the whole file, which its headers name."""
    offset = datetime.now(UTC).astimezone().utcoffset()
    return UTC if offset is None else timezone(offset)


def export(user: User, want: JobFilter, zone: timezone) -> Exported:
    """The jobs that user may see and want matches, newest first, as a CSV file (RFC 4180, UTF-8 with a byte order mark,
    so Excel reads every script), built whole: an error is never a short file. ApiError(400) for more than EXPORT_MAX.
    The scope is read_jobs()'s, so a caller who is no staff gets only their own jobs whatever the route lets through."""
    with tx("E4") as t:
        rows = read_jobs(t, user, True, want, MAX_ID, EXPORT_MAX + 1)
    if len(rows) > EXPORT_MAX:
        raise ApiError(400, TOO_MANY)
    named = f"UTC{datetime(2000, 1, 1, tzinfo=zone).isoformat()[-6:]}"

    def text(value: str | None) -> str:
        return "" if value is None else cell(value)

    def when(at: datetime | None) -> str:
        return "" if at is None else at.astimezone(zone).replace(tzinfo=None).isoformat(" ", "seconds")

    file = io.StringIO(newline="")
    writer = csv.writer(file, lineterminator="\r\n")
    writer.writerow(["job", "student", "name", "kind", "language", "problem", "problem_title", "state", "verdict",
                     f"submitted ({named})", f"started ({named})", f"ended ({named})", "cpu_millicores", "ram_mib",
                     "vram_mib", "peak_ram_mib"])
    for (job_id, user_id, name, type_code, language, problem_id, title, state, outcome, _, submitted_at, started_at,
         ended_at, cpu, ram, vram, peak, _, verdict) in rows:
        writer.writerow([job_id, text(user_id), text(name), text(KINDS.get(type_code, type_code)),
                         text(LANGUAGES[language]), problem_id, text(title), text(_shown(state, outcome)), text(verdict),
                         when(submitted_at), when(started_at), when(ended_at), cpu, ram, vram, peak])
    return Exported(file.getvalue().encode("utf-8-sig"), len(rows))


def _shown(state: str, outcome: str | None) -> str:
    """The state as the log and its filters name it (D-320)."""
    if outcome is not None:
        return outcome
    return {"admitted": "queued", "allocated": "running"}.get(state, state)
