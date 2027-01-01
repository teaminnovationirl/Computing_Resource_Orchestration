"""Request checks of submit() (plan 8.1 with D-76, D-79, D-90, D-154, and PRODUCT_SPEC sections 7, 12 and 15 with
D-163, D-165, D-166 and D-193). No database; the only file read is the source it is given, a chunk at a time, and a
Run's inputs are sized, never read.

validate() checks the fields in this order and raises ApiError(status, error, field) at the first that
fails: workload_type, sitting_id, problem_id, the inputs (their count, then input_<k> and sample_<k>
for each), ml_profile, source_name, the Submits left in an exam and the derived limit's guard (both
problem_id), time_limit_s, ram_mib, vram_mib, cpu_millicores, source. The inputs are counted before any
is looked at; source_name comes before the vector fields because the language picks a Run's profile and
every derived time limit, and before source because the name decides how the file is read (D-193). The
status is 400, but in a sitting 404 for a sitting or a problem that is not the student's there, and 409 once
the sitting has ended, is locked or has no Submits left (E2-8). Error texts never repeat what the user sent.
The upper bounds come from Refs, which submit() reads from the database for every request, and from the
profiles of Config.
"""
from __future__ import annotations

import codecs
import io
import os
import re
import stat
import struct
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final, Literal, cast

from app.common.errors import ApiError
from app.common.types import Language, RunInput, SubmitRequest, Vector
from app.config import Config
from app.e2_scheduling.evaluations import EXAM, PRACTICE

FileName = Literal["prog.c", "prog.cpp", "Main.java", "prog.py", "payload.zip"]

ML: Final = "python_ml"
CODE_EVAL: Final = "code_eval"  # a Submit (PRODUCT_SPEC section 7): every hidden case
CODE_RUN: Final = "code_run"    # a Run (section 7, D-163): up to RUN_MAX_INPUTS inputs, output and sample verdicts
INPUTS_FOLDER: Final = "inputs"      # a Run's payload: inputs/<k>.in for k = 1 to n, beside the source (D-194)
INPUTS_LIST: Final = "inputs.json"   # [{"k": 1, "sample": 2}, ...], sample null for a custom input
SAMPLES_MAX: Final = 5  # samples a problem may have (section 6, proposal)
SUBMITS_MAX: Final = 30  # of one problem in one sitting of an exam: what verdicts can leak about its cases (section 19)
SITTING_CLASS: Final[dict[str, int]] = {EXAM: 1, PRACTICE: 2}  # a job's need class by its evaluation's kind (section 15)
TIME_MIN_S: Final = 1
RAM_MIN_MIB: Final = 64          # context §12 and the jobs CHECK
VRAM_MIN_MIB: Final = 0
CPU_MIN_MILLICORES: Final = 100  # plan 8.1 (proposal)
# The extension (after the last dot, lower case only) picks the stored name (D-76).
CODE_FILES: Final[dict[str, FileName]] = {"c": "prog.c", "cpp": "prog.cpp", "java": "Main.java", "py": "prog.py"}
# E1's time factors and compile steps (judge.py's LANGUAGES and main_check_command, D-85, D-146), copied since no
# engine imports another; tests/e2/test_profiles.py compares the copies. They derive every code job's time limit.
TIME_FACTOR: Final[dict[str, int]] = {"prog.c": 1, "prog.cpp": 1, "Main.java": 2, "prog.py": 3}
COMPILE_STEPS: Final[dict[str, int]] = {"prog.c": 1, "prog.cpp": 1, "Main.java": 2, "prog.py": 1}
RUN_PROFILES: Final[dict[str, str]] = {"prog.c": "run_profile_c", "prog.cpp": "run_profile_cpp",
                                       "Main.java": "run_profile_java", "prog.py": "run_profile_py"}
ML_FILES: Final[dict[str, FileName]] = {"py": "prog.py", "zip": "payload.zip"}
# jobs.language of each stored name (D-317); an archive is python_ml's, so Python.
LANGUAGE_OF: Final[dict[FileName, Language]] = {"prog.c": "c", "prog.cpp": "cpp", "Main.java": "java", "prog.py": "py",
                                                "payload.zip": "py"}
