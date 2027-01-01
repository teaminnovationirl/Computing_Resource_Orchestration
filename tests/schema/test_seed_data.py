"""Test case files of problems 12 and 13 under seed_data/ (plan 4.3, last paragraph; slices A-3 and E2-8), their statements
and samples (D-93; slice E1-4), and the demo's evaluations 7 and 8 (E2-8).

Input: a count N on the first line, then N integers. Expected output: their sum, or for problem 13 their maximum.
"""
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from app.e1_execution import problems
from tests.helpers import TempDb, load_seed

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "seed_data"
CASES = SEED / "problems" / "12"
CASES_13 = SEED / "problems" / "13"
NAMES = [f"{n:02d}" for n in range(1, 11)]
NAMES_13 = NAMES[:5]
INT32 = range(-2**31, 2**31)


def _numbers(name: str, folder: Path = CASES) -> list[int]:
    """The integers of NN.in after the count, once the count and the line endings check out."""
    data = (folder / f"{name}.in").read_bytes()
    assert b"\r" not in data and data.endswith(b"\n"), f"{name}.in: LF line endings, newline at the end"
    count, _, rest = data.decode("ascii").partition("\n")
    numbers = [int(token) for token in rest.split()]
    assert int(count) == len(numbers) >= 1, f"{name}.in: N on line 1 must equal the count that follows"
    return numbers


@pytest.mark.parametrize("name", NAMES)
def test_expected_output_is_the_sum(name):
    """Catches a wrong expected answer, and a CRLF file that turns every right answer into WA."""
    assert (CASES / f"{name}.out").read_bytes() == f"{sum(_numbers(name))}\n".encode("ascii")


@pytest.mark.parametrize("name", NAMES_13)
def test_expected_output_of_problem_13_is_the_maximum(name):
    assert (CASES_13 / f"{name}.out").read_bytes() == f"{max(_numbers(name, CASES_13))}\n".encode("ascii")


def test_the_cases_of_problem_13_cover_the_edges():
    """Catches a case set that a maximum begun at 0, one that skips the first or the last reading, or one that takes N = 1
    or N = 1,000 for granted would pass; every value stays within what the statement promises."""
    cases = [_numbers(name, CASES_13) for name in NAMES_13]
    assert all(value in INT32 for numbers in cases for value in numbers), "a value outside int32"
    assert {1, 1000} <= {len(numbers) for numbers in cases}, "no case with N = 1 or N = 1,000"
    assert any(max(numbers) < 0 and len(numbers) > 1 for numbers in cases), "no case with every reading below zero"
    assert any(max(numbers[:-1], default=numbers[-1]) < numbers[-1] for numbers in cases), "the last is never the highest"
    assert any(max(numbers[1:], default=numbers[0]) < numbers[0] for numbers in cases if len(numbers) > 1), "nor the first"
    assert {INT32[0], INT32[-1]} <= {value for numbers in cases for value in numbers}, "the ends of the range are missing"


def test_cases_cover_the_edges():
    """Catches a case set that a program summing into an int, or never seeing N = 1 or a
    negative number, would pass. Every value fits in int32, so reading with %d stays correct."""
    cases = [_numbers(name) for name in NAMES]
    assert all(value in INT32 for numbers in cases for value in numbers), "a value outside int32"
    assert any(len(numbers) == 1 for numbers in cases), "no case with N = 1"
    assert any(value < 0 for numbers in cases for value in numbers), "no negative number"
    assert any(sum(numbers) not in INT32 for numbers in cases), "no sum that needs 64 bits"


@pytest.mark.parametrize(("problem_id", "files"), [(12, 20), (13, 10)])
def test_seed_paths_name_the_case_files(owner_tx, problem_id, files):
    """Catches drift between db/demo.sql and the files, such as 1.in against 01.in, and stray files."""
    folder = SEED / "problems" / str(problem_id)
    rows = owner_tx.all("SELECT input_path, expected_path FROM test_cases WHERE problem_id = %s", (problem_id,))
    paths = sorted(path for row in rows for path in row)
    assert len(paths) == files
    shown = {folder / "statement.md", folder / "samples"}  # what a student sees, no case (D-93)
    assert shown <= set(folder.iterdir())
    assert sorted(f.relative_to(SEED).as_posix() for f in folder.iterdir() if f not in shown) == paths


