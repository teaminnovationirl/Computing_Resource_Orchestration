"""scripts/add_problem.py and app/e1_execution/problems.py (slice E1-4, D-201, D-371): a problem from a folder, all of it
or nothing, refused with the file and the reason when the judge could not run it."""
from __future__ import annotations

import itertools
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import psycopg
import pytest

from app.common.db import close_pool, init_pool, tx
from app.config import Config
from app.e1_execution import problems
from app.e1_execution.files import Files
from app.e1_execution.problems import ProblemError, add_problem, derived_time_limit_s, read_problem
from app.e2_scheduling import validation
from app.e3_allocation.capacity import apply, s0_rows
from app.e4_monitoring import api
from scripts import add_problem as script
from tests.helpers import ROOT, TempDb, link_folder, make_user, wait_until_waiting

TOML: Final = b'title = "Double it"\ntime_limit_ms = 1000\n'
CONFIG: Final = Config()
CAP: Final = CONFIG.output_cap_bytes


def write(folder: Path, **changes: bytes | None) -> Path:
    """A good folder of two cases and one sample, with changes by path ("samples/1.in"); None leaves a file out."""
    files: dict[str, bytes | None] = {
        "problem.toml": TOML, "statement.md": b"# Double it\n\nPrint twice the number.\n",
        "01.in": b"1\n", "01.out": b"2\n", "02.in": b"-4\n", "02.out": b"-8\n",
        "samples/1.in": b"3\n", "samples/1.out": b"6\n"}
    for name, data in (files | changes).items():
        if data is not None:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(data)
    return folder


def refusal(folder: Path) -> str:
    with pytest.raises(ProblemError) as refused:
        read_problem(folder, CONFIG)
    return str(refused.value)


# ---- the folder ------------------------------------------------------------------------------------------------------

def test_a_folder_is_read_whole_with_the_defaults(tmp_path: Path):
    """Catches a case or a sample left out or paired wrongly, and defaults other than the schema's."""
    found = read_problem(write(tmp_path / "p"), CONFIG)
    assert (found.title, found.time_limit_ms, found.memory_limit_mib, found.difficulty, found.visibility, found.tags) == (
        "Double it", 1000, 256, "medium", "private", ())
    assert found.cases == ((b"1\n", b"2\n"), (b"-4\n", b"-8\n")) and found.samples == ((b"3\n", b"6\n"),)
    assert found.statement.startswith(b"# Double it") and found.converted == ()


def test_every_setting_is_taken(tmp_path: Path):
    toml = (b'title = "Two pointers"\ntime_limit_ms = 60000\nmemory_limit_mib = 2048\ndifficulty = "hard"\n'
            b'visibility = "bank"\ntags = ["two-pointers", "arrays"]\n')
    found = read_problem(write(tmp_path / "p", **{"problem.toml": toml}), CONFIG)
    assert (found.time_limit_ms, found.memory_limit_mib, found.difficulty, found.visibility, found.tags) == (
        60000, 2048, "hard", "bank", ("two-pointers", "arrays"))


def toml(line: str) -> dict[str, bytes | None]:
    return {"problem.toml": TOML + line.encode() + b"\n"}


