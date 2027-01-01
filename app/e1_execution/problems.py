"""New problems and their publication (slice E1-4, D-371). read_problem() reads a folder that a staff member wrote and
checks all of it, without the database; add_problem() stores it under DATA_DIR and in E1's tables, all of it or nothing.
scripts/add_problem.py is their command line, and X-3's authoring uses them again. Every refusal is a ProblemError that
names the file and the reason in plain words, for somebody who has never seen this code.

The folder: problem.toml (SETTINGS), statement.md, 01.in and 01.out onwards for the hidden cases, and samples/1.in and
samples/1.out onwards for what a student sees. DATA_DIR/problems/<id> then holds the same without problem.toml.
"""
from __future__ import annotations

import os
import re
import stat
import tomllib
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Final

import psycopg

from app.common.db import Tx, assert_outside_tx, retrying, tx
from app.common.errors import NotFound
from app.common.logging import log
from app.config import Config
from app.e1_execution.files import SAMPLES_MAX, remove_tree
from app.e1_execution.judge import JAVA, LANGUAGES, normalise

SETTINGS: Final = "problem.toml"
STATEMENT: Final = "statement.md"
SAMPLES: Final = "samples"
CASES_MAX: Final = 100               # test_cases' CHECK
TAGS_MAX: Final = 8                  # PRODUCT_SPEC section 16: checked by the writer
SETTINGS_MAX_BYTES: Final = 16384
SHOWN_MAX_BYTES: Final = 65536       # the statement and each sample file: what E4 serves whole (a test compares them)
INPUT_MAX_BYTES: Final = 8 << 20     # each case's input (proposal)
FOLDER_MAX_BYTES: Final = 64 << 20   # all files together, which are held in memory (proposal)
NAMES_MAX: Final = 300               # 100 cases of two files and what else belongs, with room for a clear message
NUMBERS_TRIED: Final = 1000          # old folders passed over (add_problem)

_CASE: Final = re.compile(r"(0[1-9]|[1-9][0-9]|100)\.(?:in|out)")
_SAMPLE: Final = re.compile(rf"([1-{SAMPLES_MAX}])\.(?:in|out)")
_NUMBERED: Final = re.compile(r"[0-9]+\.(?:in|out)")
_TAG: Final = re.compile(r"[a-z0-9-]{1,24}")
_BYTE_ORDER_MARK: Final = b"\xef\xbb\xbf"
_KEYS: Final = ("title", "time_limit_ms", "memory_limit_mib", "difficulty", "visibility", "tags")
_JUNCTION: Final = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT, which the stat module names on Windows only
_OPEN: Final = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
_LANGUAGE: Final = {"prog.c": "C", "prog.cpp": "C++", JAVA: "Java", "prog.py": "Python"}


class ProblemError(Exception):
    """The problem is refused and nothing was written. Its text names the file and the reason."""


class OutcomeUnknown(Exception):
    """The database went away while the problem was being saved, and cannot say whether it was."""


class _Taken(Exception):
    """DATA_DIR/problems/<id> of the new number is there already."""


class _Free(Exception):
    """No row has the number: the transaction that asked is taken back."""


@dataclass(frozen=True)
class NewProblem:
    title: str
    time_limit_ms: int
    memory_limit_mib: int
    difficulty: str
    visibility: str
    tags: tuple[str, ...]
    statement: bytes
    samples: tuple[tuple[bytes, bytes], ...]  # (input, expected output) of sample 1, 2, ...
    cases: tuple[tuple[bytes, bytes], ...]    # of case 1, 2, ...
    converted: tuple[str, ...] = ()           # the files whose Windows line endings became Linux ones


@dataclass(frozen=True)
class Added:
    problem_id: int
    owner: str                   # their user_id as it is stored
    same_title: tuple[int, ...]  # the owner's other problems with this title: the script may have run twice


# ---- the folder, without the database --------------------------------------------------------------------------------

