"""Slice E2-1, V1 (plan 8.5, NFR-03): 1,000 seeded requests through submit(), 800 well formed and 200
that each break exactly one field. NFR-03 asks for at least 99% right accept and reject decisions; the
rules are deterministic, so every decision must be right, every 201 must carry the baseline's need class
and every refusal must name the broken field. Since E2-8 two in three Submits are made in a sitting, of exam 7
or of practice evaluation 8, and a refusal may be a 404 or a 409 there.

The oracle is written here from the seed and S0, never computed by the code under test.
"""
from __future__ import annotations

import dataclasses
import random
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import SubmitRequest, User
from app.e2_scheduling import E2Service
from app.e2_scheduling.evaluations import publish
from tests.helpers import TempDb, assert_invariants, make_evaluation, make_user, sit, time_passes, zip_of

# db/seed.sql: type -> (default need class, max_time_limit_s); S0 allocatable maxima (context §3).
TYPES = {"code_eval": (3, 300), "cpu_bound": (3, 600), "mem_bound": (3, 600), "gpu_bound": (3, 1800),
         "mixed": (3, 600), "python_ml": (3, 3600)}
SITTING_CLASS = {7: 1, 8: 2}  # db/demo.sql's evaluations: an exam with problem 12, a practice one with problem 13
# PRODUCT_SPEC section 12 (D-165, D-166), by problem or type and extension: (cpu, ram, vram, time) of the profile. A
# field not sent takes the profile's value; one sent must not pass it. Problem 12 (10 cases of 1,000 ms, 256 MiB)
# derives 28 s in C and C++ and 48 s in Java and Python, problem 13 (5 such cases) 20, 36 and 30 s; python_ml sends no
# ml_profile here, so it has the CPU profile.
PROFILES: dict[object, dict[str, tuple[int, int, int, int]]] = {
    12: {"c": (1000, 256, 0, 28), "cpp": (1000, 256, 0, 28), "java": (1000, 256, 0, 48), "py": (1000, 256, 0, 48)},
    13: {"c": (1000, 256, 0, 20), "cpp": (1000, 256, 0, 20), "java": (1000, 256, 0, 36), "py": (1000, 256, 0, 30)},
    "python_ml": {"py": (2000, 4096, 0, 1800), "zip": (2000, 4096, 0, 1800)}}
LOWS = (100, 64, 0, 1)  # cpu, ram, vram, time: today's minima
BENCHMARKS = ("cpu_bound", "mem_bound", "gpu_bound", "mixed")  # faculty's and administrators' (D-207)
CPU_MAX, RAM_MAX, VRAM_MAX = 28800, 117964, 14745
SOURCE_MAX = 65536
FIELDS = ["workload_type", "problem_id", "sitting_id", "time_limit_s", "ram_mib", "vram_mib",
          "cpu_millicores", "source_name", "source"]
USERS = [User("01FE24BCS901", "student"), User("FAC001", "faculty"), User("ADM001", "administrator")]
NOT_UTF8 = b"x = 1  # \xff\n"
TOTAL, BROKEN = 1000, 200


@dataclass(frozen=True)
class Case:
    req: SubmitRequest
    source: Any
    broken: str | None   # the field this case breaks; None when it is well formed
    evaluation: int | None  # a student sends it in a sitting of this one
    status: int          # 201, or what refuses the broken field
    need_class: int      # the class a well-formed case must get


def text(rng: random.Random) -> bytes:
    """A short UTF-8 source, with characters of 1, 2 and 3 bytes."""
    return ("// " + "".join(rng.choice("ab c\u00e9\u20ac;{}") for _ in range(rng.randint(1, 2000))) + "\n").encode()