BAD: Final[dict[str, tuple[dict[str, bytes | None], str, str]]] = {  # the change, the file named, the reason
    "no settings": ({"problem.toml": None}, "problem.toml", "is missing"),
    "no statement": ({"statement.md": None}, "statement.md", "is missing"),
    "an empty statement": ({"statement.md": b" \n"}, "statement.md", "is empty"),
    "no case at all": ({"01.in": None, "01.out": None, "02.in": None, "02.out": None}, "01.in", "at least one case"),
    "a case without its answer": ({"02.out": None}, "02.out", "is missing"),
    "a case without its input": ({"01.in": None}, "01.in", "is missing"),
    "a gap in the numbers": ({"04.in": b"1\n", "04.out": b"2\n"}, "03.in", "is missing"),
    "a sample without its answer": ({"samples/1.out": None}, "samples/1.out", "is missing"),
    "a sixth sample": ({f"samples/{n}.{part}": b"1\n" for n in range(2, 7) for part in ("in", "out")}, "samples/6.in",
                       "1 to 5"),
    "one digit": ({"3.in": b"1\n"}, "3.in", "two digits"),
    "case 0": ({"00.in": b"1\n"}, "00.in", "two digits"),
    "a hidden .txt": ({"02.out": None, "02.out.txt": b"2\n"}, "02.out.txt", "does not belong"),
    "a stray sample": ({"samples/01.in": b"1\n"}, "samples/01.in", "does not belong"),
    "UTF-16": ({"01.in": "1\n".encode("utf-16")}, "01.in", "UTF-8"),
    "a byte order mark": ({"01.in": b"\xef\xbb\xbf1\n"}, "01.in", "byte order mark"),
    "a NUL": ({"02.in": b"1\x002\n"}, "02.in", "NUL"),
    "an answer of nothing": ({"02.out": b" \r\n\n"}, "02.out", "prints nothing"),
    "a sample's answer of nothing": ({"samples/1.out": b""}, "samples/1.out", "prints nothing"),
    "an answer over the cap": ({"02.out": b"x" * CAP}, "02.out", f"{CAP} bytes"),
    "a large statement": ({"statement.md": b"x" * (problems.SHOWN_MAX_BYTES + 1)}, "statement.md", "larger than"),
    "a large sample": ({"samples/1.in": b"x" * (problems.SHOWN_MAX_BYTES + 1)}, "samples/1.in", "larger than"),
    "a large input": ({"01.in": b"x" * (problems.INPUT_MAX_BYTES + 1)}, "01.in", "larger than"),
    "large settings": ({"problem.toml": TOML + b"#" * problems.SETTINGS_MAX_BYTES}, "problem.toml", "larger than"),
    "no TOML": ({"problem.toml": b"title = Double it\n"}, "problem.toml", "line 1"),
    "deep TOML": (toml("tags = " + "[" * 5000), "problem.toml", "cannot be read"),
    "no title": ({"problem.toml": b"time_limit_ms = 1000\n"}, "problem.toml", "title"),
    "a blank title": ({"problem.toml": b'title = "  "\ntime_limit_ms = 1000\n'}, "problem.toml", "title"),
    "a long title": ({"problem.toml": b'title = "' + b"x" * 201 + b'"\ntime_limit_ms = 1000\n'}, "problem.toml", "title"),
    "two lines of title": ({"problem.toml": b'title = "a\\nb"\ntime_limit_ms = 1000\n'}, "problem.toml", "title"),
    "no time limit": ({"problem.toml": b'title = "x"\n'}, "problem.toml", "time_limit_ms"),
    "a time limit in seconds": ({"problem.toml": b'title = "x"\ntime_limit_ms = 1\n'}, "problem.toml", "100 to 60000"),
    "a time limit as text": ({"problem.toml": b'title = "x"\ntime_limit_ms = "1000"\n'}, "problem.toml", "whole number"),
    "true for a number": (toml("memory_limit_mib = true"), "problem.toml", "whole number"),
    "too little memory": (toml("memory_limit_mib = 64"), "problem.toml", "128 to 2048"),
    "an unknown setting": (toml("memory_limit = 256"), "problem.toml", "memory_limit"),
    "a difficulty of its own": (toml('difficulty = "expert"'), "problem.toml", "easy, medium or hard"),
    "a visibility of its own": (toml('visibility = "public"'), "problem.toml", "bank or private"),
    "a list for a word": (toml('difficulty = ["easy"]'), "problem.toml", "easy, medium or hard"),
    "a tag in capitals": (toml('tags = ["DP"]'), "problem.toml", "DP"),
    "one tag, no list": (toml('tags = "dp"'), "problem.toml", "list"),
    "a tag twice": (toml('tags = ["dp", "dp"]'), "problem.toml", "twice"),
    "nine tags": (toml(f"tags = {[f't{n}' for n in range(9)]}"), "problem.toml", "at most 8"),
}


@pytest.mark.parametrize("name", list(BAD))
def test_a_bad_folder_is_refused_by_file_and_reason(tmp_path: Path, name: str):
    """Catches a mistake that would reach the judge, or a refusal that leaves its author to guess which file it means."""
    changes, file, reason = BAD[name]
    said = refusal(write(tmp_path / "p", **changes))
    assert said.startswith(f"{file}: ") and reason in said and "\n" not in said and len(said) < 300, said


def test_no_folder_and_a_folder_in_place_of_a_file(tmp_path: Path):
    assert "is not a folder" in refusal(tmp_path / "nothing")
    folder = write(tmp_path / "p", **{"01.in": None})
    (folder / "01.in").mkdir()
    assert refusal(folder).startswith("01.in: ")


