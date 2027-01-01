"""Add an evaluation from a file, all of it or nothing, and publish it (slice E2-8, D-393).

    python -m scripts.add_evaluation FILE --owner FAC001            a draft, which no student sees
    python -m scripts.add_evaluation --publish 9 --owner FAC001     the students may join from its start on

(from the repository root, with the server's settings). The file, here of a lab exam:

    kind = "exam"                              or "practice"
    title = "DSA lab test 1"                   1 to 200 characters
    opens_at = 2027-01-15T10:00:00+05:30       with the offset from UTC; an exam lasts at most 6 hours. A practice
    closes_at = 2027-01-15T12:00:00+05:30      evaluation may leave both out: it is then open from now on
    languages = ["c", "cpp", "java", "py"]
    classes = [3, 4]                           its teacher's, by number, at most 10: only their students may join.
                                               Without classes an exam says open_to_all = true
    problems = [{id = 12, points = 100}, {id = 14, points = 50}]      in the order the students see, at most 20; an exam
                                               takes its teacher's private ones, a practice one the bank's too
    scoring = "partial"                        optional: partial (the default) or all_or_nothing
    duration_s = 3600                          of a practice evaluation only, for each student from their start
    ip_range = "10.1.0.0/16"                   optional, of an exam: only from the computers of this network
    results_held = true                        optional, of an exam: the scores wait until its teacher shows them

It belongs to the faculty member --owner names. Look over what is printed, then publish it: a published one cannot be changed
any more but for its window, while nobody has sat it. The server may be running, and DATABASE_URL must be the server's.

Exit 0 when done; 1 when the database refuses or cannot be reached; 2 for a bad argument, setting or file. Nothing is added or
published unless the exit is 0, except when the message says that nobody can know. DATABASE_URL is never printed (D-137).
"""
from __future__ import annotations

import argparse
import sys
import tomllib
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.common.db import close_pool, init_pool, tx
from app.common.errors import ApiError
from app.config import Config
from app.e2_scheduling.evaluations import NewEvaluation, create, publish

FILE_MAX: Final = 64 * 1024
ID_MAX: Final = 2**63 - 1  # PostgreSQL's BIGINT
REQUIRED: Final = ("kind", "title", "languages", "problems")
KEYS: Final = (*REQUIRED, "opens_at", "closes_at", "classes", "open_to_all", "scoring", "duration_s", "ip_range", "results_held")
PROBLEMS: Final = "must be a list with a number and points for each: problems = [{id = 12, points = 100}]"
_SUMMARY: Final = (
    "SELECT s.title, s.kind, s.opens_at, s.closes_at, s.duration_s, s.roster_only, s.closes_at <= clock_timestamp(), "
    "ARRAY(SELECT c.name || ' (' || n.students || CASE n.students WHEN 1 THEN ' student)' ELSE ' students)' END "
    "FROM evaluation_classes e JOIN classes c USING (class_id) CROSS JOIN LATERAL "
    "(SELECT count(*) AS students FROM class_members m WHERE m.class_id = c.class_id) n "
    "WHERE e.lab_session_id = s.lab_session_id ORDER BY c.class_id), "
    "ARRAY(SELECT e.position || '. ' || p.title || ' (problem ' || p.problem_id || '), ' || e.points || "
    "CASE e.points WHEN 1 THEN ' point' ELSE ' points' END FROM evaluation_problems e JOIN problems p USING (problem_id) "
    "WHERE e.lab_session_id = s.lab_session_id ORDER BY e.position) FROM lab_sessions s WHERE s.lab_session_id = %s")


class FileError(Exception):
    """What is wrong in the file, in the teacher's words."""


def read_evaluation(path: Path) -> NewEvaluation:
    """The file's settings with their types; what they may say, create() checks. Its size comes before its parse."""
    try:
        with path.open("rb") as file:
            data = file.read(FILE_MAX + 1)
    except OSError as exc:
        raise FileError(f"{path.name} cannot be read: {exc.strerror or exc}") from None
    if len(data) > FILE_MAX:
        raise FileError(f"{path.name} has more than {FILE_MAX // 1024} KiB")
    try:
        given = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise FileError(f"{path.name} is not UTF-8 text") from None
    except tomllib.TOMLDecodeError as exc:
        raise FileError(f"{path.name} cannot be read: {' '.join(str(exc).split())} (a text stands in quotes)") from None
    except RecursionError:
        raise FileError(f"{path.name} cannot be read: lists inside lists too deep") from None
    for key in given:
        if key not in KEYS:
            raise FileError(f"{key[:40]!a} is no setting; there are {', '.join(KEYS)}")
    for key in REQUIRED:
        if key not in given:
            raise FileError(f"{key}: is missing")
    return NewEvaluation(
        kind=_of(given, "kind", str, "a text"), title=_of(given, "title", str, "a text"),
        opens_at=_moment(given, "opens_at"), closes_at=_moment(given, "closes_at"), problems=_problems(given["problems"]),
        languages=_texts(given["languages"]), classes=_classes(given.get("classes", [])),
        open_to_all=_of(given, "open_to_all", bool, "true or false", False),
        duration_s=_of(given, "duration_s", int, "a number of seconds", None),
        scoring=_of(given, "scoring", str, "a text", "partial"), ip_range=_of(given, "ip_range", str, "a text", None),
        results_held=_of(given, "results_held", bool, "true or false", False))


