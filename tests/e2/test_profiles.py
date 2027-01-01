"""Slice E2-7: PRODUCT_SPEC section 12's profiles and derived limits, Run's request side (section 7) and the python_ml
profile, through validate() and submit() (D-163, D-165, D-166, D-193 to D-197).

The oracle is section 12's table and its worked numbers, and E1's LANGUAGES for the factors, never the code under
test: problem 12 (10 cases of 1,000 ms, 256 MiB) derives 48 s for a Python or a Java Submit and 28 s for C and C++;
a playground Run of 5 inputs derives 90 s in Python, 76 s in Java and 40 s in C and C++. A playground Run has the memory
of one judge slot of the server (D-335, E2-8): S0 has 28 slots of 1,000 millicores, so 117,964 / 28 = 4,213 MiB.
"""
from __future__ import annotations

import builtins
import dataclasses
import io
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import RunInput, SubmitRequest, User, Vector
from app.config import Config
from app.e1_execution import judge
from app.e2_scheduling import E2Service, validation
from app.e2_scheduling.validation import Accepted, Problem, Refs, WorkloadType, derived_time_limit_s, validate
from scripts.capacity import Row, apply
from tests.helpers import TempDb, assert_invariants

Spool = Callable[[bytes], Path]

DEFAULTS = Config()
TYPES = {"code_eval": WorkloadType(3, 300), "code_run": WorkloadType(3, 300), "python_ml": WorkloadType(3, 3600),
         "cpu_bound": WorkloadType(3, 600)}
PROBLEM_12 = Problem(time_limit_ms=1000, memory_limit_mib=256, cases=10)
S0 = Refs(types=TYPES, problem=PROBLEM_12, sitting=None, cpu_max=28800, ram_max=117964, vram_max=14745)
C_SOURCE = b"int main(void) { return 0; }\n"
SUBMIT = SubmitRequest("code_eval", problem_id=12, source_name="a.c")
RUN = SubmitRequest("code_run", source_name="a.py")
ML = SubmitRequest("python_ml", source_name="train.py")
STUDENT = User("01FE24BCS901", "student")


def change(req: SubmitRequest, /, **fields: Any) -> SubmitRequest:
    return dataclasses.replace(req, **fields)


def refusal(req: SubmitRequest, source: Path, refs: Refs = S0, config: Config = DEFAULTS) -> tuple[str | None, str]:
    with pytest.raises(ApiError) as caught:
        validate(req, source, refs, config)
    assert caught.value.status == 400
    return caught.value.field, caught.value.error


# ---- the table and the formula of section 12 ------------------------------------------------------------------

@pytest.mark.parametrize(("stored", "inputs", "per_input_ms", "expected"), [
    ("prog.py", 10, 1000, 48), ("Main.java", 10, 1000, 48), ("prog.c", 10, 1000, 28), ("prog.cpp", 10, 1000, 28),
    ("prog.py", 5, 5000, 90), ("Main.java", 5, 5000, 76), ("prog.c", 5, 5000, 40), ("prog.cpp", 5, 5000, 40)],
    ids=["submit py", "submit java", "submit c", "submit cpp", "run py", "run java", "run c", "run cpp"])
def test_the_derived_limits_are_section_12s_numbers(stored: str, inputs: int, per_input_ms: int, expected: int):
    """Catches a step left out (Java compiles and checks class Main: two COMPILE_TIMEOUT_S), the factor applied once
    instead of per input, EXEC_ALLOWANCE_S not counted per command, the ceiling taken before the sum, or the 2 s
    missing: each changes at least one of the eight numbers of section 12."""
    assert derived_time_limit_s(stored, inputs, per_input_ms, DEFAULTS) == expected