UTF8_FILES: Final = frozenset({"prog.c", "prog.cpp", "prog.py"})  # Main.java: extension and size only
UTF8_CHUNK: Final = 1 << 20
ZIP_DIRECTORY_BYTES_PER_ENTRY: Final = 1024  # proposal (D-85): a directory record is 46 bytes plus its names
ZIP_MAX_EXTRA_FIELDS: Final = 16  # of one directory record, a proposal (D-155): real archives have at most 2
# The end record (22 bytes), its comment (at most 65,535) and the zip64 locator and record (20 and 56) all sit
# in the last 65,633 bytes of an archive; the end record is parsed from a copy of the last 128 KiB.
_END_TAIL: Final = 1 << 17
_DRIVE: Final = re.compile(r"[A-Za-z]:")
# What E1's extract_zip() refuses and the directory shows (D-151, D-153). No engine imports another, so E2 has a copy
# of those rules, and tests/e2/test_zip_parity.py runs both engines on the same archives.
ZIP_MAX_DEPTH: Final = 100  # levels of a name
ZIP_MAX_NAME_BYTES: Final = 4096
ZIP_MAX_PART_BYTES: Final = 255
_METHODS: Final = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_ENCRYPTED: Final = 0x1  # a general purpose flag bit
_NOT_READ: Final = 0x20 | 0x40  # patched data and strong encryption: zipfile raises once it opens a file with one
# zipfile's own reader of the end of central directory record (zip64 included), so the bound in _zip()
# applies to exactly the directory that ZipFile() parses next. It is private but has been in zipfile
# since Python 2; it is looked up here, so a Python without it fails at start-up, not on a request.
_END_RECORD: Final = cast(Callable[[BinaryIO], "list[Any] | None"], getattr(zipfile, "_EndRecData"))  # noqa: B009 (not in typeshed, so pyright refuses the attribute)
_END_ENTRIES: Final[int] = getattr(zipfile, "_ECD_ENTRIES_TOTAL")  # noqa: B009 (not in typeshed)
_END_DIRECTORY_SIZE: Final[int] = getattr(zipfile, "_ECD_SIZE")  # noqa: B009 (not in typeshed)
_END_LOCATION: Final[int] = getattr(zipfile, "_ECD_LOCATION")  # noqa: B009 (not in typeshed)
_END_SIGNATURE: Final[int] = getattr(zipfile, "_ECD_SIGNATURE")  # noqa: B009 (not in typeshed)
_CENTRAL_HEADER: Final = b"PK\x01\x02"  # the signature that starts every central directory record
_ZIP64_END: Final = b"PK\x06\x06"  # the signature of the zip64 end record
_ZIP64_END_BYTES: Final = 56 + 20  # the zip64 end record and its locator
_RECORD_BYTES: Final = 46  # of a directory record, before its name, extra fields and comment
_RECORD_LENGTHS: Final = struct.Struct("<28x3H")  # the lengths of those three, in the record
_LOCAL_HEADER_BYTES: Final = 30  # the fixed part of a local file header, which E1 reads at every file's offset
_FIELD: Final = struct.Struct("<2xH")  # the header of one extra field: its number and the length of its data


class _EndCopy(io.BytesIO):
    """The last bytes of an archive, seen at their offsets in the file (D-132). Since the CVE-2025-8291 fix
    (CPython 3.12.12 and 3.13.9) zipfile's end record reader seeks to the absolute offset a zip64 locator
    gives; older readers seek from the end only, which this copy keeps as it was. An offset before the
    copy is a negative seek, so ValueError, and the archive is refused."""

    def __init__(self, data: bytes, start: int) -> None:
        super().__init__(data)
        self._start = start

    def seek(self, pos: int, whence: int = io.SEEK_SET, /) -> int:
        return super().seek(pos - self._start if whence == io.SEEK_SET else pos, whence) + self._start

    def tell(self) -> int:
        return super().tell() + self._start


