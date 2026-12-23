"""Slice C-3 (D-317, D-319): jobs.language, which submit() writes from the stored file's name for every job type, the
benchmark types included. The file names are D-76's and D-151's; a python_ml job's archive is Python."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import get_args

import pytest

from app.common.db import tx
from app.common.types import Language, SubmitRequest, User
from app.e2_scheduling import E2Service
from app.e2_scheduling.validation import LANGUAGE_OF, FileName
from tests.helpers import TempDb, assert_invariants, zip_of

FACULTY = User("FAC001", "faculty")  # the benchmark types are for staff (D-207)
C = b"int main(void) { return 0; }\n"
PY = b"print(1)\n"


def language_of(job_id: int) -> str:
    with tx("E4") as t:
        row = t.execute("SELECT language FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    assert row is not None
    return row[0]


def test_every_stored_file_name_has_its_language():
    """Catches a file name a later slice adds without its language."""
    assert LANGUAGE_OF == {"prog.c": "c", "prog.cpp": "cpp", "Main.java": "java", "prog.py": "py", "payload.zip": "py"}
    assert set(LANGUAGE_OF) == set(get_args(FileName))
    assert set(LANGUAGE_OF.values()) == set(get_args(Language))


@pytest.mark.parametrize("type_code", ["code_eval", "code_run", "cpu_bound", "mem_bound", "gpu_bound", "mixed"])
@pytest.mark.parametrize(("name", "source", "language"), [
    ("a.c", C, "c"), ("a.cpp", C, "cpp"), ("Main.java", C, "java"), ("a.py", PY, "py")])
def test_submit_stores_the_language_of_the_file(e2: E2Service, seeded: TempDb, spool: Callable[[bytes], Path],
                                                type_code: str, name: str, source: bytes, language: str):
    problem = 12 if type_code == "code_eval" else None
    vector = (None, None, None, None) if problem or type_code == "code_run" else (1000, 512, 0, 5)
    job = e2.submit(FACULTY, SubmitRequest(type_code, *vector, problem_id=problem, source_name=name), spool(source))
    assert language_of(job.job_id) == language


def test_a_python_ml_job_is_python_as_a_file_and_as_an_archive(e2: E2Service, seeded: TempDb,
                                                               spool: Callable[[bytes], Path]):
    script = e2.submit(FACULTY, SubmitRequest("python_ml", source_name="train.py"), spool(PY))
    archive = e2.submit(FACULTY, SubmitRequest("python_ml", source_name="model.zip"), spool(zip_of({"main.py": PY})))
    assert [language_of(script.job_id), language_of(archive.job_id)] == ["py", "py"]
    assert_invariants(settled=True)