class _Reader:
    """Reads one folder's files, each under its own cap and all under FOLDER_MAX_BYTES."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._left = FOLDER_MAX_BYTES
        self.converted: list[str] = []

    def text(self, name: str, cap: int) -> bytes:
        """The file's bytes, which are UTF-8 text without a byte order mark or a NUL, with Linux line endings."""
        data = _read(self._folder, name, cap)
        self._left -= len(data)
        if self._left < 0:
            raise ProblemError(f"{name}: with this file the folder holds more than {FOLDER_MAX_BYTES} bytes")
        if data.startswith(_BYTE_ORDER_MARK):
            raise ProblemError(f"{name}: starts with a byte order mark, which a program would read as part of the text: "
                               "save it as UTF-8 without BOM")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ProblemError(f"{name}: is not UTF-8 text: save it as UTF-8 without BOM") from None
        if b"\0" in data:
            raise ProblemError(f"{name}: holds a NUL character, so it is no text file")
        if b"\r\n" in data:
            self.converted.append(name)
            data = data.replace(b"\r\n", b"\n")
        return data

    def answer(self, name: str, cap: int, output_cap_bytes: int) -> bytes:
        """An expected output, which a program must be able to print: not empty, and under the judge's cap."""
        data = self.text(name, cap)
        lines = normalise(data)
        if not lines:
            raise ProblemError(f"{name}: is empty, so a program that prints nothing would be right")
        if sum(map(len, lines)) + len(lines) > output_cap_bytes:  # each line with its newline
            raise ProblemError(f"{name}: is longer than the {output_cap_bytes} bytes a program may print, so no program "
                               "could be right")
        return data


def read_problem(folder: Path, config: Config) -> NewProblem:
    """The problem in folder, every file and setting checked. What only the database knows, add_problem() checks."""
    cases, samples = _names(folder)
    reader = _Reader(folder)
    settings = _settings(reader.text(SETTINGS, SETTINGS_MAX_BYTES))
    statement, shown = _shown(reader, samples, config.output_cap_bytes)
    hidden = tuple((reader.text(f"{n:02d}.in", INPUT_MAX_BYTES),
                    reader.answer(f"{n:02d}.out", INPUT_MAX_BYTES, config.output_cap_bytes)) for n in range(1, cases + 1))
    return NewProblem(**settings, statement=statement, samples=shown, cases=hidden,
                      converted=tuple(sorted(reader.converted)))


def read_shown(folder: Path) -> tuple[bytes, tuple[tuple[bytes, bytes], ...]]:
    """What a student sees of the problem in folder, its statement and samples, by the same rules; its cases and
    settings need not be there yet."""
    return _shown(_Reader(folder), _sample_count(folder), Config().output_cap_bytes)


def _shown(reader: _Reader, samples: int, output_cap_bytes: int) -> tuple[bytes, tuple[tuple[bytes, bytes], ...]]:
    statement = reader.text(STATEMENT, SHOWN_MAX_BYTES)
    if not statement.strip():
        raise ProblemError(f"{STATEMENT}: is empty")
    return statement, tuple((reader.text(f"{SAMPLES}/{n}.in", SHOWN_MAX_BYTES),
                             reader.answer(f"{SAMPLES}/{n}.out", SHOWN_MAX_BYTES, output_cap_bytes))
                            for n in range(1, samples + 1))


def _names(folder: Path) -> tuple[int, int]:
    """How many cases and samples the folder holds, once every name in it is one that belongs there: a case with a
    misspelt name would otherwise be left out without a word."""
    names = _listed(folder, "")
    for name in (SETTINGS, STATEMENT):
        if name not in names:
            raise ProblemError(f"{name}: is missing")
    cases = [name for name in names if name not in (SETTINGS, STATEMENT, SAMPLES)]
    for name in cases:
        if _CASE.fullmatch(name):
            continue
        if _NUMBERED.fullmatch(name):
            raise ProblemError(f"{name}: cases are numbered 01 to {CASES_MAX}, with two digits below 100: 01.in, 01.out")
        raise ProblemError(f"{_plain(name)}: does not belong here: the folder holds {SETTINGS}, {STATEMENT}, {SAMPLES} "
                           f"and the cases 01.in, 01.out and so on{_hint(name)}")
    if not cases:
        raise ProblemError("01.in: is missing: a problem needs at least one case")
    return _pairs(cases, "", 2), _sample_count(folder)