@dataclass(frozen=True)
class WorkloadType:
    """One workload_types row."""
    default_need_class: int
    max_time_limit_s: int


@dataclass(frozen=True)
class SittingRef:
    """The student's own sitting that a request names, with what its evaluation allows (section 15)."""
    lab_session_id: int
    kind: str                   # "exam" or "practice"
    in_time: bool               # judged by the database: a Submit by when it reached the server (D-392), a Run now
    locked: bool
    languages: tuple[str, ...]  # of its evaluation, as jobs.language has them
    has_problem: bool           # its evaluation holds the problem of the request
    submits: int                # of that problem in this sitting so far; counted for a Submit of an exam only


@dataclass(frozen=True)
class Problem:
    """The problem a request names: its per-case limit, its memory limit (a Submit's ram_mib) and its cases."""
    time_limit_ms: int
    memory_limit_mib: int
    cases: int


@dataclass(frozen=True)
class Refs:
    """What validate() needs from the database, read in one transaction by submit()."""
    types: Mapping[str, WorkloadType]  # every workload_types row by type_code
    problem: Problem | None            # the integer problem_id's problem; None when there is none
    sitting: SittingRef | None         # the user's sitting that sitting_id names; None for an unknown or foreign one
    cpu_max: int                       # total - reserved of the cpu row
    ram_max: int                       # total - reserved of the ram row
    vram_max: int                      # the largest total - reserved of a GPU row; 0 with no GPU row


@dataclass(frozen=True)
class Accepted:
    """What the job gets: its class, its stored file name, and the vector and time limit it is inserted with."""
    need_class: int
    file_name: FileName
    vector: Vector
    time_limit_s: int


@dataclass(frozen=True)
class _Profile:
    vector: Vector
    time_limit_s: int


def validate(req: SubmitRequest, source: object, refs: Refs, config: Config) -> Accepted:
    """Accepted for a request that passes every rule, or ApiError(status, error, field) naming the first field that
    does not. source is the path of the spooled upload (D-90), read only once every other field has passed; any
    value that is not a Path is refused. need_class is 1 in a sitting of an exam, 2 in one of a practice evaluation
    and the workload type's default outside a sitting; the user's role is never read (FR-01).

    code_eval, code_run and python_ml have a profile (PRODUCT_SPEC section 12, D-165): a vector field not sent
    takes the profile's value, and one sent must lie between today's minimum and the profile's. Every value, the
    profile's included, must then fit this server: cpu, ram and vram the allocatable maxima, time_limit_s the type's
    maximum (D-195). The benchmark types send all four, each within today's bounds."""
    type_code, workload = _workload_type(req.workload_type, refs)
    sitting = _sitting(type_code, req.sitting_id, refs)
    problem = _problem(type_code, req.problem_id, sitting, refs)
    inputs = _inputs(type_code, req.inputs, problem, config)
    gpu = _ml_profile(type_code, req.ml_profile, refs)
    file_name = _file_name(type_code, req.source_name, sitting)
    if sitting is not None:
        check_submits(sitting)
    profile = _profile(type_code, file_name, problem, inputs, gpu, refs, config)
    if profile is not None and problem is not None and profile.time_limit_s > workload.max_time_limit_s:
        raise _bad("problem_id", f"has limits above the maximum for {type_code}")  # the guard of D-201
    why = None if profile is None else f"the profile for {type_code}"
    time_limit_s = _resolve("time_limit_s", req.time_limit_s, TIME_MIN_S,
                            None if profile is None else profile.time_limit_s, why,
                            workload.max_time_limit_s, f"maximum for {type_code}")
    ram_mib = _resolve("ram_mib", req.ram_mib, RAM_MIN_MIB, None if profile is None else profile.vector.ram_mib, why,
                       refs.ram_max, "allocatable maximum")
    vram_mib = _resolve("vram_mib", req.vram_mib, VRAM_MIN_MIB, None if profile is None else profile.vector.vram_mib,
                        why, refs.vram_max, "allocatable maximum of the largest GPU",
                        text="must be 0 (this host has no GPU)" if refs.vram_max == 0 else None)
    cpu = _resolve("cpu_millicores", req.cpu_millicores, CPU_MIN_MILLICORES,
                   None if profile is None else profile.vector.cpu_millicores, why, refs.cpu_max, "allocatable maximum")
    _source(source, file_name, type_code == ML, config)
    need_class = workload.default_need_class if sitting is None else SITTING_CLASS[sitting.kind]
    return Accepted(need_class, file_name, Vector(cpu, ram_mib, vram_mib), time_limit_s)


