"""R1 (plan 9.9, NFR-03; slice E1-4): the 20 reference programs of bench/r1 for problem 12, judged on real containers.
bench/r1/expected.json says what each must get: the cases that do not pass with their verdicts, "compilation_error", or
"memory_limit" for a job that ends failed. It is derived from the programs by hand, never from a run. The composition
is checked without Docker."""
from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

import pytest

from app.common.db import tx
from app.common.types import Vector
from app.config import Config
from app.e2_scheduling.validation import derived_time_limit_s
from app.e3_allocation.capacity import apply, s0_rows
from tests.e1.rig import Rig
from tests.helpers import ROOT, assert_invariants, make_user

R1: Final = ROOT / "bench" / "r1"
CASES: Final = 10
AT_ONCE: Final = 4
TIME_LIMIT_MS, MEMORY_LIMIT_MIB = 1000, 256  # problem 12's, db/seed.sql
STORED: Final = {".c": "prog.c", ".cpp": "prog.cpp", ".java": "Main.java", ".py": "prog.py"}  # by E2's names (D-76)
NAMES: Final = {"WA": "Wrong Answer", "TLE": "Time Limit Exceeded", "RE": "Runtime Error"}
EXPECTED: Final[dict[str, Any]] = json.loads((R1 / "expected.json").read_bytes())


def _kind(expected: Any) -> str:
    if isinstance(expected, str):
        return expected
    kinds = set(expected.values())
    return "AC" if not kinds else kinds.pop() if len(kinds) == 1 else "several"


def test_r1_is_the_20_programs_of_the_plan():
    """Catches a program without an expected verdict, one that is never judged, and a composition other than plan 9.9's:
    a rate of right verdicts over 20 accepted programs would say nothing."""
    programs = sorted(path.name for path in R1.iterdir() if path.suffix in STORED)
    assert programs == sorted(EXPECTED) and len(programs) == 20
    assert Counter(_kind(expected) for expected in EXPECTED.values()) == {
        "AC": 8, "WA": 4, "TLE": 3, "RE": 2, "compilation_error": 2, "memory_limit": 1}
    assert {Path(name).suffix for name in programs} == set(STORED)


def _problem_12(rig: Rig) -> None:
    """db/seed.sql's problem 12 with its limits and the case files of seed_data."""
    owner = make_user("faculty")
    folder = rig.data / "problems" / "12"
    folder.mkdir()
    with tx("E1") as t:
        t.execute("INSERT INTO problems (problem_id, created_by, title, time_limit_ms, memory_limit_mib) "
                  "VALUES (12, %s, 'Sum of N integers', %s, %s)", (owner, TIME_LIMIT_MS, MEMORY_LIMIT_MIB))
        for n in range(1, CASES + 1):
            t.execute("INSERT INTO test_cases (problem_id, case_no, input_path, expected_path) VALUES (12, %s, %s, %s)",
                      (n, f"problems/12/{n:02d}.in", f"problems/12/{n:02d}.out"))
            for name in (f"{n:02d}.in", f"{n:02d}.out"):
                (folder / name).write_bytes((ROOT / "seed_data" / "problems" / "12" / name).read_bytes())


def _judged(rig: Rig, name: str) -> Any:
    """What the program got, in the words of expected.json, once every part of the job's end agrees with it."""
    stored = STORED[Path(name).suffix]
    job = rig.job("code_eval", stored, (R1 / name).read_text(encoding="utf-8"), problem_id=12,
                  vector=Vector(1000, MEMORY_LIMIT_MIB),
                  time_limit_s=derived_time_limit_s(stored, CASES, TIME_LIMIT_MS, Config()))
    rig.run(job)
    [(_, _, started, end_reason, verdict)] = rig.attempts(job)
    cases = {n: got for n, got, _ in rig.results(job)}
    ended = [state for state, _, _ in rig.reasons(job)][-2:]
    if (started, ended, end_reason, verdict, cases) == (True, ["failed", "released"], "memory_limit", None, {}):
        return "memory_limit"
    if (started, ended, verdict, cases) == (True, ["completed", "released"], "Compilation Error", {}):
        return "compilation_error"
    failed = {str(n): got for n, got in cases.items() if got != "AC"}
    words = f"{NAMES.get(_kind(failed), 'Accepted')} {CASES - len(failed)}/{CASES}"
    if started and ended == ["completed", "released"] and len(cases) == CASES and verdict == words:
        return failed
    return started, ended, end_reason, verdict, cases  # an end that fits no answer: shown as it is


@pytest.mark.docker
def test_the_20_reference_programs_get_their_verdicts(docker_rig: Rig):
    """Catches a wrong verdict on any case, whatever part of the chain gives it: the compiler's flags, a limit, the exit
    code, the comparison, the memory kill, or the class Main check. AT_ONCE programs run side by side, as on a server,
    those that reach their time limits first."""
    _problem_12(docker_rig)
    with tx("E3") as t:  # make_job's helpers would load it at the first job, which here is four at once
        apply(t, s0_rows())
    names = sorted(EXPECTED, reverse=True)
    names.sort(key=lambda name: not name.startswith("tle_"))
    with ThreadPoolExecutor(AT_ONCE) as pool:
        got = dict(zip(names, pool.map(lambda name: _judged(docker_rig, name), names), strict=True))
    wrong = {name: (got[name], EXPECTED[name]) for name in names if got[name] != EXPECTED[name]}
    assert not wrong, f"{len(got) - len(wrong)} of {len(got)} right; got and expected: {wrong}"
    assert_invariants(settled=True)