def _sample_count(folder: Path) -> int:
    if _found(folder, SAMPLES) is None:
        return 0
    names = _listed(folder, SAMPLES)
    for name in names:
        if _SAMPLE.fullmatch(name):
            continue
        if _NUMBERED.fullmatch(name) and not name.startswith("0"):
            raise ProblemError(f"{SAMPLES}/{name}: samples are numbered 1 to {SAMPLES_MAX}")
        raise ProblemError(f"{SAMPLES}/{_plain(name)}: does not belong here: samples are 1.in, 1.out and so on"
                           f"{_hint(name)}")
    return _pairs(names, f"{SAMPLES}/", 1)


def _plain(name: str) -> str:
    """A name for one line of a message."""
    return name[:80] if name.isprintable() else ascii(name)[:80]


def _hint(name: str) -> str:
    return " (Windows may hide the ending .txt)" if name.lower().endswith(".txt") else ""


def _listed(folder: Path, inside: str) -> list[str]:
    where = folder / inside if inside else folder
    names: list[str] = []
    try:
        with os.scandir(where) as entries:
            for entry in entries:
                if len(names) == NAMES_MAX:
                    raise ProblemError(f"{where}: holds more than {NAMES_MAX} files")
                names.append(entry.name)
    except (FileNotFoundError, NotADirectoryError):
        raise ProblemError(f"{where}: is not a folder") from None
    except OSError as exc:
        raise ProblemError(f"{where}: cannot be read: {exc.strerror}") from None
    return sorted(names)


def _pairs(names: Collection[str], prefix: str, digits: int) -> int:
    """The highest number, once 1 to it each have both files."""
    last = max((int(name.partition(".")[0]) for name in names), default=0)
    for n in range(1, last + 1):
        for part in ("in", "out"):
            name = f"{n:0{digits}d}.{part}"
            if name not in names:
                raise ProblemError(f"{prefix}{name}: is missing: numbers 1 to {last} each need an .in and an .out file")
    return last


def _found(folder: Path, name: str) -> os.stat_result | None:
    """What is at name, None when nothing is. A link is refused, so that a folder brings nothing but its own files; a
    Windows junction is one, but not every file with a reparse tag: OneDrive's files have one too."""
    try:
        found = os.lstat(folder / name)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise ProblemError(f"{name}: cannot be read: {exc.strerror}") from None
    if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0) == _JUNCTION:
        raise ProblemError(f"{name}: is a link: put the files themselves into the folder")
    return found


def _read(folder: Path, name: str, cap: int) -> bytes:
    found = _found(folder, name)
    if found is None:
        raise ProblemError(f"{name}: is missing")
    if not stat.S_ISREG(found.st_mode):
        raise ProblemError(f"{name}: is not a file")
    try:
        with os.fdopen(os.open(folder / name, _OPEN), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):  # changed since; a pipe would hold the read for ever
                raise ProblemError(f"{name}: is not a file")
            data = file.read(cap + 1)
    except OSError as exc:
        raise ProblemError(f"{name}: cannot be read: {exc.strerror}") from None
    if len(data) > cap:
        raise ProblemError(f"{name}: is larger than {cap} bytes")
    return data