def test_a_link_is_refused_and_never_followed(tmp_path: Path):
    """Catches another file of the server stored as a case or a sample once X-3 reads uploaded folders this way (the
    security review of 6344e67). The folder's junction needs no right on Windows; the file's link may be refused."""
    outside = write(tmp_path / "outside")
    folder = write(tmp_path / "p", **{"samples/1.in": None, "samples/1.out": None})
    link_folder(folder / "samples", outside / "samples")
    assert refusal(folder) == "samples: is a link: put the files themselves into the folder"
    folder = write(tmp_path / "q", **{"01.in": None})
    try:
        (folder / "01.in").symlink_to(outside / "01.in")
    except OSError as exc:
        pytest.skip(f"this OS refuses a file symlink: {exc}")
    assert refusal(folder) == "01.in: is a link: put the files themselves into the folder"


def test_the_largest_answer_a_program_can_print_is_taken(tmp_path: Path):
    """Catches a cap off by the newline a program prints: the judge cuts at OUTPUT_CAP_BYTES and calls it WA."""
    exact = b"x" * (CAP - 1)
    assert read_problem(write(tmp_path / "p", **{"02.out": exact}), CONFIG).cases[1][1] == exact


def test_windows_line_endings_become_linux_ones_and_are_named(tmp_path: Path):
    """Catches a carriage return left in an input, which a C++ getline() would keep as part of the line."""
    found = read_problem(write(tmp_path / "p", **{"01.in": b"1\r\n", "samples/1.out": b"6\r\n"}), CONFIG)
    assert found.cases[0][0] == b"1\n" and found.samples[0][1] == b"6\n"
    assert found.converted == ("01.in", "samples/1.out")


def test_the_whole_folder_is_bounded_before_it_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget (D-156), counted in files read: past FOLDER_MAX_BYTES no further file is opened, and
    past NAMES_MAX names none at all."""
    monkeypatch.setattr(problems, "FOLDER_MAX_BYTES", 100)
    opened: list[str] = []
    inner = problems._read
    monkeypatch.setattr(problems, "_read", lambda folder, name, cap: opened.append(name) or inner(folder, name, cap))
    many = {f"{n:02d}.{part}": b"x" * 20 for n in range(1, 51) for part in ("in", "out")}
    assert "the folder holds more than" in refusal(write(tmp_path / "p", **many))
    assert len(opened) <= 7
    opened.clear()
    monkeypatch.setattr(problems, "NAMES_MAX", 20)
    assert "more than 20 files" in refusal(tmp_path / "p") and opened == []


# ---- the copies of other engines' rules ------------------------------------------------------------------------------

def test_the_derived_limit_is_e2s():
    """Catches E1's copy of section 12's formula drifting from E2's, which decides at submit (no engine imports another)."""
    slow = Config(compile_timeout_s=2.5, exec_allowance_s=0.3)
    for source, inputs, ms, config in itertools.product(validation.TIME_FACTOR, (1, 5, 10, 100), (100, 999, 1000, 60000),
                                                        (CONFIG, slow)):
        assert derived_time_limit_s(source, inputs, ms, config) == validation.derived_time_limit_s(
            source, inputs, ms, config)


def test_what_is_shown_is_what_e4_serves_whole():
    assert problems.SHOWN_MAX_BYTES == api.STATEMENT_MAX == api.SAMPLE_MAX


# ---- the database and DATA_DIR ---------------------------------------------------------------------------------------

@pytest.fixture
def config(db: TempDb, tmp_path: Path) -> Config:
    """DATA_DIR with its problems folder, the workload types and the S0 capacity."""
    (tmp_path / "data" / "problems").mkdir(parents=True)
    with tx("E2") as t:
        t.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                  "VALUES ('code_eval', 2, 300), ('code_run', 3, 300)")
    with tx("E3") as t:
        apply(t, s0_rows())
    return Config(database_url=db.app_url, data_dir=tmp_path / "data")


def rows(query: str) -> list[tuple[Any, ...]]:
    with tx("E1") as t:
        return t.execute(query).fetchall()  # pyright: ignore[reportArgumentType]


def nothing_was_added(config: Config) -> bool:
    return rows("SELECT problem_id FROM problems") == [] and list((config.data_dir / "problems").iterdir()) == []


