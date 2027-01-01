"""scripts/add_evaluation.py (slice E2-8, step 8; docs/plans/E2-8.md section 6): an evaluation from a file, all of it or
nothing, each mistake named with its setting. What create() and publish() refuse of themselves is test_evaluations.py's."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest

from app.common.db import close_pool, init_pool, tx
from app.config import Config
from scripts import add_evaluation as script
from tests.helpers import TempDb, make_problem, make_user, school_class

OWNER: Final = "FAC001"  # db/demo.sql's
EXAM: Final[dict[str, str]] = {
    "kind": '"exam"', "title": '"DSA lab test 1"', "opens_at": "2099-01-15T10:00:00+05:30",
    "closes_at": "2099-01-15T12:00:00+05:30", "languages": '["c", "py"]', "open_to_all": "true",
    "problems": "[{id = 12, points = 100}]"}


def written(folder: Path, **changes: str | None) -> str:
    """A good file with changes by setting; None leaves one out."""
    settings: Mapping[str, str | None] = EXAM | changes
    path = folder / "exam.toml"
    path.write_bytes("".join(f"{key} = {value}\n" for key, value in settings.items() if value is not None).encode())
    return str(path)


@pytest.fixture
def config(seeded: TempDb, tmp_path: Path) -> Config:
    return Config(database_url=seeded.app_url, data_dir=tmp_path)


def run(config: Config, *args: str) -> int:
    """The script, which opens a pool of its own; the test's is open again afterwards."""
    close_pool()
    try:
        return script.main(list(args), env={"DATABASE_URL": config.database_url, "DATA_DIR": str(config.data_dir)})
    finally:
        init_pool(config.database_url, min_size=1, max_size=8)


def rows(query: str) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode()).fetchall()


MADE: Final = "SELECT lab_session_id, kind, title, status, roster_only FROM lab_sessions WHERE lab_session_id > 8"


def test_an_exam_is_made_as_a_draft_and_published_by_a_second_call(config: Config, tmp_path: Path,
                                                                   capsys: pytest.CaptureFixture[str]):
    """Catches a file that opens an exam to its students before anybody looked it over, and a window of another day: what was
    understood is printed."""
    one, two = school_class(OWNER, make_user("student"), make_user("student")), school_class(OWNER, make_user("student"))
    path = written(tmp_path, classes=f"[{one}, {two}]", open_to_all=None, results_held="true", ip_range='"10.1.0.0/16"',
                   scoring='"all_or_nothing"')
    assert run(config, path, "--owner", OWNER) == 0
    [(number, kind, title, status, roster_only)] = rows(MADE)
    assert (kind, title, status, roster_only) == ("exam", "DSA lab test 1", "draft", True)
    assert rows(f"SELECT opens_at, closes_at, results_held, ip_range::text, scoring FROM lab_sessions "  # noqa: S608
                f"WHERE lab_session_id = {number}") == [
        (datetime(2099, 1, 15, 4, 30, tzinfo=UTC), datetime(2099, 1, 15, 6, 30, tzinfo=UTC), True, "10.1.0.0/16",
         "all_or_nothing")]
    out = capsys.readouterr()
    [(name, _), (other, _)] = rows(f"SELECT name, class_id FROM classes WHERE class_id IN ({one}, {two}) "  # noqa: S608
                                   "ORDER BY class_id")
    assert f"Added evaluation {number}, DSA lab test 1, as a draft" in out.out and out.err == ""
    assert f"{name} (2 students), {other} (1 student)" in out.out and "2099-01-15" in out.out and "2 h" in out.out
    assert "problem 12" in out.out and "100 points" in out.out and f"--publish {number} --owner {OWNER}" in out.out
    assert run(config, "--publish", str(number), "--owner", OWNER) == 0
    assert f"Evaluation {number}, DSA lab test 1, is published" in capsys.readouterr().out
    assert [row[3] for row in rows(MADE)] == ["published"]
    assert run(config, "--publish", str(number), "--owner", OWNER) == 0  # a repeat changes nothing