def test_the_factors_and_steps_are_e1s():
    """Catches E2's copy drifting from E1's LANGUAGES (no engine imports another): a job would get a time limit that
    does not hold E1's per-case limits. Java alone has the second step, the check that class Main runs (D-146)."""
    assert validation.TIME_FACTOR == {name: language.time_factor for name, language in judge.LANGUAGES.items()}
    assert validation.COMPILE_STEPS == {name: 2 if name == judge.JAVA else 1 for name in judge.LANGUAGES}
    assert set(validation.RUN_PROFILES) == set(judge.LANGUAGES)


@pytest.mark.parametrize(("req", "inputs", "expected"), [
    (SUBMIT, 0, Accepted(3, "prog.c", Vector(1000, 256, 0), 28)),
    (change(SUBMIT, source_name="Main.java"), 0, Accepted(3, "Main.java", Vector(1000, 256, 0), 48)),
    (change(RUN, source_name="a.c"), 0, Accepted(3, "prog.c", Vector(1000, 4213, 0), 18)),
    (change(RUN, source_name="a.cpp"), 0, Accepted(3, "prog.cpp", Vector(1000, 4213, 0), 18)),
    (change(RUN, source_name="Main.java"), 0, Accepted(3, "Main.java", Vector(1000, 4213, 0), 34)),
    (RUN, 0, Accepted(3, "prog.py", Vector(1000, 4213, 0), 28)),
    (change(RUN, problem_id=12, source_name="a.c"), 0, Accepted(3, "prog.c", Vector(1000, 256, 0), 14)),
    (change(RUN, problem_id=12, source_name="Main.java"), 0, Accepted(3, "Main.java", Vector(1000, 384, 0), 26)),
    (change(RUN, problem_id=12), 5, Accepted(3, "prog.py", Vector(1000, 512, 0), 30)),
    (ML, 0, Accepted(3, "prog.py", Vector(2000, 4096, 0), 1800)),
    (change(ML, ml_profile="cpu"), 0, Accepted(3, "prog.py", Vector(2000, 4096, 0), 1800)),
    (change(ML, ml_profile=""), 0, Accepted(3, "prog.py", Vector(2000, 4096, 0), 1800)),
    (change(ML, ml_profile="gpu"), 0, Accepted(3, "prog.py", Vector(2000, 8192, 6144), 1800)),
], ids=["submit c", "submit java", "run c", "run cpp", "run java", "run py", "run in problem 12, c",
        "run in problem 12, java", "run in problem 12, 5 inputs",
        "python_ml", "python_ml cpu", "python_ml empty", "python_ml gpu"])
def test_a_field_not_sent_takes_the_profile(spool: Spool, req: SubmitRequest, inputs: int, expected: Accepted):
    """Section 12's table: a Submit gets JUDGE_CPU_MILLICORES and its problem's memory, a Run its language's profile
    (one input when none is sent: 1 x 5 s x the factor), and in the playground D-335's memory, python_ml the CPU
    profile unless ml_profile is gpu; each time limit is derived. Catches a profile taken from the wrong language or
    type, and a Run's inputs not counted."""
    entries = tuple(RunInput(spool(b"1\n"), k if k <= 2 else None) for k in range(1, inputs + 1))
    assert validate(change(req, inputs=entries), spool(C_SOURCE), S0, DEFAULTS) == expected


@pytest.mark.parametrize(("cpu_max", "ram_max", "judge_cpu", "expected"), [
    (28800, 117964, 1000, [4213, 4213, 512]), (3600, 7372, 1000, [2457, 2457, 512]),
    (28800, 11200, 1000, [400, 512, 512]), (28800, 11200, 2000, [800, 800, 512]), (1900, 7372, 1000, [7372, 7372, 512])],
    ids=["S0", "4 cores and 8 GiB", "400 MiB a slot", "slots of 2 cores", "one slot"])