def test_a_problem_is_added_with_its_rows_and_files(config: Config, tmp_path: Path):
    """Catches a path in test_cases that E1 does not find, a sample that a Run does not find, and a lost tag."""
    owner = make_user("faculty")
    problem = read_problem(write(tmp_path / "p", **toml('tags = ["math"]\nvisibility = "bank"')), config)
    added = add_problem(problem, owner, config)
    assert rows("SELECT problem_id, created_by, title, time_limit_ms, memory_limit_mib, difficulty, visibility "
                "FROM problems") == [(added.problem_id, owner, "Double it", 1000, 256, "medium", "bank")]
    assert rows("SELECT problem_id, tag FROM problem_tags") == [(added.problem_id, "math")]
    files = Files(config.data_dir)
    found = [files.case(n, given, expected) for n, given, expected in
             rows("SELECT case_no, input_path, expected_path FROM test_cases ORDER BY case_no")]
    assert [(case.case_no, case.input.read_bytes(), case.expected.read_bytes()) for case in found] == [
        (1, b"1\n", b"2\n"), (2, b"-4\n", b"-8\n")]
    sample = files.sample(added.problem_id, 1)
    assert sample is not None and (sample.input.read_bytes(), sample.expected.read_bytes()) == (b"3\n", b"6\n")
    folder = config.data_dir / "problems" / str(added.problem_id)
    assert (folder / "statement.md").read_bytes() == problem.statement
    assert [path.name for path in folder.parent.iterdir()] == [folder.name]  # no .new- folder left


@pytest.mark.parametrize(("cases", "ms", "maxima", "said"), [
    (10, 9416, (300, 300), None),              # Python's Submit derives exactly 300 s
    (10, 9450, (300, 300), "code_eval"),       # 301 s
    (1, 19000, (300, 300), None),              # Python's Run of 5 inputs derives exactly 300 s
    (1, 19001, (300, 300), "code_run"),
    (10, 500, (38, 300), None),                # Java's second compile step makes its Submit the longest: 38 s
    (10, 500, (37, 300), "Java"),              # D-201: a check of Python alone would take it
])
def test_limits_the_judge_could_not_keep_are_refused(config: Config, tmp_path: Path, cases: int, ms: int,
                                                     maxima: tuple[int, int], said: str | None):
    """D-201: catches a problem that is taken and then refuses every Submit or Run in one of the languages."""
    owner = make_user("faculty")
    with tx("E2") as t:
        for code, seconds in zip(("code_eval", "code_run"), maxima, strict=True):
            t.execute("UPDATE workload_types SET max_time_limit_s = %s WHERE type_code = %s", (seconds, code))
    files: dict[str, bytes | None] = {f"{n:02d}.{part}": b"1\n" for n in range(1, cases + 1) for part in ("in", "out")}
    if cases == 1:
        files |= {"02.in": None, "02.out": None}
    folder = write(tmp_path / "p", **files, **{"problem.toml": f'title = "x"\ntime_limit_ms = {ms}\n'.encode()})
    problem = read_problem(folder, config)
    if said is None:
        add_problem(problem, owner, config)
        return
    with pytest.raises(ProblemError, match=said) as refused:
        add_problem(problem, owner, config)
    assert str(refused.value).startswith("problem.toml: time_limit_ms")
    assert nothing_was_added(config)


def test_more_memory_than_the_server_can_give_is_refused(config: Config, tmp_path: Path):
    """Catches a problem whose every Submit E2 would refuse on this machine."""
    owner = make_user("faculty")
    with tx("E3") as t:
        t.execute("UPDATE resources SET total = 1000, reserved = 100 WHERE kind = 'ram'")
    problem = read_problem(write(tmp_path / "p", **toml("memory_limit_mib = 901")), config)
    with pytest.raises(ProblemError, match="problem.toml: memory_limit_mib 901.* 900"):
        add_problem(problem, owner, config)
    assert nothing_was_added(config)


def test_only_a_faculty_member_owns_a_problem(config: Config, tmp_path: Path):
    problem = read_problem(write(tmp_path / "p"), config)
    for owner in (make_user("student"), make_user("administrator"), "nobody_here"):
        with pytest.raises(ProblemError, match=f"{owner} is not a faculty member"):
            add_problem(problem, owner, config)
    assert nothing_was_added(config)