def test_open_to_all_is_said_and_a_practice_evaluation_needs_no_window(config: Config, tmp_path: Path,
                                                                       capsys: pytest.CaptureFixture[str]):
    path = written(tmp_path, kind='"practice"', opens_at=None, closes_at=None, open_to_all=None, duration_s="3600",
                   problems="[{id = 13, points = 50}]")
    assert run(config, path, "--owner", OWNER.lower()) == 0  # as everywhere, whatever its capitals
    out = capsys.readouterr().out
    assert "open to all students" in out and "60 min from each start" in out
    assert [row[1] for row in rows(MADE)] == ["practice"]


BAD: Final[dict[str, tuple[dict[str, str | None], str]]] = {  # the change, what the line says
    "no kind": ({"kind": None}, "kind: is missing"),
    "a setting that is none": ({"timelimit": "3"}, "'timelimit' is no setting"),
    "a title that is a number": ({"title": "7"}, "title: must be a text"),
    "a start without its offset": ({"opens_at": "2099-01-15T10:00:00"}, "opens_at: needs its offset from UTC"),
    "a start that is a date": ({"opens_at": "2099-01-15"}, "opens_at: must be a date and time"),
    "a start in quotes": ({"opens_at": '"10 am"'}, "opens_at: must be a date and time"),
    "a year that is a slip": ({"opens_at": "3027-01-15T10:00:00+05:30", "closes_at": "3027-01-15T12:00:00+05:30"},
                              "opens_at: must be in the years 2000 to 2100"),
    "the last year there is": ({"opens_at": "9999-12-31T20:00:00-05:30", "closes_at": "9999-12-31T23:59:59-05:30"},
                               "opens_at: must be in the years 2000 to 2100"),
    "an exam of a day": ({"closes_at": "2099-01-16T10:00:00+05:30"}, "closes_at: must come at most 6 hours"),
    "no classes and not open to all": ({"open_to_all": None}, "classes: must name the classes"),
    "open to all in quotes": ({"open_to_all": '"yes"'}, "open_to_all: must be true or false"),
    "a class of somebody else": ({"classes": "[999999]"}, "classes: has no class 999999 of yours"),
    "a class that is a name": ({"classes": '["5A"]'}, "classes: must be a list of class numbers"),
    "classes that are no list": ({"classes": "3"}, "classes: must be a list of class numbers"),
    "a class beyond every number": ({"classes": "[99999999999999999999]"}, "classes: must be a list of class numbers"),
    "languages that are no list": ({"languages": '"c"'}, "languages: must be a list"),
    "a language that is none": ({"languages": '["rust"]'}, "languages: must be one or more of"),
    "problems that are numbers": ({"problems": "[12]"}, "problems: must be a list"),
    "a problem without points": ({"problems": "[{id = 12}]"}, "problems: must be a list"),
    "a problem with more": ({"problems": "[{id = 12, points = 1, bonus = 2}]"}, "problems: must be a list"),
    "points that are true": ({"problems": "[{id = 12, points = true}]"}, "problems: must be a list"),
    "too many points": ({"problems": "[{id = 12, points = 100000000}]"}, "problems: must give problem 12"),
    "the bank's problem in an exam": ({"problems": "[{id = 13, points = 1}]"}, "problems: "),
    "the same problem twice": ({"problems": "[{id = 12, points = 1}, {id = 12, points = 2}]"}, "problems: must be 1 to"),
    "no TOML": ({"title": "DSA"}, "cannot be read"),
    "lists too deep": ({"classes": "[" * 20000}, "cannot be read"),
}


@pytest.mark.parametrize("name", list(BAD))
def test_a_mistake_is_named_and_nothing_is_written(config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                    name: str):
    changes, said = BAD[name]
    assert run(config, written(tmp_path, **changes), "--owner", OWNER) == 2
    out = capsys.readouterr()
    assert said in out.err and "Nothing was added" in out.err and out.err.count("\n") == 1 and out.out == ""
    assert rows(MADE) == [] and rows("SELECT count(*) FROM evaluation_problems WHERE lab_session_id > 8") == [(0,)]