def well_formed(rng: random.Random) -> tuple[SubmitRequest, bytes, int | None]:
    """A request, its source, and the evaluation in whose sitting it is sent; its sitting_id is filled in then."""
    type_code = rng.choice(sorted(TYPES))
    extensions = ["py", "zip"] if type_code == "python_ml" else ["c", "cpp", "java", "py"]
    extension = rng.choice(extensions)
    stem = rng.choice(["prog", "Solution", "my prog (1)", "../../x", "..\\up", "C:\\work\\main"])
    if extension == "zip":
        source = zip_of({"main.py": text(rng), "data/train.csv": b"x,y\n1,2\n"})
    else:
        source = text(rng)
    evaluation = rng.choice([None, *SITTING_CLASS]) if type_code == "code_eval" else None
    problem_id = None if type_code != "code_eval" else 13 if evaluation == 8 else 12
    profile = PROFILES.get(problem_id or type_code, {}).get(extension)
    if profile is None:
        vector: tuple[int | None, ...] = (rng.randint(100, CPU_MAX), rng.randint(64, RAM_MAX),
                                          rng.choice([0, rng.randint(0, VRAM_MAX)]), rng.randint(1, TYPES[type_code][1]))
    else:  # each field sent within the profile, or left out
        vector = tuple(rng.choice([None, rng.randint(low, high)]) for low, high in zip(LOWS, profile, strict=True))
    return SubmitRequest(type_code, *vector, problem_id=problem_id, source_name=f"{stem}.{extension}"), source, evaluation


def broken(rng: random.Random, req: SubmitRequest, source: bytes, evaluation: int | None, field: str,
           ended: int, foreign: int) -> tuple[SubmitRequest, Any, int]:
    """req and source with field made wrong in one of the ways a client can get it wrong, and the status it gets: 400,
    but 404 for a sitting or a problem that is not the student's there, and 409 for a sitting that has ended."""
    ml = req.workload_type == "python_ml"
    if field == "source":
        extension = req.source_name.rpartition(".")[2]
        if extension == "zip":
            choices: list[Any] = [None, b"", b"PK\x03\x04 broken", zip_of({"train.py": b"1"}),
                                     zip_of({"main.py": b"1", "../x.py": b"1"}), zip_of({"main.py": b"1", "/x": b"1"}),
                                     zip_of({"main.py": b"1"}, ("data/link",)), zip_of({"pkg/main.py": b"1"})]
        elif extension == "java":
            choices = [None, b"", b"x" * (SOURCE_MAX + 1)]
        elif ml:
            choices = [None, b"", NOT_UTF8]
        else:
            choices = [None, b"", b"x" * (SOURCE_MAX + 1), NOT_UTF8]
        return req, rng.choice(choices), 400
    profile = PROFILES.get(req.problem_id or req.workload_type, {}).get(req.source_name.rpartition(".")[2])
    # one past the profile for a profile type, where a missing field is no fault; else one past the server's bound
    cpu, ram, vram, time = profile or (CPU_MAX, RAM_MAX, VRAM_MAX, TYPES[req.workload_type][1])
    missing: list[Any] = [] if profile else [None]
    values: dict[str, list[Any]] = {
        # in a sitting any type but a Run and a Submit is refused too (section 15)
        "workload_type": [None, "", "no_such_type", "CODE_EVAL", 7, *(["python_ml"] if evaluation else [])],
        "problem_id": [None, 999999, "12", True, 12.0] if req.workload_type == "code_eval" else [12, 999999],
        # a student's ended one only with a type that a student may send, and often, since only one in three is
        "sitting_id": [999999, foreign, "7", True, 7.0, *([] if req.workload_type in BENCHMARKS else [ended] * 4)],
        "time_limit_s": [0, -1, time + 1, 5.0, True, *missing],
        "ram_mib": [63, ram + 1, 512.0, "512", *missing],
        "vram_mib": [-1, vram + 1, 0.0, True, *missing],
        "cpu_millicores": [99, cpu + 1, 1000.0, False, *missing],
        "source_name": (["", None, "x.c", "x.java", "x.ZIP", "x.tar.gz"] if ml
                        else ["", None, "x.C", "x.h", "x.zip", "x.c.exe", "x", "x.Py", 5]),
    }
    value, status = rng.choice(values[field]), 400
    if type(value) is int and field == "sitting_id":
        status = 409 if value == ended else 404
    elif value == 999999 and evaluation is not None:
        status = 404
    return dataclasses.replace(req, **{field: value}), source, status