@pytest.mark.parametrize(("problem_id", "answer"), [(12, sum), (13, max)])
def test_the_statement_and_two_samples_are_what_a_student_can_trust(problem_id, answer):
    """Catches a sample whose answer is wrong (a student would search for a bug in a right program), one that is a
    hidden case given away, a value outside the limits the statement promises, and a file add_problem.py would refuse."""
    folder = SEED / "problems" / str(problem_id)
    statement, samples = problems.read_shown(folder)
    assert len(samples) == 2 and sorted(path.name for path in (folder / "samples").iterdir()) == [
        "1.in", "1.out", "2.in", "2.out"]
    for n in ("1", "2"):
        numbers = _numbers(n, folder / "samples")
        assert 1 <= len(numbers) <= 1000 and all(value in INT32 for value in numbers)
        assert (folder / "samples" / f"{n}.out").read_bytes() == f"{answer(numbers)}\n".encode("ascii")
        assert all((folder / "samples" / f"{n}.in").read_bytes() != case.read_bytes() for case in folder.glob("*.in"))
    text = statement.decode()
    assert "1 to 1,000" in text and "-2,147,483,648 to 2,147,483,647" in text
    assert "\u2013" not in text and "\u2014" not in text and "\r" not in text


def test_problem_12_warns_that_the_sum_needs_64_bits():
    """Catches a statement that lets a student meet the overflow of cases 7, 8 and 10 without a word or a sample."""
    statement, samples = problems.read_shown(CASES)
    assert b"32 bits" in statement
    assert any(int(expected) not in INT32 for _, expected in samples)


def _count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()
    assert row is not None
    return row[0]


def test_a_new_install_has_the_workload_types_and_nobody_in_it(db: TempDb):
    """E4-10 (D-377): a college's server starts without an account whose password is in the repository, without a demo
    session or problem; its capacity comes from scripts/capacity.py."""
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        conn.execute((ROOT / "db" / "seed.sql").read_bytes())
        assert _count(conn, "workload_types") == 7
        # A Submit in the bank waits like any Run (PRODUCT_SPEC section 15): class 1 and 2 come from a sitting only (E2-8)
        assert conn.execute("SELECT DISTINCT default_need_class FROM workload_types").fetchall() == [(3,)]
        assert {table: _count(conn, table) for table in ("users", "lab_sessions", "problems", "resources")} == {
            "users": 0, "lab_sessions": 0, "problems": 0, "resources": 0}


def test_the_demo_adds_its_people_with_names_and_problems_12_and_13(db: TempDb):
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        load_seed(conn)
        people = conn.execute("SELECT user_id, role, status, name FROM users ORDER BY user_id").fetchall()
        assert [row[:3] for row in people] == [
            ("01FE24BCS901", "student", "active"), ("01FE24BCS902", "student", "active"),
            ("ADM001", "administrator", "active"), ("FAC001", "faculty", "active")]
        assert all(row[3] for row in people)
        assert (_count(conn, "workload_types"), _count(conn, "lab_sessions"), _count(conn, "problems")) == (7, 2, 2)


def test_the_demo_has_a_draft_exam_and_an_open_practice_evaluation(owner_tx):
    """PRODUCT_SPEC section 16's seed. Exam 7 stays a draft, or exam admission would be live on every development server;
    its problem stays private, and practice 8 takes one from the bank."""
    assert owner_tx.all("""
        SELECT s.lab_session_id, s.kind, s.status, s.roster_only, s.duration_s, s.opens_at < clock_timestamp(),
               p.problem_id, p.visibility, ep.position, ep.points,
               (SELECT array_agg(language ORDER BY language) FROM evaluation_languages l WHERE l.lab_session_id = s.lab_session_id)
        FROM lab_sessions s JOIN evaluation_problems ep USING (lab_session_id) JOIN problems p USING (problem_id)
        ORDER BY 1""") == [
        (7, "exam", "draft", False, None, True, 12, "private", 1, 100, ["c", "cpp", "java", "py"]),
        (8, "practice", "published", False, 3600, True, 13, "bank", 1, 100, ["c", "cpp", "java", "py"])]
    assert owner_tx.all("SELECT closes_at = opens_at + interval '6 hours', closes_at >= opens_at + interval '10 years' "
                        "FROM lab_sessions ORDER BY lab_session_id") == [(True, False), (False, True)]
    assert owner_tx.all("SELECT tag FROM problem_tags WHERE problem_id = 13") == [("arrays",)]