def test_a_file_that_is_none_is_refused_before_it_is_read_whole(config: Config, tmp_path: Path,
                                                                capsys: pytest.CaptureFixture[str],
                                                                monkeypatch: pytest.MonkeyPatch):
    """64 KiB at most (the plan's section 5). Catches a parse of whatever size."""
    parsed: list[int] = []
    real = script.tomllib.loads

    def counted(text: str) -> Any:
        parsed.append(len(text))
        return real(text)

    monkeypatch.setattr(script.tomllib, "loads", counted)
    large = tmp_path / "large.toml"
    large.write_bytes(b"#" * (64 * 1024 + 1))
    latin = tmp_path / "latin.toml"
    latin.write_bytes(b'title = "caf\xe9"\n')
    for path, said in ((large, "more than 64 KiB"), (latin, "not UTF-8"), (tmp_path / "none.toml", "cannot be read"),
                       (tmp_path, "cannot be read")):
        assert run(config, str(path), "--owner", OWNER) == 2
        assert said in capsys.readouterr().err
    assert parsed == []


def test_only_its_teacher_publishes_it_and_only_what_can_be_sat(config: Config, tmp_path: Path,
                                                                capsys: pytest.CaptureFixture[str]):
    assert run(config, written(tmp_path), "--owner", OWNER) == 0
    [(number, *_)] = rows(MADE)
    capsys.readouterr()
    assert run(config, "--publish", str(number), "--owner", make_user("faculty")) == 2
    out = capsys.readouterr()
    assert f"no evaluation {number} of" in out.err and "Nothing was published" in out.err and out.out == ""
    past = written(tmp_path, opens_at="2020-01-15T10:00:00+05:30", closes_at="2020-01-15T12:00:00+05:30")
    assert run(config, past, "--owner", OWNER) == 0
    assert "has passed already" in capsys.readouterr().out  # said at once, not only when it is published
    assert run(config, "--publish", str(number + 1), "--owner", OWNER) == 2
    assert "Nothing was published" in capsys.readouterr().err


def test_a_student_owns_none_and_a_foreign_problem_is_refused(config: Config, tmp_path: Path,
                                                              capsys: pytest.CaptureFixture[str]):
    assert run(config, written(tmp_path), "--owner", "01FE24BCS901") == 2
    assert "is not a faculty member" in capsys.readouterr().err
    foreign = make_problem(1)
    assert run(config, written(tmp_path, problems=f"[{{id = {foreign}, points = 1}}]"), "--owner", OWNER) == 2
    assert f"problems: has no problem {foreign} of yours" in capsys.readouterr().err


@pytest.mark.parametrize("args", [[], ["exam.toml"], ["exam.toml", "--publish", "7", "--owner", OWNER],
                                  ["--publish", "seven", "--owner", OWNER], ["--owner", OWNER]])
def test_a_call_that_says_nothing_or_two_things_is_refused(args: list[str], capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as ended:
        script.main(args, env={})
    assert ended.value.code == 2 and "usage" in capsys.readouterr().err


def test_the_password_of_the_database_is_never_printed(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """D-137."""
    close_pool()
    path = written(tmp_path)
    for url, code in (("postgresql://orch_app:s3cret@127.0.0.1:1/orch", 1), ("postgresql://orch_app:s3cret@[bad", 2)):
        for args in ([path, "--owner", OWNER], ["--publish", "7", "--owner", OWNER]):
            assert script.main(args, env={"DATABASE_URL": url, "DATA_DIR": str(tmp_path)}) == code
            out = capsys.readouterr()
            assert "s3cret" not in out.out + out.err and out.err.count("\n") == 1


def test_an_end_nobody_can_know_is_said(config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                        monkeypatch: pytest.MonkeyPatch):
    """The COMMIT's answer was lost. Catches "nothing was added" said of a draft that is there."""
    real = script.create

    def lost(*args: Any) -> int:
        real(*args)
        raise script.psycopg.OperationalError("the connection was lost")

    monkeypatch.setattr(script, "create", lost)
    assert run(config, written(tmp_path), "--owner", OWNER) == 1
    said = capsys.readouterr().err
    assert "Nothing was added" not in said and "a draft that nobody can join" in said and len(rows(MADE)) == 1


def test_a_title_the_console_cannot_show_is_no_error(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Windows redirects to a file in its own code page. Catches an exit 1 for an exam that was added."""
    import io
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252", write_through=True))
    assert run(config, written(tmp_path, title='"ಪರೀಕ್ಷೆ 1"'), "--owner", OWNER) == 0
    assert b"Added evaluation" in raw.getvalue()