def need_class(req: SubmitRequest, evaluation: int | None) -> int:
    """The baseline rule (context §7, PRODUCT_SPEC section 15): 1 in an exam, 2 in a practice evaluation, else the
    type's default."""
    return TYPES[req.workload_type][0] if evaluation is None else SITTING_CLASS[evaluation]


def test_v1_every_decision_of_1000_requests_is_right(e2: E2Service, seeded: TempDb, tmp_path: Path,
                                                     spool: Callable[[bytes], Path]):
    """Each source travels as a spooled file (D-90); at the end every accepted upload has left the spool for its
    payload folder and every refused one is still there, untouched, for E4-3 to delete."""
    publish(7, "FAC001")
    late, exam = User(make_user("student"), "student"), make_evaluation(opens_s=-60, closes_s=3600)
    ended, foreign = sit(exam, late.user_id), sit(7, make_user("student"))
    time_passes(seeded, exam, 7200)
    rng = random.Random(1042)
    broken_at = set(rng.sample(range(TOTAL), BROKEN))
    cases: list[Case] = []
    for i in range(TOTAL):
        req, source, evaluation = well_formed(rng)
        if i in broken_at:
            field = rng.choice(FIELDS)
            bad_req, bad_source, status = broken(rng, req, source, evaluation, field, ended, foreign)
            cases.append(Case(bad_req, bad_source, field, evaluation, status, 0))
        else:
            cases.append(Case(req, source, None, evaluation, 201, need_class(req, evaluation)))
    assert {case.broken for case in cases} == {None, *FIELDS}  # the batch breaks every field
    assert {case.status for case in cases} == {201, 400, 404, 409}
    assert {case.need_class for case in cases} == {0, 1, 2, 3}

    wrong: list[tuple[int, str | None, str]] = []
    left: dict[Path, bytes] = {}  # the refused uploads, which submit() must leave in the spool
    for i, case in enumerate(cases):
        source = spool(case.source) if isinstance(case.source, bytes) else case.source
        # a new student each time: a student has one active Submit and one python_ml job (section 15); the
        # benchmark types are staff's since D-207, so a student's turn with one goes to faculty; a sitting is a student's
        user, req = USERS[i % len(USERS)], case.req
        if user.role == "student" or case.evaluation is not None:
            user = USERS[1] if req.workload_type in BENCHMARKS else User(make_user("student"), "student")
        if case.broken == "sitting_id":
            user = late if type(req.sitting_id) is int and req.sitting_id == ended else user  # True == 1
        elif case.evaluation is not None:
            req = dataclasses.replace(req, sitting_id=sit(case.evaluation, user.user_id))
        try:
            result = e2.submit(user, req, source)
        except ApiError as refusal:
            if isinstance(source, Path):
                left[source] = case.source
            if (refusal.field, refusal.status) != (case.broken, case.status):
                wrong.append((i, case.broken, f"{refusal.status} {refusal.field}: {refusal.error}"))
            continue
        if case.broken is not None or result.need_class != case.need_class:
            wrong.append((i, case.broken, f"201 need_class {result.need_class}, expected {case.need_class}"))
    accuracy = 1 - len(wrong) / TOTAL
    assert wrong == [], f"accuracy {accuracy:.1%} (NFR-03: at least 99%); first wrong: {wrong[:5]}"

    with tx("E4") as cur:
        row = cur.execute("SELECT count(*) FROM jobs").fetchone()
    assert row == (TOTAL - BROKEN,)
    assert len(list((tmp_path / "payloads").iterdir())) == TOTAL - BROKEN
    assert {path: path.read_bytes() for path in (tmp_path / "spool").iterdir()} == left
    assert_invariants(settled=True)