def test_a_playground_run_has_the_memory_of_a_judge_slot_and_never_less_than_its_profile(
        spool: Spool, cpu_max: int, ram_max: int, judge_cpu: int, expected: list[int]):
    """D-335: the playground is where students try large arrays, so a C and a Python Run there get the server's memory
    per judge slot. Catches the memory of the whole server, a share smaller than the profile (Python's 512 MiB), a slot
    taken as one core, and the same memory for a Run of a problem, which keeps its profile (the owner's choice F)."""
    refs = dataclasses.replace(S0, cpu_max=cpu_max, ram_max=ram_max)
    config = Config(judge_cpu_millicores=judge_cpu)
    runs = (change(RUN, source_name="a.c"), RUN, change(RUN, problem_id=12))
    assert [validate(run, spool(C_SOURCE), refs, config).vector.ram_mib for run in runs] == expected


# ---- reviewer item 3: above the profile or not an integer -------------------------------------------------------

PROFILED = [(SUBMIT, (1000, 256, 0, 28)), (RUN, (1000, 4213, 0, 28)), (ML, (2000, 4096, 0, 1800))]
FIELDS = ["cpu_millicores", "ram_mib", "vram_mib", "time_limit_s"]
LOWS = {"cpu_millicores": 100, "ram_mib": 64, "vram_mib": 0, "time_limit_s": 1}


@pytest.mark.parametrize(("req", "profile"), PROFILED, ids=["code_eval", "code_run", "python_ml"])
@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("kind", ["above", "float", "text", "bool"])
def test_a_field_above_its_profile_or_not_an_integer_is_named(spool: Spool, req: SubmitRequest,
                                                              profile: tuple[int, ...], field: str, kind: str):
    """Reviewer item 3: 400 {field, error}, never a 500 and never another field. Catches a value sent above the
    profile let through (the job would hold more than section 12 gives it), and a float or a bool taken as the
    integer it compares equal to (invariant 7)."""
    high = profile[FIELDS.index(field)]
    value = {"above": high + 1, "float": float(high), "text": str(high), "bool": True}[kind]
    span = f"{LOWS[field]}" if high == LOWS[field] else f"{LOWS[field]} to {high}"
    expected = (f"must be {span} (the profile for {req.workload_type})" if kind == "above"
                else "must be an integer")
    assert refusal(change(req, **{field: value}), spool(C_SOURCE)) == (field, expected)


@pytest.mark.parametrize(("req", "profile"), PROFILED, ids=["code_eval", "code_run", "python_ml"])
def test_a_value_sent_within_the_profile_is_the_jobs(spool: Spool, req: SubmitRequest, profile: tuple[int, ...]):
    """The job gets the value sent (section 12), down to today's minima; catches the profile kept instead."""
    lows = (100, 64, 0, 1)
    sent = change(req, **dict(zip(FIELDS, lows, strict=True)))
    assert validate(sent, spool(C_SOURCE), S0, DEFAULTS).vector == Vector(*lows[:3])
    assert validate(sent, spool(C_SOURCE), S0, DEFAULTS).time_limit_s == 1
    assert profile  # the parametrisation's profile is the bound of the test above


def job_row(job_id: int) -> tuple[Any, ...]:
    with tx("E2") as cur:
        row = cur.execute("SELECT cpu_millicores, ram_mib, vram_mib, time_limit_s FROM jobs WHERE job_id = %s",
                          (job_id,)).fetchone()
    assert row is not None
    return tuple(row)


def test_the_job_row_and_its_queue_entry_hold_the_values_used(e2: E2Service, seeded: TempDb, spool: Spool):
    """Reviewer item 3: an absent field is inserted as its profile, a sent one as sent, and the queue entry that
    admission allocates carries the same vector. Catches the request's None inserted (a NOT NULL failure, a 500)
    and a queue entry built from the request instead of the row."""
    profiled = e2.submit(STUDENT, SUBMIT, spool(C_SOURCE))
    sent = e2.submit(User("01FE24BCS902", "student"),
                     change(SUBMIT, cpu_millicores=500, ram_mib=128, vram_mib=0, time_limit_s=10), spool(C_SOURCE))
    assert [job_row(profiled.job_id), job_row(sent.job_id)] == [(1000, 256, 0, 28), (500, 128, 0, 10)]
    assert [entry.vector for entry in e2.queue.in_fifo_order()] == [Vector(1000, 256, 0), Vector(500, 128, 0)]
    assert_invariants(settled=True)