def test_the_owner_may_be_typed_in_any_capitals(config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """D-376: a user ID counts in capitals everywhere. Catches fac001 told that they are no faculty member."""
    owner = make_user("faculty")
    folder = str(write(tmp_path / "p"))
    assert owner != owner.upper()
    assert run(config, folder, "--owner", owner.upper()) == 0
    capsys.readouterr()
    assert run(config, folder, "--owner", owner.upper()) == 0
    assert f"{owner} already has a problem with this title: 1." in capsys.readouterr().out
    init_pool(config.database_url, min_size=1, max_size=1)
    assert rows("SELECT DISTINCT created_by FROM problems") == [(owner,)]


def test_an_old_folder_of_that_number_is_left_alone(config: Config, tmp_path: Path):
    """A database reset starts the numbers again and keeps DATA_DIR. Catches an old problem's files mixed with the new
    ones, or deleted: they may be another database's."""
    owner = make_user("faculty")
    problem = read_problem(write(tmp_path / "p"), config)
    first = add_problem(problem, owner, config).problem_id
    old = config.data_dir / "problems" / str(first + 1)
    old.mkdir()
    (old / "01.in").write_bytes(b"old\n")
    assert add_problem(problem, owner, config).problem_id == first + 2
    assert [path.name for path in old.iterdir()] == ["01.in"] and (old / "01.in").read_bytes() == b"old\n"
    assert [row[0] for row in rows("SELECT problem_id FROM problems ORDER BY 1")] == [first, first + 2]


def test_the_same_title_again_is_added_and_said(config: Config, tmp_path: Path):
    """A copy may be meant (D-189), or the script may have run twice: its author is told."""
    owner = make_user("faculty")
    problem = read_problem(write(tmp_path / "p"), config)
    first = add_problem(problem, owner, config)
    assert first.same_title == () and add_problem(problem, make_user("faculty"), config).same_title == ()
    assert add_problem(problem, owner, config).same_title == (first.problem_id,)


# ---- all of it or nothing --------------------------------------------------------------------------------------------

def test_a_disk_that_fills_leaves_nothing(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)
    synced = itertools.count(1)

    def fsync(_fd: int) -> None:
        if next(synced) == 4:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(problems.os, "fsync", fsync)
    with pytest.raises(OSError, match="No space"):
        add_problem(problem, owner, config)
    assert nothing_was_added(config)


def test_a_folder_that_cannot_be_moved_leaves_nothing(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)

    def rename(_from: Any, _to: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(problems.os, "rename", rename)
    with pytest.raises(PermissionError):
        add_problem(problem, owner, config)
    assert nothing_was_added(config)


def losing_the_answer(committed: bool, *, then_down: bool = False) -> Callable[..., Any]:
    """tx() for problems.py whose writing transaction loses its connection at the COMMIT, before or after the server has
    done it; with then_down every later one fails too."""
    lost = [False]

    @contextmanager
    def cut(engine: Any) -> Iterator[Any]:
        if lost[0] and then_down:
            raise psycopg.OperationalError("the connection is lost")
        with tx(engine) as t:
            yield t
            writes = t.execute("SELECT pg_current_xact_id_if_assigned() IS NOT NULL").fetchone() == (True,)
            if writes and not committed:
                lost[0] = True
                raise psycopg.OperationalError("the connection is lost")
        if writes and not lost[0]:
            lost[0] = True
            raise psycopg.OperationalError("the connection is lost")

    return cut


def test_a_commit_that_failed_leaves_nothing(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)
    with monkeypatch.context() as m:
        m.setattr(problems, "tx", losing_the_answer(committed=False))
        with pytest.raises(psycopg.OperationalError):
            add_problem(problem, owner, config)
    assert nothing_was_added(config)


def test_a_commit_whose_answer_was_lost_is_found_done(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Catches files removed under rows that stand: every Submit of the problem would then fail."""
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)
    with monkeypatch.context() as m:
        m.setattr(problems, "tx", losing_the_answer(committed=True))
        added = add_problem(problem, owner, config)
    assert rows("SELECT problem_id FROM problems") == [(added.problem_id,)]
    assert (config.data_dir / "problems" / str(added.problem_id) / "02.out").read_bytes() == b"-8\n"


def test_a_commit_still_under_way_is_waited_for(config: Config, db: TempDb, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch):
    """The connection is lost while the server still commits: a row that is not there yet may still come. Catches the
    files removed under it."""
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)
    slow = psycopg.connect(db.owner_url)  # plays the server's side of the lost transaction

    @contextmanager
    def cut(engine: Any) -> Iterator[Any]:
        with tx(engine) as t:
            yield t
            last = t.execute("SELECT max(problem_id) FROM problems").fetchone()
            if last is None or last[0] is None or slow.info.transaction_status.name != "IDLE":
                return
            t.execute("DELETE FROM problems")  # what this side wrote goes, and the other side holds the same row
            lost.append(last[0])
        if lost and slow.info.transaction_status.name == "IDLE":
            slow.execute("INSERT INTO problems (problem_id, created_by, title, time_limit_ms) VALUES (%s, %s, 'P', 1000)",
                         (lost[0], owner))
            finisher.start()
            raise psycopg.OperationalError("the connection is lost")

    lost: list[int] = []
    finisher = threading.Thread(target=lambda: (wait_until_waiting(db, 1, []), slow.commit()))
    with monkeypatch.context() as m:
        m.setattr(problems, "tx", cut)
        added = add_problem(problem, owner, config)
    finisher.join(30)
    slow.close()
    assert [added.problem_id] == lost
    assert (config.data_dir / "problems" / str(added.problem_id) / "02.out").is_file()


def test_an_end_nobody_can_know_keeps_the_files_and_says_so(config: Config, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch):
    owner, problem = make_user("faculty"), read_problem(write(tmp_path / "p"), config)
    with monkeypatch.context() as m:
        m.setattr(problems, "tx", losing_the_answer(committed=True, then_down=True))
        with pytest.raises(problems.OutcomeUnknown, match=r"problem \d+"):
            add_problem(problem, owner, config)
    [(problem_id,)] = rows("SELECT problem_id FROM problems")
    assert (config.data_dir / "problems" / str(problem_id) / "01.in").is_file()


# ---- the command line ------------------------------------------------------------------------------------------------

def run(config: Config, *args: str) -> int:
    """The script, which opens a pool of its own."""
    close_pool()
    return script.main(list(args), env={"DATABASE_URL": config.database_url, "DATA_DIR": str(config.data_dir)})


def test_the_script_adds_and_says_what(config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    owner = make_user("faculty")
    folder = write(tmp_path / "p", **{"01.in": b"1\r\n"})
    assert run(config, str(folder), "--owner", owner) == 0
    out = capsys.readouterr()
    assert "Added problem 1, Double it" in out.out and "2 cases, 1 sample," in out.out and "private" in out.out
    assert "01.in" in out.out and "line endings" in out.out and out.err == ""
    assert run(config, str(folder), "--owner", owner) == 0
    assert "already has a problem with this title: 1" in capsys.readouterr().out


@pytest.mark.parametrize(("changes", "owner", "code", "said"), [
    ({"02.out": None}, "faculty", 2, "02.out: is missing"),
    ({}, "student", 2, "is not a faculty member"),
])
def test_the_script_refuses_in_one_line(config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                        changes: dict[str, bytes | None], owner: str, code: int, said: str):
    user = make_user(owner)
    assert run(config, str(write(tmp_path / "p", **changes)), "--owner", user) == code
    out = capsys.readouterr()
    assert said in out.err and "Nothing was added" in out.err and out.err.count("\n") == 1 and out.out == ""


def test_the_script_never_prints_the_password_of_the_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """D-137, with a server that is not there: a refused connection, one line, exit 1."""
    (tmp_path / "data" / "problems").mkdir(parents=True)
    folder = str(write(tmp_path / "p"))
    for url, code in (("postgresql://orch_app:s3cret@127.0.0.1:1/orch", 1), ("postgresql://orch_app:s3cret@[bad", 2)):
        assert script.main([folder, "--owner", "FAC001"],
                           env={"DATABASE_URL": url, "DATA_DIR": str(tmp_path / "data")}) == code
        out = capsys.readouterr()
        assert "s3cret" not in out.out + out.err and out.err.count("\n") == 1 and "Nothing was added" in out.err


def test_a_data_dir_without_its_problems_folder_is_refused(config: Config, tmp_path: Path,
                                                          capsys: pytest.CaptureFixture[str]):
    """Catches a script started with another DATA_DIR than the server's: the rows would name files nobody has."""
    owner = make_user("faculty")
    os.rmdir(config.data_dir / "problems")
    assert run(config, str(write(tmp_path / "p")), "--owner", owner) == 2
    assert "DATA_DIR" in capsys.readouterr().err


def test_the_seeds_problem_12_passes_the_script(tmp_path: Path):
    """The seed's own files and limits, held to the rules every other problem has to meet."""
    folder = tmp_path / "p"
    for path in (ROOT / "seed_data" / "problems" / "12").rglob("*"):
        if path.is_file():
            target = folder / path.relative_to(ROOT / "seed_data" / "problems" / "12")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    (folder / "problem.toml").write_bytes(b'title = "Sum of N integers"\ntime_limit_ms = 1000\ndifficulty = "easy"\n')
    found = read_problem(folder, CONFIG)
    assert len(found.cases) == 10 and len(found.samples) == 2 and found.converted == ()