def _settings(data: bytes) -> dict[str, Any]:
    """problem.toml's settings, with the schema's defaults and ranges."""
    try:
        given = tomllib.loads(data.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise _setting(f"cannot be read: {' '.join(str(exc).split())} (a text stands in quotes)") from None
    except RecursionError:
        raise _setting("cannot be read: lists inside lists too deep") from None
    for key in given:
        if key not in _KEYS:
            raise _setting(f"{key[:40]!a} is no setting; there are {', '.join(_KEYS)}")
    title = given.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200 or not title.isprintable():
        raise _setting('title must be a text of 1 to 200 characters in one line: title = "Sum of N integers"')
    tags = given.get("tags", [])
    if not isinstance(tags, list) or len(tags) > TAGS_MAX:
        raise _setting(f'tags must be a list of at most {TAGS_MAX}: tags = ["arrays", "math"]')
    for tag in tags:
        if not isinstance(tag, str) or _TAG.fullmatch(tag) is None:
            raise _setting(f"the tag {str(tag)[:40]!a} must be 1 to 24 small letters, digits or hyphens")
        if tags.count(tag) > 1:
            raise _setting(f"the tag {tag} is there twice")
    return {"title": title.strip(), "time_limit_ms": _number(given, "time_limit_ms", None, 100, 60000),
            "memory_limit_mib": _number(given, "memory_limit_mib", 256, 128, 2048),
            "difficulty": _word(given, "difficulty", "medium", ("easy", "medium", "hard")),
            "visibility": _word(given, "visibility", "private", ("bank", "private")), "tags": tuple(tags)}


def _setting(reason: str) -> ProblemError:
    return ProblemError(f"{SETTINGS}: {reason}")


def _number(given: Mapping[str, Any], key: str, default: int | None, low: int, high: int) -> int:
    value = given.get(key, default)
    if type(value) is not int or not low <= value <= high:  # type(): true is an int to isinstance()
        raise _setting(f"{key} must be a whole number from {low} to {high}")
    return value


def _word(given: Mapping[str, Any], key: str, default: str, allowed: tuple[str, ...]) -> str:
    value = given.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise _setting(f'{key} must be {", ".join(allowed[:-1])} or {allowed[-1]}, in quotes')
    return value


# ---- what the judge can run ------------------------------------------------------------------------------------------

def derived_time_limit_s(source: str, inputs: int, per_input_ms: int, config: Config) -> int:
    """PRODUCT_SPEC section 12's time limit of a job, as E2 derives it at submit: a copy, since no engine imports
    another (tests/e1/test_add_problem.py compares the two)."""
    steps = 2 if source == JAVA else 1
    total_ms = (steps * round(config.compile_timeout_s * 1000) + inputs * per_input_ms * LANGUAGES[source].time_factor
                + round(config.exec_allowance_s * 1000) * (steps + inputs))
    return -(-total_ms // 1000) + 2


def _check_limits(t: Tx, problem: NewProblem, config: Config) -> None:
    """D-201: over the four languages, a Submit of every case and a Run of RUN_MAX_INPUTS inputs fit their types'
    maxima; and the server can give the memory."""
    maxima = dict(t.execute("SELECT type_code, max_time_limit_s FROM workload_types "
                            "WHERE type_code IN ('code_eval', 'code_run')").fetchall())
    for code, what, inputs in (("code_eval", f"a Submit of {len(problem.cases)} cases", len(problem.cases)),
                               ("code_run", f"a Run of {config.run_max_inputs} inputs", config.run_max_inputs)):
        if code not in maxima:
            raise ProblemError(f"the database has no workload type {code}: it was not set up with db/seed.sql")
        longest, source = max((derived_time_limit_s(source, inputs, problem.time_limit_ms, config), source)
                              for source in LANGUAGES)
        if longest > maxima[code]:
            fewer = " or fewer cases" if code == "code_eval" else ""
            raise _setting(f"time_limit_ms {problem.time_limit_ms} lets {what} in {_LANGUAGE[source]} take {longest} s, "
                           f"and {code} allows {maxima[code]} s: a lower time_limit_ms{fewer}")
    row = t.execute("SELECT max(total - reserved) FROM resources WHERE kind = 'ram'").fetchone()
    if row is not None and row[0] is not None and problem.memory_limit_mib > row[0]:
        raise _setting(f"memory_limit_mib {problem.memory_limit_mib} is more than the {row[0]} MiB this server can give")


# ---- all of it or nothing --------------------------------------------------------------------------------------------

def add_problem(problem: NewProblem, owner: str, config: Config) -> Added:
    """Stores the problem for the faculty member owner. Everything is checked first; then the files go to a folder of
    their own, synced to the disk, and one transaction writes the rows and as its last step renames that folder to
    problems/<id>. ProblemError, a database error or an OSError leaves neither rows nor files; OutcomeUnknown says which
    problem to look for. A folder of the new number that is there already (a database reset starts the numbers again and
    keeps DATA_DIR) is never touched: the next number is taken. A process killed in the middle can leave a folder that no
    row names: problems/.new-<hex>, or problems/<id> between the rename and the COMMIT."""
    assert_outside_tx("e1.add_problem")
    root = config.data_dir.resolve() / "problems"
    if not root.is_dir():
        raise ProblemError(f"{root}: is not a folder: DATA_DIR must be the one the server uses")
    owner, same_title = retrying(partial(_check, problem, owner, config))
    fresh = root / f".new-{uuid.uuid4().hex}"
    try:
        _write_files(fresh, problem)
        for _ in range(NUMBERS_TRIED):
            problem_id = retrying(partial(_save, problem, owner, root, fresh))
            if problem_id is not None:
                log.info("problem_added", engine="E1", problem_id=problem_id, user_id=owner, cases=len(problem.cases),
                         visibility=problem.visibility)
                return Added(problem_id, owner, same_title)
    finally:
        if fresh.exists():
            _remove(fresh)
    raise ProblemError(f"{root}: holds the folders of {NUMBERS_TRIED} old problems at the next numbers: DATA_DIR and the "
                       "database do not belong together")


def _check(problem: NewProblem, typed: str, config: Config) -> tuple[str, tuple[int, ...]]:
    """The owner's user_id as it is stored, whatever its capitals here (D-376), and their problems with this title."""
    with tx("E1") as t:
        row = t.execute('SELECT user_id, role FROM users WHERE upper(user_id COLLATE "C") = upper(%s COLLATE "C")',
                        (typed,)).fetchone()
        if row is None or row[1] != "faculty":
            raise ProblemError(f"{typed[:40]} is not a faculty member, and only they own problems")
        owner: str = row[0]
        _check_limits(t, problem, config)
        return owner, tuple(number for (number,) in t.execute(
            "SELECT problem_id FROM problems WHERE created_by = %s AND title = %s ORDER BY problem_id",
            (owner, problem.title)).fetchall())


def _write_files(folder: Path, problem: NewProblem) -> None:
    files = {STATEMENT: problem.statement}
    for n, pair in enumerate(problem.cases, 1):
        files |= {f"{n:02d}.{part}": data for part, data in zip(("in", "out"), pair, strict=True)}
    for n, pair in enumerate(problem.samples, 1):
        files |= {f"{SAMPLES}/{n}.{part}": data for part, data in zip(("in", "out"), pair, strict=True)}
    for made in (folder, folder / SAMPLES):  # the server refuses folders that others can write, whatever the umask
        made.mkdir()
        made.chmod(0o755)
    for name, data in files.items():
        with open(folder / name, "xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())  # the rows must never outlive the files after a power cut
        (folder / name).chmod(0o644)


def _save(problem: NewProblem, owner: str, root: Path, fresh: Path) -> int | None:
    """The rows, and the folder in its place. None, with nothing written, when a folder of that number is there."""
    moved: tuple[int, Path] | None = None
    try:
        with tx("E1") as t:
            row = t.execute("INSERT INTO problems (created_by, title, time_limit_ms, memory_limit_mib, difficulty, "
                            "visibility) VALUES (%s, %s, %s, %s, %s, %s) RETURNING problem_id",
                            (owner, problem.title, problem.time_limit_ms, problem.memory_limit_mib, problem.difficulty,
                             problem.visibility)).fetchone()
            if row is None:
                raise RuntimeError("INSERT ... RETURNING gave no row")
            problem_id: int = row[0]
            t.execute("INSERT INTO problem_tags (problem_id, tag) SELECT %s, unnest(%s::text[])",
                      (problem_id, list(problem.tags)))
            numbers = [f"{n:02d}" for n in range(1, len(problem.cases) + 1)]
            t.execute("INSERT INTO test_cases (problem_id, case_no, input_path, expected_path) "
                      "SELECT %s, n::integer, %s || n || '.in', %s || n || '.out' FROM unnest(%s::text[]) AS n",
                      (problem_id, f"problems/{problem_id}/", f"problems/{problem_id}/", numbers))
            folder = root / str(problem_id)
            if os.path.lexists(folder):
                raise _Taken
            os.rename(fresh, folder)
            moved = problem_id, folder
    except _Taken:
        return None
    except BaseException as exc:
        if moved is None:
            raise
        problem_id, folder = moved
        if _saved(problem_id, owner, exc):
            return problem_id
        os.rename(folder, fresh)  # add_problem() removes it
        raise
    return problem_id


def _saved(problem_id: int, owner: str, cause: BaseException) -> bool:
    """Whether the COMMIT whose answer was lost was done. A row of the same number is written and taken back: that waits
    for a COMMIT still under way, which a SELECT would not see, and is refused as a duplicate once it is done."""
    try:
        with tx("E1") as t:
            t.execute("INSERT INTO problems (problem_id, created_by, title, time_limit_ms) VALUES (%s, %s, 'none', 1000)",
                      (problem_id, owner))
            raise _Free
    except _Free:
        return False
    except psycopg.errors.UniqueViolation:
        return True
    except psycopg.Error:
        raise OutcomeUnknown(f"the database went away while problem {problem_id} was being saved. Once it is back, look "
                             f"for problem {problem_id}: if it is there, all of it is; if not, run this again (its "
                             "files in DATA_DIR/problems are then in nobody's way)") from cause


def _remove(folder: Path) -> None:
    try:
        remove_tree(folder)
    except OSError as exc:
        log.warning("problem_folder_left", engine="E1", path=folder.name, error=str(exc))


# ---- publication -----------------------------------------------------------------------------------------------------

def publish_problems(problem_ids: Sequence[int], by: str) -> None:
    """E1Port.publish_problems(): the problems named become bank problems, all of them or, with NotFound for an unknown
    one, none. Only a private one is written, so a repeat changes nothing; one that belongs to an exam whose cases are
    hidden is refused by the database (EV003)."""
    assert_outside_tx("e1.publish_problems")
    ids = sorted(set(problem_ids))
    if not ids:
        return
    changed = retrying(partial(_publish, ids))
    log.info("problems_published", engine="E1", user_id=by, problem_ids=ids, changed=changed)


def _publish(ids: list[int]) -> list[int]:
    """Beside E2's create(), which puts the same problems into an exam (D-391). FOR NO KEY UPDATE: create() holds EV003's
    lock of a problem and needs the problem's row FOR KEY SHARE for its foreign key, while this holds the row and then
    needs that lock; with FOR UPDATE the two would wait for each other. One UPDATE a problem, in id order: one over all
    of them would take EV003's locks in the table's order."""
    with tx("E1") as t:
        found = dict(t.execute("SELECT problem_id, visibility FROM problems WHERE problem_id = ANY(%s) "
                               "ORDER BY problem_id FOR NO KEY UPDATE", (ids,)).fetchall())
        unknown = [str(n) for n in ids if n not in found]
        if unknown:
            raise NotFound(f"no problem {', '.join(unknown)}")
        private = [n for n in ids if found[n] != "bank"]
        for problem_id in private:
            t.execute("UPDATE problems SET visibility = 'bank' WHERE problem_id = %s", (problem_id,))
        return private