# ---- Must 1: a profile larger than this server --------------------------------------------------------------------

@pytest.mark.parametrize(("req", "refs", "expected"), [
    (change(ML, ml_profile="gpu"), dataclasses.replace(S0, vram_max=3686),
     ("vram_mib", "must be 0 to 3686 (allocatable maximum of the largest GPU)")),
    (RUN, dataclasses.replace(S0, ram_max=460), ("ram_mib", "must be 64 to 460 (allocatable maximum)")),
    (SUBMIT, dataclasses.replace(S0, cpu_max=900), ("cpu_millicores", "must be 100 to 900 (allocatable maximum)")),
    (RUN, dataclasses.replace(S0, cpu_max=900), ("cpu_millicores", "must be 100 to 900 (allocatable maximum)")),
    (RUN, dataclasses.replace(S0, types={**TYPES, "code_run": WorkloadType(3, 20)}),
     ("time_limit_s", "must be 1 to 20 (maximum for code_run)")),
], ids=["gpu profile on a 4 GiB card", "run profile on 512 MiB", "judge cpu on 1 core", "a run on less than a slot",
        "playground over the max"])
def test_a_profile_larger_than_this_server_is_refused_naming_the_field(spool: Spool, req: SubmitRequest, refs: Refs,
                                                                       expected: tuple[str, str]):
    """Must 1 (D-195): a field not sent takes its profile, and the profile too must fit the server. Catches a job
    queued that no capacity can ever admit (it would wait, or be cancelled at the head as oversized, D-116)."""
    assert refusal(req, spool(C_SOURCE), refs) == expected


def test_a_resources_row_smaller_than_a_profile_refuses_the_submit(e2: E2Service, seeded: TempDb, spool: Spool,
                                                                   tmp_path: Path):
    """Must 1 on the database: after capacity.apply of a host with one GPU of 4 GiB, a GPU python_ml job, and of a
    host with 512 MiB of RAM, a Python Run, each sending nothing, are refused by the field their profile overflows;
    no job, no payload, and the uploads stay in the spool for E4-3."""
    cases = [([Row("cpu", None, 32000), Row("ram", None, 131072), Row("gpu", 0, 4096)], change(ML, ml_profile="gpu"),
              ("vram_mib", "must be 0 to 3686 (allocatable maximum of the largest GPU)")),
             ([Row("cpu", None, 32000), Row("ram", None, 512)], RUN, ("ram_mib", "must be 64 to 460 (allocatable maximum)"))]
    for rows, req, expected in cases:
        with tx("E3") as cur:
            apply(cur, rows)
        with pytest.raises(ApiError) as caught:
            e2.submit(STUDENT, req, spool(b"print(1)\n"))
        assert (caught.value.status, caught.value.field, caught.value.error) == (400, *expected)
    with tx("E2") as cur:
        assert cur.execute("SELECT count(*) FROM jobs").fetchone() == (0,)
    assert not (tmp_path / "payloads").exists() and len(list((tmp_path / "spool").iterdir())) == 2
    assert_invariants(settled=True)


# ---- the guard: a problem above its type's maximum ------------------------------------------------------------------