def _of(given: dict[str, Any], key: str, kind: type, what: str, default: Any = None) -> Any:
    """given[key], of exactly this kind: true is no number here."""
    if key not in given:
        return default
    if type(given[key]) is not kind:
        raise FileError(f"{key}: must be {what}")
    return given[key]


def _moment(given: dict[str, Any], key: str) -> datetime | None:
    return _of(given, key, datetime, f"a date and time without quotes: {key} = 2027-01-15T10:00:00+05:30")


def _number(value: object) -> bool:
    return type(value) is int and 1 <= value <= ID_MAX


def _texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(one, str) for one in value):
        raise FileError('languages: must be a list: languages = ["c", "py"]')
    return tuple(value)


def _classes(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or not all(_number(one) for one in value):
        raise FileError("classes: must be a list of class numbers: classes = [3, 4]")
    return tuple(value)


def _problems(value: object) -> tuple[tuple[int, int], ...]:
    if not isinstance(value, list):
        raise FileError(f"problems: {PROBLEMS}")
    for one in value:
        if not isinstance(one, dict) or set(one) != {"id", "points"} or not _number(one["id"]) or type(one["points"]) is not int:
            raise FileError(f"problems: {PROBLEMS}")
    return tuple((one["id"], one["points"]) for one in value)


def _say(text: str) -> None:
    """On a console or into a file whose code page lacks a letter of a title: the letter is written as its number."""
    encoding = sys.stdout.encoding or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding))


def _describe(number: int) -> tuple[str, list[str]]:
    """The evaluation's title, and what it is, line by line."""
    with tx("E2") as t:
        row = t.execute(_SUMMARY, (number,)).fetchone()
    if row is None:
        raise RuntimeError(f"evaluation {number} is gone")
    title, kind, opens, closes, duration_s, roster_only, past, classes, problems = row
    opens, closes = opens.astimezone(), closes.astimezone()
    when = f"from {opens:%Y-%m-%d %H:%M} to {closes:%Y-%m-%d %H:%M} (UTC{opens:%z})"
    lasts = f"{duration_s // 60} min from each start" if kind == "practice" else _length(closes - opens)
    return title, [
        f"A {'practice evaluation' if kind == 'practice' else 'lab exam'} {when}, {lasts}"
        f"{'. Its end has passed already' if past else ''}.",
        f"For {', '.join(classes) if roster_only else 'everybody: open to all students'}.",
        f"Problems: {'; '.join(problems)}."]


def _length(window: timedelta) -> str:
    minutes = round(window.total_seconds() / 60)
    return f"{minutes // 60} h{f' {minutes % 60} min' if minutes % 60 else ''}" if minutes >= 60 else f"{minutes} min"


def _refused(reason: str, code: int, end: str) -> int:
    print(f"add_evaluation.py: {reason}. {end}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.add_evaluation",
                                     description="Add an evaluation from a file as a draft, or publish a draft.")
    parser.add_argument("file", type=Path, nargs="?", help="the evaluation's settings; the head of this script describes them")
    parser.add_argument("--publish", type=int, metavar="N", help="publish evaluation N in place of adding one")
    parser.add_argument("--owner", required=True, help="the user_id of the faculty member it belongs to")
    args = parser.parse_args(argv)
    if (args.file is None) == (args.publish is None):
        parser.error("name a file to add, or --publish and a number")
    nothing = "Nothing was added." if args.publish is None else "Nothing was published."
    try:
        config = Config.from_env() if env is None else Config.from_env(env)
    except ValueError as exc:
        return _refused(str(exc), 2, nothing)
    try:
        database = conninfo_to_dict(config.database_url).get("dbname")
    except psycopg.ProgrammingError:  # psycopg may quote the URL, password and all (D-137)
        return _refused("DATABASE_URL is not a valid connection string", 2, nothing)
    unsure = nothing  # until a transaction that may have been committed has begun
    try:
        new = None if args.file is None else read_evaluation(args.file)
        init_pool(config.database_url, min_size=1, max_size=1)
        try:
            with tx("E2") as t:  # so that a database which cannot be reached is no doubt
                t.execute("SELECT 1")
            if new is not None:
                unsure = "If it was added all the same, it is a draft that nobody can join."
                number = create(args.owner, new)
            else:
                unsure = "Run it again: a second time changes nothing."
                number = cast(int, args.publish)
                publish(number, args.owner)
            unsure = f"Evaluation {number} itself is {'added' if new is not None else 'published'}."
            title, lines = _describe(number)
        finally:
            close_pool()
    except FileError as exc:
        return _refused(str(exc), 2, nothing)
    except ApiError as exc:
        if exc.status == 404:
            return _refused(f"there is no evaluation {args.publish} of {args.owner[:40]}", 2, nothing)
        return _refused(f"{f'{exc.field}: ' if exc.field else ''}{exc.error}", 2, nothing)
    except psycopg.OperationalError as exc:
        return _refused(f"database {database}: {' '.join(str(exc).split())}", 1, unsure)
    except psycopg.Error as exc:  # privileges, a constraint: its primary message only, never a row's values
        return _refused(f"database {database}: {exc.diag.message_primary or type(exc).__name__}", 1, unsure)
    if new is not None:
        _say(f"Added evaluation {number}, {title}, as a draft to the database {database}:")
    else:
        _say(f"Evaluation {number}, {title}, is published in the database {database}:")
    for line in lines:
        _say(f"  {line}")
    if new is not None:
        _say(f"Look it over, then: python -m scripts.add_evaluation --publish {number} --owner {args.owner}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
