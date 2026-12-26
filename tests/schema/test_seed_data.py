"""Test case files of problem 12 under seed_data/ (plan 4.3, last paragraph; slice A-3), and the statements and samples
of problems 12 and 13 (D-93; slice E1-4), whose row and cases E2-8 adds for 13.

Input: a count N on the first line, then N integers. Expected output: their sum, or for problem 13 their maximum.
"""
from pathlib import Path

import pytest

from app.e1_execution import problems

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "seed_data"
CASES = SEED / "problems" / "12"
NAMES = [f"{n:02d}" for n in range(1, 11)]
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


def test_cases_cover_the_edges():
    """Catches a case set that a program summing into an int, or never seeing N = 1 or a
    negative number, would pass. Every value fits in int32, so reading with %d stays correct."""
    cases = [_numbers(name) for name in NAMES]
    assert all(value in INT32 for numbers in cases for value in numbers), "a value outside int32"
    assert any(len(numbers) == 1 for numbers in cases), "no case with N = 1"
    assert any(value < 0 for numbers in cases for value in numbers), "no negative number"
    assert any(sum(numbers) not in INT32 for numbers in cases), "no sum that needs 64 bits"


def test_seed_paths_name_the_case_files(owner_tx):
    """Catches drift between db/seed.sql and the files, such as 1.in against 01.in, and stray files."""
    rows = owner_tx.all("SELECT input_path, expected_path FROM test_cases WHERE problem_id = 12")
    paths = sorted(path for row in rows for path in row)
    assert len(paths) == 20
    shown = {CASES / "statement.md", CASES / "samples"}  # what a student sees, no case (D-93)
    assert shown <= set(CASES.iterdir())
    assert sorted(f.relative_to(SEED).as_posix() for f in CASES.iterdir() if f not in shown) == paths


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
        assert all((folder / "samples" / f"{n}.in").read_bytes() != case.read_bytes() for case in CASES.glob("*.in"))
    text = statement.decode()
    assert "1 to 1,000" in text and "-2,147,483,648 to 2,147,483,647" in text
    assert "\u2013" not in text and "\u2014" not in text and "\r" not in text


def test_problem_12_warns_that_the_sum_needs_64_bits():
    """Catches a statement that lets a student meet the overflow of cases 7, 8 and 10 without a word or a sample."""
    statement, samples = problems.read_shown(CASES)
    assert b"32 bits" in statement
    assert any(int(expected) not in INT32 for _, expected in samples)