def test_a_job_whose_own_limit_passes_its_types_maximum_is_refused_by_problem_id(spool: Spool):
    """The guard of D-201: Java's second compile step makes its limit the larger one for a short problem, here one
    case of 100 ms (Java 24 s, Python 14 s), so under a maximum of 21 s a Java Submit is refused and a Python one is
    not. A problem of 100 cases of 60 s passes code_eval's 300 s in every language, and code_run's with 5 inputs."""
    short = dataclasses.replace(S0, problem=Problem(100, 256, 1), types={**TYPES, "code_eval": WorkloadType(3, 21)})
    assert refusal(change(SUBMIT, source_name="Main.java"), spool(C_SOURCE), short) == (
        "problem_id", "has limits above the maximum for code_eval")
    assert validate(change(SUBMIT, source_name="a.py"), spool(C_SOURCE), short, DEFAULTS).time_limit_s == 14
    huge = dataclasses.replace(S0, problem=Problem(60000, 256, 100))
    assert refusal(SUBMIT, spool(C_SOURCE), huge) == ("problem_id", "has limits above the maximum for code_eval")
    five = tuple(RunInput(spool(b"1\n")) for _ in range(5))
    assert refusal(change(RUN, problem_id=12, inputs=five), spool(C_SOURCE), huge) == (
        "problem_id", "has limits above the maximum for code_run")
    assert validate(change(RUN, problem_id=12), spool(C_SOURCE), huge, DEFAULTS).time_limit_s == 193


# ---- Run's inputs (section 7) and ml_profile ------------------------------------------------------------------------

def test_a_runs_inputs_are_counted_sized_and_numbered(spool: Spool):
    """Catches a sixth input, an input over STDIN_MAX_BYTES, a sample outside a problem or outside 1 to 5 (a bool
    and text included), and an error that names the wrong input: each 400 names input_<k> or sample_<k>."""
    one = RunInput(spool(b"1\n"))
    in_12 = change(RUN, problem_id=12)
    assert refusal(change(RUN, inputs=(one,) * 6), spool(C_SOURCE)) == ("inputs", "must be at most 5 files")
    big = RunInput(spool(b"x" * (DEFAULTS.stdin_max_bytes + 1)))
    assert refusal(change(RUN, inputs=(one, one, big)), spool(C_SOURCE)) == (
        "input_3", f"must be at most {DEFAULTS.stdin_max_bytes} bytes")
    assert refusal(change(RUN, inputs=(one, RunInput(one.path, 1))), spool(C_SOURCE)) == (
        "sample_2", "must be empty without a problem")
    for sample in (0, 6, True, "1"):
        assert refusal(change(in_12, inputs=(RunInput(one.path, sample),)), spool(C_SOURCE)) == (  # type: ignore[arg-type]
            "sample_1", "must be 1 to 5")
    samples = tuple(RunInput(one.path, n) for n in range(1, 6))
    assert validate(change(in_12, inputs=samples), spool(C_SOURCE), S0, DEFAULTS).file_name == "prog.py"
    assert refusal(change(SUBMIT, inputs=(one,)), spool(C_SOURCE)) == ("input_1", "must be empty for code_eval")


@pytest.mark.parametrize(("req", "refs", "expected"), [
    (change(ML, ml_profile="tpu"), S0, ("ml_profile", "must be cpu or gpu")),
    (change(ML, ml_profile="GPU"), S0, ("ml_profile", "must be cpu or gpu")),
    (change(ML, ml_profile="gpu"), dataclasses.replace(S0, vram_max=0), ("ml_profile", "must be cpu (this host has no GPU)")),
    (change(SUBMIT, ml_profile="cpu"), S0, ("ml_profile", "must be empty for code_eval")),
], ids=["tpu", "upper case", "gpu with no GPU", "code_eval"])
def test_ml_profile_is_cpu_or_gpu_and_python_mls_only(spool: Spool, req: SubmitRequest, refs: Refs,
                                                      expected: tuple[str, str]):
    """Section 12: the request may choose the CPU or the GPU profile of python_ml, and gpu needs a GPU row."""
    assert refusal(req, spool(C_SOURCE), refs) == expected


def test_with_no_gpu_python_ml_gets_the_cpu_profile(spool: Spool):
    """Until X-7's import scan chooses (D-197), python_ml without ml_profile has the CPU profile, on any host."""
    no_gpu = dataclasses.replace(S0, vram_max=0)
    assert validate(ML, spool(C_SOURCE), no_gpu, DEFAULTS).vector == Vector(2000, 4096, 0)