def derived_time_limit_s(file_name: str, inputs: int, per_input_ms: int, config: Config) -> int:
    """PRODUCT_SPEC section 12 (D-166), in integer milliseconds: ceil(steps x COMPILE_TIMEOUT_S + inputs x the
    per-input limit x the language's factor + EXEC_ALLOWANCE_S x (steps + inputs)) + 2, where steps is 2 for Java
    (javac and the check that class Main runs) and 1 otherwise."""
    steps = COMPILE_STEPS[file_name]
    total_ms = (steps * _ms(config.compile_timeout_s) + inputs * per_input_ms * TIME_FACTOR[file_name]
                + _ms(config.exec_allowance_s) * (steps + inputs))
    return -(-total_ms // 1000) + 2


def judge_profile(file_name: FileName, problem: Problem, config: Config) -> tuple[Vector, int]:
    """A Submit's vector and time limit (section 12): JUDGE_CPU_MILLICORES, its problem's memory, and every case. A rejudge
    gets the same, as the problem is by then."""
    return (Vector(config.judge_cpu_millicores, problem.memory_limit_mib, 0),
            derived_time_limit_s(file_name, problem.cases, problem.time_limit_ms, config))


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


def _profile(type_code: str, file_name: FileName, problem: Problem | None, inputs: int, gpu: bool, refs: Refs,
             config: Config) -> _Profile | None:
    """The profile of section 12, None for a benchmark type. A Submit gets JUDGE_CPU_MILLICORES and its problem's
    memory, a Run its language's profile, both a derived time limit over every case or input (a Run without inputs
    runs once, D-194); python_ml the CPU or the GPU profile. A Run in the playground, so without a problem, gets the
    server's memory per judge slot when that is more (D-335): as many of them as the CPU takes at once then fit."""
    if type_code == CODE_EVAL:
        if problem is None:
            raise RuntimeError("a code_eval without its problem reached _profile(): _problem() refuses it")
        return _Profile(*judge_profile(file_name, problem, config))
    if type_code == CODE_RUN:
        cpu, ram = config.profile(RUN_PROFILES[file_name])
        if problem is None:
            ram = max(ram, refs.ram_max // max(1, refs.cpu_max // config.judge_cpu_millicores))
        per_input_ms = problem.time_limit_ms if problem is not None else _ms(config.playground_input_s)
        return _Profile(Vector(cpu, ram, 0), derived_time_limit_s(file_name, max(inputs, 1), per_input_ms, config))
    if type_code == ML:
        cpu, ram, vram, time_limit_s = config.profile("ml_profile_gpu" if gpu else "ml_profile_cpu")
        return _Profile(Vector(cpu, ram, vram), time_limit_s)
    return None


def _bad(field: str, error: str) -> ApiError:
    return ApiError(400, error, field)


def _workload_type(value: object, refs: Refs) -> tuple[str, WorkloadType]:
    if value is None or value == "":
        raise _bad("workload_type", "is required")
    workload = refs.types.get(value) if isinstance(value, str) else None
    if not isinstance(value, str) or workload is None:
        raise _bad("workload_type", "must be one of " + ", ".join(sorted(refs.types)))
    return value, workload


def check_sitting(sitting: SittingRef | None) -> SittingRef:
    """The sitting takes a job: it is the student's own, in time and not locked. What validate() asks first, submit() asks
    again under the lock of the sitting's row, which decides."""
    if sitting is None:
        raise ApiError(404, "does not exist", "sitting_id")
    if not sitting.in_time:
        raise ApiError(409, "has ended", "sitting_id")
    if sitting.locked:
        raise ApiError(409, "is locked", "sitting_id")
    return sitting


def check_submits(sitting: SittingRef) -> None:
    """A Submit of the problem is left; asked again under the lock too."""
    if sitting.submits >= SUBMITS_MAX:
        raise ApiError(409, f"has no Submits left: an exam allows {SUBMITS_MAX} of each problem", "problem_id")


def _sitting(type_code: str, value: object, refs: Refs) -> SittingRef | None:
    if value is None:
        return None
    if type(value) is not int:
        raise _bad("sitting_id", "must be an integer")
    sitting = check_sitting(refs.sitting)
    if type_code not in (CODE_EVAL, CODE_RUN):  # nothing else passes the class-1 jobs of an exam
        raise _bad("workload_type", f"must be {CODE_EVAL} or {CODE_RUN} in a sitting")
    return sitting


def _problem(type_code: str, value: object, sitting: SittingRef | None, refs: Refs) -> Problem | None:
    """Required for code_eval and in a sitting, optional for another code_run (a Run inside a problem, D-163), empty for
    every other type. In a sitting one that its evaluation does not hold is like one that does not exist."""
    if type_code not in (CODE_EVAL, CODE_RUN):
        if value is not None:
            raise _bad("problem_id", f"must be empty for {type_code}")
        return None
    if value is None:
        if type_code == CODE_EVAL:
            raise _bad("problem_id", "is required for code_eval")
        if sitting is not None:
            raise _bad("problem_id", "is required in a sitting")
        return None
    if type(value) is not int:
        raise _bad("problem_id", "must be an integer")
    if sitting is not None and not sitting.has_problem:
        raise ApiError(404, "does not exist", "problem_id")
    if refs.problem is None:
        raise _bad("problem_id", "does not exist")
    return refs.problem


def _resolve(field: str, sent: object, low: int, profile: int | None, profile_why: str | None, most: int,
             most_why: str, text: str | None = None) -> int:
    """The value field gets. Not sent: the profile's, or "is required" without one. Sent: an int, never a bool or a
    float (integer units only, invariant 7), from low to the profile's value, or to most without a profile. Either
    way the value must then lie from low to most, the server's bound, so a profile larger than this server is
    refused here rather than queued for a job that could never be admitted (D-195); text replaces that error."""
    if sent is None:
        if profile is None:
            raise _bad(field, "is required")
        value = profile
    elif type(sent) is not int:
        raise _bad(field, "must be an integer")
    else:
        value = sent
        if profile is not None and not low <= value <= profile:
            span = f"{low}" if profile == low else f"{low} to {profile}"
            raise _bad(field, f"must be {span} ({profile_why})")
    if not low <= value <= most:
        raise _bad(field, text or f"must be {low} to {most} ({most_why})")
    return value


def _file_name(type_code: str, name: object, sitting: SittingRef | None) -> FileName:
    """Only the extension matters; the name itself is never stored or used in a path (D-76). In a sitting it must be of a
    language that the evaluation allows."""
    if name is None or name == "":
        raise _bad("source_name", "is required")
    table: dict[str, FileName] = ML_FILES if type_code == ML else CODE_FILES
    if sitting is not None:
        table = {ending: stored for ending, stored in table.items() if LANGUAGE_OF[stored] in sitting.languages}
    found = table.get(name.rpartition(".")[2]) if isinstance(name, str) and "." in name else None
    if found is None:
        *others, last = [f".{ending}" for ending in table]
        raise _bad("source_name", "must end in " + (f"{', '.join(others)} or {last}" if others else last))
    return found


def _inputs(type_code: str, inputs: object, problem: Problem | None, config: Config) -> int:
    """How many inputs a Run has (section 7, D-163, D-194): code_run only, a tuple of at most RUN_MAX_INPUTS, counted
    before any is looked at; then every item's shape (a RunInput with a Path) before any file is sized, so no path a
    caller passed unchecked is ever looked at; then each file at most STDIN_MAX_BYTES, sized and never read, with an
    optional sample number from 1 to SAMPLES_MAX inside a problem. Fields input_<k> and sample_<k> as the API names
    them, k from 1; anything but a tuple is refused as inputs (code review of E2-7)."""
    if not isinstance(inputs, tuple):
        raise _bad("inputs", "must be a list of files")
    items = cast(tuple[object, ...], inputs)
    if not items:
        return 0
    if type_code != CODE_RUN:
        raise _bad("input_1", f"must be empty for {type_code}")
    if len(items) > config.run_max_inputs:
        raise _bad("inputs", f"must be at most {config.run_max_inputs} files")
    for k, item in enumerate(items, start=1):
        if not isinstance(item, RunInput) or not isinstance(item.path, Path):
            raise _bad(f"input_{k}", "must be a file")
    for k, item in enumerate(cast(tuple[RunInput, ...], items), start=1):
        if item.path.stat().st_size > config.stdin_max_bytes:
            raise _bad(f"input_{k}", f"must be at most {config.stdin_max_bytes} bytes")
        if item.sample is None:
            continue
        if problem is None:
            raise _bad(f"sample_{k}", "must be empty without a problem")
        if type(item.sample) is not int or not 1 <= item.sample <= SAMPLES_MAX:
            raise _bad(f"sample_{k}", f"must be 1 to {SAMPLES_MAX}")
    return len(items)


def _ml_profile(type_code: str, value: object, refs: Refs) -> bool:
    """True for python_ml's GPU profile. ml_profile is cpu or gpu, for python_ml only; absent is the CPU profile
    until X-7's import scan chooses (D-197); gpu needs a GPU row (section 12)."""
    if value is None or value == "":
        return False
    if type_code != ML:
        raise _bad("ml_profile", f"must be empty for {type_code}")
    if value not in ("cpu", "gpu"):
        raise _bad("ml_profile", "must be cpu or gpu")
    if value == "gpu" and refs.vram_max == 0:
        raise _bad("ml_profile", "must be cpu (this host has no GPU)")
    return value == "gpu"


def _source(source: object, file_name: FileName, ml: bool, config: Config) -> None:
    """The spooled upload (D-90), sized by stat and read a chunk at a time: never held whole in memory."""
    if source is None:
        raise _bad("source", "is required")
    if not isinstance(source, Path):
        raise _bad("source", "must be a file")
    cap = config.python_ml_upload_max_bytes if ml else config.source_max_bytes
    if not 1 <= source.stat().st_size <= cap:
        raise _bad("source", f"must be 1 to {cap} bytes")
    if file_name == "payload.zip":
        _zip(source, config)
    elif file_name in UTF8_FILES and not _is_utf8(source):
        raise _bad("source", "must be UTF-8 text")


def _is_utf8(path: Path) -> bool:
    """Strict UTF-8, read and decoded UTF8_CHUNK bytes at a time; the incremental decoder carries a
    character that straddles two chunks over to the next one, and final=True refuses one cut off at the
    end."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with open(path, "rb") as file:
            while chunk := file.read(UTF8_CHUNK):
                decoder.decode(chunk)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _zip(path: Path, config: Config) -> None:
    """The python_ml archive rules (D-79, D-153), read from its central directory without unpacking anything.
    Sizes are the ones the entries declare: E1 must hold the same caps while it extracts."""
    cap = config.python_ml_max_entries
    budget = cap * ZIP_DIRECTORY_BYTES_PER_ENTRY
    try:
        with open(path, "rb") as file:  # an OSError here is the disk's, so it reaches the caller as one
            size = os.fstat(file.fileno()).st_size
            start = max(size - _END_TAIL, 0)
            file.seek(start)
            tail = file.read()
            # Parsed from bytes: zipfile's reader seeks back from the end with no guard, so on a real file
            # shorter than the zip64 record a locator promises it raises OSError, where on bytes it stops at 0
            # and the archive is refused below as it was before D-90 (review of E2-5). The copy keeps the
            # file's offsets for the readers that seek to them (D-132).
            end = _END_RECORD(_EndCopy(tail, start))
            if end is None:
                raise zipfile.BadZipFile("no end of central directory record")
            # ZipFile() builds one object per record inside the directory size this record declares and
            # ignores the count it declares, so the size is bounded and the records are counted first: a
            # 1 GiB upload of tiny records would otherwise cost gigabytes (D-133). It reads the size bytes that
            # end at the reported location, except that for a zip64 archive a zipfile from before the
            # CVE-2025-8291 fix reports the classic end record, 76 bytes past the zip64 one: the signature
            # at that location tells which.
            if end[_END_ENTRIES] > cap:
                raise _bad("source", f"must have at most {cap} entries")
            if end[_END_DIRECTORY_SIZE] > budget:
                raise _bad("source", f"has a zip directory larger than {budget} bytes")
            directory_end = end[_END_LOCATION]
            if end[_END_SIGNATURE] == _ZIP64_END:
                file.seek(directory_end)
                if file.read(4) != _ZIP64_END:
                    directory_end -= _ZIP64_END_BYTES
            first = max(directory_end - end[_END_DIRECTORY_SIZE], 0)
            file.seek(first)
            _directory(file.read(max(directory_end - first, 0)), cap)
            # The same open file, read from disk: the directory parsed is the one counted, of the size above.
            with zipfile.ZipFile(file) as archive:
                entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError, EOFError, NotImplementedError):
        # ValueError: a bad offset or name encoding; NotImplementedError: a zip version above 6.3
        raise _bad("source", "must be a zip archive") from None
    if len(entries) > cap:  # a backstop, should a zipfile read its directory from elsewhere
        raise _bad("source", f"must have at most {cap} entries")
    _entries(entries, size, config)


def _directory(records: bytes, cap: int) -> None:
    """The bounds that hold before ZipFile() parses these bytes: how many records there are, and the extra fields of
    each. zipfile slices what is left of a record's extra fields again for every one of them, so a directory of 10 MB
    that is nothing else took 4.5 s (D-155). The walk steps as zipfile does, and bytes that are not records to their end
    are refused here, as ZipFile() refuses them: should a zipfile read its directory from elsewhere, these bounds fail
    closed instead of passing bytes they never judged (security review of E2-6)."""
    # Every record starts with the signature, which cannot overlap itself, so there are at most that many (D-133).
    if records.count(_CENTRAL_HEADER) > cap:
        raise _bad("source", f"must have at most {cap} entries")
    at = 0
    while records.startswith(_CENTRAL_HEADER, at) and len(records) - at >= _RECORD_BYTES:
        name, extra, comment = _RECORD_LENGTHS.unpack_from(records, at)
        field = at + _RECORD_BYTES + name
        end = min(field + extra, len(records))
        fields = 0
        while end - field >= _FIELD.size:
            fields += 1
            if fields > ZIP_MAX_EXTRA_FIELDS:
                raise _bad("source", f"must have at most {ZIP_MAX_EXTRA_FIELDS} extra fields in an entry")
            field += _FIELD.size + _FIELD.unpack_from(records, field)[0]
        at += _RECORD_BYTES + name + extra + comment
    if at < len(records):  # no whole record where one must start: ZipFile() refuses such a directory too
        raise zipfile.BadZipFile("the directory is not records to its end")


def _entries(entries: Sequence[zipfile.ZipInfo], archive_bytes: int, config: Config) -> None:
    """The rules on the entries, in one pass over at most PYTHON_ML_MAX_ENTRIES of them; the first that fails
    decides (D-154). For each entry first D-79's own, then what E1's extract_zip() refuses and the directory shows, in
    E1's words and with the name judged that it judges, the one zipfile extracts to."""
    packed = unpacked = 0
    offsets: set[int] = set()
    names = _Names(config.python_ml_max_entries)
    has_main = False
    for entry in entries:
        # Both names: the one stored in the header, and the one zipfile extracts to, which an Info-ZIP
        # Unicode Path field (0x7075) replaces and a NUL cuts short; on Windows it also has / for \.
        for name in dict.fromkeys((entry.orig_filename, entry.filename)):  # one, when they are the same
            if name.startswith(("/", "\\")) or _DRIVE.match(name):
                raise _bad("source", "must not contain an absolute path")
            if "/../" in "/" + name.replace("\\", "/") + "/":  # searched, not split: no list of its parts (D-155)
                raise _bad("source", "must not contain a '..' part")
        if stat.S_ISLNK(entry.external_attr >> 16):
            raise _bad("source", "must not contain a link")
        if entry.flag_bits & _ENCRYPTED:
            raise _bad("source", "must not contain an encrypted entry")
        if entry.compress_type not in _METHODS:
            raise _bad("source", "must contain only stored or deflated entries")
        if entry.flag_bits & _NOT_READ and not entry.filename.endswith("/"):  # a folder's own entry is never opened
            raise _bad("source", "must be a zip archive that can be unpacked")
        packed += entry.compress_size
        if packed > archive_bytes:
            raise _bad("source", "must not name more data than it holds")
        if entry.header_offset in offsets:
            raise _bad("source", "must not name one member twice")
        offsets.add(entry.header_offset)
        # E1 reads a file's local header at its offset: none fits below 0 or in the last 29 bytes (D-198)
        if not entry.filename.endswith("/") and not 0 <= entry.header_offset <= archive_bytes - _LOCAL_HEADER_BYTES:
            raise _bad("source", "must be a zip archive that can be unpacked")
        if len(entry.orig_filename.encode()) > ZIP_MAX_NAME_BYTES:  # the name before a NUL cut it short
            raise _bad("source", "must not contain a name too long to store")
        names.add(entry.filename)
        unpacked += entry.file_size
        has_main = has_main or entry.filename == "main.py"
    if unpacked > config.python_ml_unzipped_max_bytes:
        raise _bad("source", f"must unpack to at most {config.python_ml_unzipped_max_bytes} bytes")
    if not has_main:
        raise _bad("source", "must have main.py at its top level")


class _Names:
    """The files, and the folders (at most cap of them), that extract_zip() would make: '.' and empty parts of a name
    are dropped, and a name that ends in / is a folder. Each is kept under the number of the folder it is in, never by
    its whole path, so what it costs does not grow with its depth."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._folders: dict[tuple[int, bytes], int] = {}  # number 0 is the top level
        self._files: set[tuple[int, bytes]] = set()

    def add(self, name: str) -> None:
        raw = name.encode()
        parts = [part for part in raw.split(b"/") if part not in (b"", b".")]
        if len(raw) > ZIP_MAX_NAME_BYTES or any(len(part) > ZIP_MAX_PART_BYTES for part in parts):
            raise _bad("source", "must not contain a name too long to store")
        if len(parts) > ZIP_MAX_DEPTH:
            raise _bad("source", f"must have names of at most {ZIP_MAX_DEPTH} levels")
        is_folder = raw.endswith(b"/")
        inside = 0
        for part in parts if is_folder else parts[:-1]:
            inside = self._folder((inside, part))
        if is_folder:
            return
        if not parts:
            raise _bad("source", "must not contain a file without a name")
        file = (inside, parts[-1])
        if file in self._files:
            raise _bad("source", "must not contain two files of one name")
        if file in self._folders:
            raise _bad("source", "must not contain a file and a folder of one name")
        self._files.add(file)

    def _folder(self, folder: tuple[int, bytes]) -> int:
        """The number of a folder, which is new when no entry has named it before."""
        number = self._folders.get(folder)
        if number is None:
            if folder in self._files:
                raise _bad("source", "must not contain a file and a folder of one name")
            if len(self._folders) == self._cap:
                raise _bad("source", f"must have at most {self._cap} folders")
            number = self._folders[folder] = len(self._folders) + 1
        return number