# ---- the hostile input budget of Run's inputs (D-156) -----------------------------------------------------------------

@contextmanager
def file_operations(paths: set[str]) -> Iterator[dict[str, int]]:
    """Counts the stats, opens and renames of these paths (compared by name) in the block."""
    names = {Path(path).name for path in paths}
    counts = {"stat": 0, "open": 0, "replace": 0}
    real = {"stat": os.stat, "lstat": os.lstat, "open": builtins.open, "io_open": io.open, "replace": os.replace}

    def ours(path: Any) -> bool:
        return isinstance(path, str | os.PathLike) and Path(os.fspath(path)).name in names

    def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        counts["stat"] += ours(path)
        return real["stat"](path, *args, **kwargs)

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        counts["stat"] += ours(path)
        return real["lstat"](path, *args, **kwargs)

    def opening(path: Any, *args: Any, **kwargs: Any) -> Any:
        counts["open"] += ours(path)
        return real["open"](path, *args, **kwargs)

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        counts["replace"] += ours(src)
        return real["replace"](src, dst, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "stat", stat)
        patch.setattr(os, "lstat", lstat)
        patch.setattr(builtins, "open", opening)
        patch.setattr(io, "open", opening)
        patch.setattr(os, "replace", replace)
        yield counts


def test_inputs_are_counted_before_any_is_touched_and_never_read(e2: E2Service, seeded: TempDb, spool: Spool):
    """The budget of Run inputs (section 21): a sixth input is refused before any input is looked at (0 stats), and
    5 accepted inputs of 1 MiB are sized and moved, never opened: E2 reads no byte of them, renames each once, and
    looks at each a fixed number of times (linear in the count)."""
    inputs = [spool(b"x" * DEFAULTS.stdin_max_bytes) for _ in range(6)]
    with file_operations({str(path) for path in inputs}) as counts:
        with pytest.raises(ApiError) as caught:
            e2.submit(STUDENT, change(RUN, inputs=tuple(map(RunInput, inputs))), spool(b"print(1)\n"))
    assert (caught.value.field, counts) == ("inputs", {"stat": 0, "open": 0, "replace": 0})
    with file_operations({str(path) for path in inputs[:5]}) as counts:
        e2.submit(STUDENT, change(RUN, inputs=tuple(map(RunInput, inputs[:5]))), spool(b"print(1)\n"))
    assert counts["open"] == 0 and counts["replace"] == 5 and counts["stat"] <= 6 * 5
    assert_invariants(settled=True)


def test_malformed_inputs_are_a_400_and_no_path_is_looked_at(spool: Spool):
    """Code review of E2-7: inputs that are not a tuple, and a tuple whose second item is not a RunInput, are refused by
    name before any file is sized, so a path no one checked is never looked at (a missing one was a 500)."""
    assert refusal(change(RUN, inputs=None), spool(C_SOURCE)) == ("inputs", "must be a list of files")  # type: ignore[arg-type]
    unchecked = RunInput(Path("no such file anywhere"))
    assert refusal(change(RUN, inputs=(unchecked, b"7")), spool(C_SOURCE)) == ("input_2", "must be a file")  # type: ignore[arg-type]


def test_a_workload_type_that_is_not_text_is_a_400_for_a_student_too(e2: E2Service, seeded: TempDb, spool: Spool):
    """Code review of E2-7: the per-student check looked the type up in a dict before validation, so an unhashable value
    raised TypeError (a 500) where E2-6 answered 400 workload_type."""
    with pytest.raises(ApiError) as caught:
        e2.submit(STUDENT, change(RUN, workload_type=["code_run"]), spool(b"print(1)\n"))  # type: ignore[arg-type]
    assert (caught.value.status, caught.value.field) == (400, "workload_type")
