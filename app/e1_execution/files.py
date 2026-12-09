"""The files E1 uses under DATA_DIR (plan 9.1, D-143, D-144): the payload a job brings, the test cases and samples
of its problem, the folder of one attempt, the unpacking of a python_ml archive (D-151), and what is removed once a
job has ended (D-199 and the owner's bound on results of 2026-12-01).

runs/<job_id>/a<n>/ belongs to the server alone (0700) and is never mounted: spec.json, compile.txt, NN.txt,
stdout.txt, stderr.txt, stdout_<k>.txt, stderr_<k>.txt, result.json and cases.json lie in it. Only its out/ (0777)
is mounted, at /out, where the program may do as it likes; the server never opens anything inside out/ while the
program could still run.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
import zlib
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Final

from app.common.logging import log

# The stored names of D-76 and D-194. E2 writes them; engines do not import each other, so a test compares them
# with E2's tables.
SOURCES: Final = ("prog.c", "prog.cpp", "Main.java", "prog.py", "payload.zip")
INPUTS_FOLDER: Final = "inputs"      # a Run's payload: inputs/<k>.in for k = 1 to n, beside the source (D-194)
INPUTS_LIST: Final = "inputs.json"   # [{"k": 1, "sample": 2}, ...], sample null for a custom input
INPUTS_LIST_MAX_BYTES: Final = 4096  # what is read of inputs.json at most: five entries take about 100 bytes
SAMPLES_MAX: Final = 5               # samples a problem may have (PRODUCT_SPEC section 6), as E2's SAMPLES_MAX
# What is removed of an ended job's payload, by type (D-199): a Run's inputs and a python_ml job's archive; a code
# source stays, for E2-8's rejudge. E2's _drop_files() holds the same table.
ENDED_JOB_FILES: Final[Mapping[str, tuple[str, ...]]] = {
    "code_run": (INPUTS_FOLDER, INPUTS_LIST), "python_ml": ("payload.zip", "prog.py")}
_PAYLOAD_REF: Final = re.compile(r"payloads/[0-9a-f]{32}")  # jobs.payload_path (D-80)
WORKER_LOG: Final = "worker.txt"  # the worker child's stderr, beside its spec (launcher.py)
WORKER_LOG_TAIL_BYTES: Final = 4096  # what of it reaches the server log (the owner's decision of 2026-12-01)
# What makes that line an ERROR (D-288): a traceback's first line or a frame's, or a JSON line's traceback field.
_TRACEBACK: Final = b"Traceback (most recent call last):"
_FRAME: Final = b'  File "'
_LOGGED_TRACEBACK: Final = b'"traceback": "' + _TRACEBACK
RUN_FOLDER_MODE: Final = 0o700
OUT_MODE: Final = 0o777  # user 65534 of the sandbox writes there (plan 9.1); RUN_FOLDER_MODE keeps others out
# An unpacked archive, as E2's payload folder: read by the sandbox user through a read-only mount, never written.
JOB_FOLDER_MODE: Final = 0o755
JOB_FILE_MODE: Final = 0o644
ZIP_MAX_DEPTH = 100  # levels of a name (proposal, D-151): removing a deeper tree recurses past Python's limit
ZIP_MAX_NAME_BYTES = 4096  # PATH_MAX and NAME_MAX of Linux: a longer name could not be stored, and every folder in
ZIP_MAX_PART_BYTES = 255   # it would be kept in memory as a name of its own before the disk said so
DISK_RESERVE_BYTES: Final = 1 << 30  # stays free when an archive is unpacked (proposal, D-151)
_CHUNK: Final = 1 << 20
_ENCRYPTED: Final = 0x1  # the general purpose flag bit of an encrypted entry
_DRIVE: Final = re.compile(r"[A-Za-z]:")
_SEPARATORS: Final = re.compile(r"[\\/]")


class UnsafePath(ValueError):
    """A path that does not resolve inside DATA_DIR, or that a link leads to where none may."""


class BadPayload(ValueError):
    """Not a payload folder as E2 writes them."""


class BadArchive(ValueError):
    """An archive that is not unpacked: the student's error. Its text says why and repeats nothing of theirs."""


@dataclass(frozen=True)
class InputFile:
    """One input of a Run (PRODUCT_SPEC section 7, D-194): inputs/<k>.in and the sample number it claims, None for
    a custom input. It gets AC or WA only when it equals samples/<sample>.in byte for byte."""
    k: int
    sample: int | None
    path: Path


@dataclass(frozen=True)
class Payload:
    folder: Path                        # mounted read-only at /job (a zip is extracted to RunFolder.job instead)
    source: str                         # one of SOURCES
    inputs: tuple[InputFile, ...] = ()  # a Run's, k from 1 (D-194); every other payload has none

    @property
    def path(self) -> Path:
        return self.folder / self.source


@dataclass(frozen=True)
class CaseFiles:
    """One test case. Both files stay on the host: input goes in as stdin, expected is compared there."""
    case_no: int
    input: Path
    expected: Path


@dataclass(frozen=True)
class RunFolder:
    """The folder of one attempt; the worker builds it again from its path."""
    folder: Path

    @property
    def out(self) -> Path:
        """Mounted read-write at /out; the program's own."""
        return self.folder / "out"

    @property
    def job(self) -> Path:
        """Where extract_zip() unpacks a payload.zip; mounted read-only at /job."""
        return self.folder / "job"

    @property
    def spec(self) -> Path:
        """What the worker is told (E1-2)."""
        return self.folder / "spec.json"

    @property
    def compile_log(self) -> Path:
        return self.folder / "compile.txt"

    @property
    def main_check(self) -> Path:
        """What the JVM launcher said to the check of class Main (D-146)."""
        return self.folder / "main.txt"

    @property
    def stdout(self) -> Path:
        """Of a run that has no test cases; stderr beside it."""
        return self.folder / "stdout.txt"

    @property
    def stderr(self) -> Path:
        return self.folder / "stderr.txt"

    @property
    def result(self) -> Path:
        """What a Run, a python_ml job or a benchmark job shows (D-150, PRODUCT_SPEC section 7)."""
        return self.folder / "result.json"

    @property
    def cases(self) -> Path:
        """A judged attempt's memory per case and its first failing case (PRODUCT_SPEC sections 6 and 12)."""
        return self.folder / "cases.json"

    def case_output(self, case_no: int) -> Path:
        return self.folder / f"{case_no:02d}.txt"

    def input_stdout(self, k: int) -> Path:
        """What a Run's input k printed (section 7); its stderr is beside it."""
        return self.folder / f"stdout_{k}.txt"

    def input_stderr(self, k: int) -> Path:
        return self.folder / f"stderr_{k}.txt"


class Files:
    """Every path under one DATA_DIR. Paths from the database or a request go through safe_path(). max_inputs and
    max_input_bytes are RUN_MAX_INPUTS and STDIN_MAX_BYTES, which E2 checked at submit and E1 checks again."""

    def __init__(self, data_dir: Path, *, max_inputs: int = 5, max_input_bytes: int = 1 << 20) -> None:
        self._root = data_dir.resolve()
        self._max_inputs = max_inputs
        self._max_input_bytes = max_input_bytes

    def safe_path(self, rel: str) -> Path:
        """DATA_DIR / rel with every link and '..' resolved. UnsafePath unless that is inside DATA_DIR, or when
        rel is not relative; it need not exist. Below runs/, where programs leave what they like, no link is
        followed at all. A disk that cannot say is its OSError."""
        try:
            if "\0" in rel or PurePath(rel).anchor:
                raise ValueError("not a relative path")
            path = (self._root / rel).resolve()
            # A link loop: before Python 3.13 resolve() raises RuntimeError; since then it goes once around it on
            # Windows, so that resolving again leads elsewhere, and stops in it on Linux, where stat() says ELOOP.
            if path.resolve() != path:
                raise ValueError("a link loop")
            with suppress(FileNotFoundError, NotADirectoryError):
                path.stat()
        except (RuntimeError, ValueError) as exc:
            raise UnsafePath(f"{rel!r} is not a path inside DATA_DIR") from exc
        except OSError as exc:
            if exc.errno not in (errno.ELOOP, errno.ENAMETOOLONG, errno.EINVAL):  # EINVAL: what Windows says of both
                raise
            raise UnsafePath(f"{rel!r} is not a path inside DATA_DIR") from exc
        if path == self._root or not path.is_relative_to(self._root):
            raise UnsafePath(f"{rel!r} does not resolve inside DATA_DIR")
        written = PurePath(os.path.normpath(rel))
        if written.parts[0] == "runs" and path != self._root / written:
            raise UnsafePath(f"{rel!r} is reached through a link")
        return path

    def payload(self, file_ref: str, *, with_inputs: bool = False) -> Payload:
        """The payload that jobs.payload_path names: exactly payloads/<hex>, a folder no link leads to, with
        exactly one of SOURCES in it, a plain file. with_inputs is for code_run, whose payload always holds
        inputs.json and inputs/<k>.in for each of its 1 to max_inputs inputs, plain files of at most
        max_input_bytes (D-194; E2 gives a Run without inputs one empty input); any other has none. BadPayload or
        UnsafePath otherwise; a disk that cannot say is its OSError."""
        if _PAYLOAD_REF.fullmatch(file_ref) is None:
            raise BadPayload(f"{file_ref!r} is not a payloads/<hex> reference")
        folder = self._plain(file_ref)
        found = [name for name in SOURCES if _lstat(folder / name) is not None]
        if len(found) != 1 or not _is_plain_file(folder / found[0]):
            raise BadPayload(f"{file_ref} must hold exactly one plain file of {', '.join(SOURCES)}; found {found}")
        if not with_inputs:
            return Payload(folder, found[0])
        return Payload(folder, found[0], self._inputs(file_ref, folder))

    def _inputs(self, file_ref: str, folder: Path) -> tuple[InputFile, ...]:
        """A Run's inputs as inputs.json lists them, each checked before anything runs: the count, the entry, and
        its file by lstat (a plain file, no larger than the cap); no input is read here."""
        listing = folder / INPUTS_LIST
        if not _is_plain_file(listing):
            raise BadPayload(f"{file_ref} must hold {INPUTS_LIST}, a plain file")
        data = read_capped(listing, INPUTS_LIST_MAX_BYTES)
        if data is None:
            raise BadPayload(f"{INPUTS_LIST} of {file_ref} is larger than {INPUTS_LIST_MAX_BYTES} bytes")
        try:
            items: object = json.loads(data)
        except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError too
            raise BadPayload(f"{INPUTS_LIST} of {file_ref} is not JSON") from None
        if not isinstance(items, list) or not 1 <= len(items) <= self._max_inputs:
            raise BadPayload(f"{INPUTS_LIST} of {file_ref} must list 1 to {self._max_inputs} inputs")
        inside = _lstat(folder / INPUTS_FOLDER)
        if inside is None or _kind(inside) != "folder":
            raise BadPayload(f"{file_ref} must hold the folder {INPUTS_FOLDER}, no link")
        inputs: list[InputFile] = []
        for k, item in enumerate(items, 1):
            try:
                sample = _sample_of(item, k)
            except ValueError:
                raise BadPayload(f"{INPUTS_LIST} of {file_ref}: entry {k} must be k {k} and a sample of null or 1 "
                                 f"to {SAMPLES_MAX}") from None
            path = folder / INPUTS_FOLDER / f"{k}.in"
            found = _lstat(path)
            if found is None or not stat.S_ISREG(found.st_mode):
                raise BadPayload(f"{file_ref} must hold {INPUTS_FOLDER}/{k}.in, a plain file")
            if found.st_size > self._max_input_bytes:
                raise BadPayload(f"{INPUTS_FOLDER}/{k}.in of {file_ref} is larger than {self._max_input_bytes} bytes")
            inputs.append(InputFile(k, sample, path))
        return tuple(inputs)

    def sample(self, problem_id: int, n: int) -> CaseFiles | None:
        """samples/<n>.in and samples/<n>.out in the problem's folder (D-93), or None when either is not a file:
        a Run's sample that the problem does not have is a custom input."""
        if type(problem_id) is not int or problem_id < 1 or type(n) is not int or not 1 <= n <= SAMPLES_MAX:
            raise ValueError(f"no sample {n!r} of problem {problem_id!r}")
        paths = [self.safe_path(f"problems/{problem_id}/samples/{n}.{part}") for part in ("in", "out")]
        if not all(path.is_file() for path in paths):
            return None
        return CaseFiles(n, *paths)

    def drop_ended_job_files(self, job_id: int, type_code: str, file_ref: str) -> None:
        """After the COMMIT that ended job_id (D-199): a Run's inputs/ and inputs.json, or a python_ml job's archive
        (payload.zip or prog.py); a code source stays. The rules of E2's _drop_files(), written again here since no
        engine imports another (tests/e1/test_e1_cleanup.py runs both on the same folders): the reference must be
        payloads/<32 hex>, its folder no link and directly in DATA_DIR/payloads, and no file removed may be a link. A
        failure is logged (payload_cleanup_failed) and never raised: the job's end stands."""
        names = ENDED_JOB_FILES.get(type_code)
        if names is None:
            return
        try:
            if _PAYLOAD_REF.fullmatch(file_ref) is None:
                raise ValueError(f"payload path {file_ref!r} is not payloads/<32 hex digits>")
            found = _lstat(self._root / file_ref)
            if found is None:
                return
            if _kind(found) != "folder":
                raise ValueError(f"payload folder {file_ref!r} is a link or no folder")
            folder = (self._root / file_ref).resolve()
            if folder.parent != (self._root / "payloads").resolve():
                raise ValueError(f"payload folder {file_ref!r} does not resolve directly in DATA_DIR/payloads")
            for name in names:
                target = folder / name
                found = _lstat(target)
                if found is None:
                    continue
                kind = _kind(found)
                if kind == "link":
                    raise ValueError(f"{name} of payload folder {file_ref!r} is a link")
                if kind == "folder":
                    shutil.rmtree(target)
                else:
                    target.unlink()
        except (OSError, ValueError) as exc:
            log.warning("payload_cleanup_failed", engine="E1", job_id=job_id, path=file_ref, error=str(exc))

    def remove_run(self, job_id: int, attempt_no: int, attempt_id: int) -> None:
        """Remove the folder of an ended attempt, runs/<job_id>/a<attempt_no>, with all in it: a lost or unstarted
        attempt, or the result of a job older than its user's 5 latest of its type (the owner's bound on results),
        once its worker.txt is in the server log (report_worker_log). Whatever is at that path is taken as it is: a
        link is removed itself, never followed. runs/<job_id>/ stays, since a requeued attempt of the job may be making
        it. Logged (attempt_cleanup_failed), never raised."""
        try:
            parent = self._plain(f"runs/{job_id}")
            path = parent / f"a{attempt_no}"
            found = _lstat(path)
            if found is None:
                return
            if _kind(found) == "folder":
                report_worker_log(path, job_id, attempt_id)
                remove_tree(path)
            else:
                path.unlink()
        except (OSError, ValueError):
            log.exception("attempt_cleanup_failed", engine="E1", job_id=job_id, attempt_no=attempt_no)

    def case(self, case_no: int, input_path: str, expected_path: str) -> CaseFiles:
        """One test_cases row with both of its paths resolved. UnsafePath, or FileNotFoundError when one is not
        a file."""
        paths = [self.safe_path(rel) for rel in (input_path, expected_path)]
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"case {case_no}: {path} is not a file")
        return CaseFiles(case_no, *paths)

    def new_run(self, job_id: int, attempt_no: int) -> RunFolder:
        """runs/<job_id>/a<attempt_no>, made new, with an empty out/. Whatever is already there (a database reset
        starts the job ids again and keeps DATA_DIR) is renamed to a<n>.stale-<hex> and never read: renamed, not
        deleted, because the server may not be able to delete what user 65534 left in it."""
        for value in (job_id, attempt_no):
            if type(value) is not int or value < 1:
                raise ValueError(f"job_id and attempt_no must be integers from 1, got {value!r}")
        parent = self._plain(f"runs/{job_id}")
        parent.mkdir(parents=True, exist_ok=True)
        parent.chmod(RUN_FOLDER_MODE)  # who may write to it can put an a<n> of their own there; not ours: EPERM
        folder = parent / f"a{attempt_no}"
        stale = _lstat(folder)
        if stale is not None:  # a link included: it is renamed itself, never followed
            aside = parent / f"a{attempt_no}.stale-{uuid.uuid4().hex}"
            os.rename(folder, aside)
            # How old it is tells a database reset from an attempt that was dispatched twice.
            log.warning("run_folder_stale", engine="E1", job_id=job_id, attempt_no=attempt_no, path=str(aside),
                        kind=_kind(stale), modified=datetime.fromtimestamp(stale.st_mtime, UTC).isoformat())
        folder.mkdir(mode=RUN_FOLDER_MODE)
        run = RunFolder(folder)
        run.out.mkdir()
        run.out.chmod(OUT_MODE)  # the umask took bits from mkdir's mode
        return run

    def _plain(self, rel: str) -> Path:
        """safe_path(rel), which no link may lead to, not even one that stays inside DATA_DIR."""
        path = self.safe_path(rel)
        if path != self._root / rel:
            raise UnsafePath(f"{rel!r} is reached through a link")
        return path


def _lstat(path: Path) -> os.stat_result | None:
    """What is at path, a link not followed; None when nothing is. Any other error is the disk's, where
    os.path.lexists would say that nothing is there."""
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _is_plain_file(path: Path) -> bool:
    found = _lstat(path)
    return found is not None and stat.S_ISREG(found.st_mode)


def _kind(found: os.stat_result) -> str:
    if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):  # the tag: a junction of Windows
        return "link"
    return "folder" if stat.S_ISDIR(found.st_mode) else "file"


def _sample_of(item: object, k: int) -> int | None:
    """The sample number of inputs.json's entry k, which must be exactly {"k": k, "sample": null or 1 to
    SAMPLES_MAX}; ValueError for anything else, a bool among them."""
    if not isinstance(item, dict) or set(item) != {"k", "sample"}:
        raise ValueError(f"entry {k} is not an object of k and sample")
    number: object = item["k"]
    sample: object = item["sample"]
    if type(number) is not int or number != k:
        raise ValueError(f"entry {k} names input {number!r}")
    if sample is None:
        return None
    if type(sample) is not int or not 1 <= sample <= SAMPLES_MAX:
        raise ValueError(f"entry {k} claims sample {sample!r}")
    return sample


def read_capped(path: Path, cap: int) -> bytes | None:
    """The bytes of the file at path when it holds at most cap of them, else None: never more than cap + 1 is
    read, whatever the file's size."""
    with open(path, "rb") as file:
        data = file.read(cap + 1)
    return None if len(data) > cap else data


def same_bytes(first: Path, second: Path, cap: int) -> bool:
    """Whether two files hold the same bytes, each at most cap: a Run's input against a problem's sample (section 7).
    A file larger than cap equals nothing, and neither is read past cap + 1."""
    data = read_capped(first, cap)
    return data is not None and data == read_capped(second, cap)


def remove_tree(path: Path) -> None:
    """Remove a folder with all in it, links taken as they are and never followed, going on past what cannot be
    removed (what user 65534 left may not be the server's to delete, D-144); then OSError for the first thing left,
    or nothing when all is gone."""
    shutil.rmtree(path, ignore_errors=True)
    with suppress(FileNotFoundError):  # all is gone
        shutil.rmtree(path)


def _holds_traceback(tail: bytes) -> bool:
    """Whether worker.txt's tail holds a Python traceback (D-288): a line of one, written raw by a child that crashed,
    or the traceback field of one of its JSON lines (app/common/logging.py to_stderr). JSON escapes every value's
    newlines and quotes, so text quoted inside a value starts no line and forges no field."""
    return _LOGGED_TRACEBACK in tail or any(line.startswith((_TRACEBACK, _FRAME)) for line in tail.split(b"\n"))


def report_worker_log(folder: Path, job_id: int, attempt_id: int) -> None:
    """Before an attempt's files go (the owner's decision of 2026-12-01): a non-empty worker.txt, the worker child's
    stderr, which can carry text the student controls (an exception's message quoting a compiler's output), goes into
    the server log as one line, worker_stderr, with the job and attempt ids and its last WORKER_LOG_TAIL_BYTES
    decoded with backslash escapes; the JSON log escapes the rest, so no text of it can forge a line. The line is a
    WARNING, as a student can make the runner warn at will, and an ERROR when that tail holds a traceback (the owner's
    decision of 2026-12-09, E13-SR-4, D-288). Only that tail is read, whatever the file's size; a file that is no
    plain file is not opened. Never raises."""
    path = folder / WORKER_LOG
    try:
        found = _lstat(path)
        if found is None or not stat.S_ISREG(found.st_mode) or found.st_size == 0:
            return
        with open(path, "rb") as file:
            file.seek(max(0, found.st_size - WORKER_LOG_TAIL_BYTES))
            tail = file.read(WORKER_LOG_TAIL_BYTES)
        (log.error if _holds_traceback(tail) else log.warning)(
            "worker_stderr", engine="E1", job_id=job_id, attempt_id=attempt_id, bytes=found.st_size,
            tail=tail.decode("utf-8", "backslashreplace"))
    except OSError:
        log.exception("worker_stderr_unread", engine="E1", job_id=job_id, attempt_id=attempt_id)


def prune(run: RunFolder, keep: Collection[str], *, job_id: int, attempt_id: int) -> None:
    """Remove from an ended attempt's folder every entry not named in keep, once its result is committed (the
    owner's bound on results of 2026-12-01) and its worker.txt is in the server log (report_worker_log): out/, the
    program's own, goes with its tree, and nothing is followed. What cannot be removed is logged
    (attempt_cleanup_failed) and passed over; it never raises."""
    report_worker_log(run.folder, job_id, attempt_id)
    try:
        names = sorted(os.listdir(run.folder))
    except FileNotFoundError:
        return
    except OSError:
        log.exception("attempt_cleanup_failed", engine="E1", job_id=job_id, attempt_id=attempt_id,
                      path=str(run.folder))
        return
    for name in names:
        if name in keep:
            continue
        path = run.folder / name
        try:
            found = _lstat(path)
            if found is None:
                continue
            if _kind(found) == "folder":
                remove_tree(path)
            else:
                path.unlink()
        except OSError:
            log.exception("attempt_cleanup_failed", engine="E1", job_id=job_id, attempt_id=attempt_id, path=str(path))


def cut_to(path: Path, size: int) -> None:
    """Keep only the first size bytes of the file at path, the server's own in a<n>/: the first failing case's
    output that stays once a Submit has ended (PRODUCT_SPEC section 6)."""
    if path.stat().st_size > size:
        os.truncate(path, size)


def extract_zip(archive: Path, target: Path, *, max_entries: int, max_bytes: int) -> None:
    """Unpack a python_ml payload.zip into the new folder target (D-151). BadArchive when it is refused; any other
    error is the disk's or a bug. Whatever fails, target is removed again; a target that is already there is
    FileExistsError and is left alone.

    Names are judged as zipfile would extract them (ZipInfo.filename: a Unicode Path field read, cut at a NUL).
    max_bytes holds on the bytes written, over the whole archive; max_entries holds on the entries and on the
    folders, those no entry names included. Only stored and deflated entries are read: an LZMA entry declares
    the memory its decoder takes. The order of the entries does not matter. The caller removes target with
    remove_unpacked() once the sandbox that mounts it is gone."""
    target.mkdir()
    try:
        target.chmod(JOB_FOLDER_MODE)
        _unpack(archive, target.resolve(), max_entries, max_bytes)
    except BaseException:
        remove_unpacked(target)
        raise


def remove_unpacked(folder: Path) -> None:
    """Remove what extract_zip() made, or nothing when it is gone. Never raises for a file that cannot be deleted: it
    goes on past it and logs the first one left, with any error being handled in the line's traceback."""
    try:
        remove_tree(folder)
    except OSError:
        log.exception("archive_cleanup_failed", engine="E1", path=str(folder))


def _unpack(archive: Path, target: Path, max_entries: int, max_bytes: int) -> None:
    with _reading():
        opened = zipfile.ZipFile(archive)
    with opened:
        folders, members = _plan(opened.infolist(), max_entries, archive.stat().st_size)
        # zipfile never yields more of a member than it declares, so this is all that can be written.
        needed = min(sum(entry.file_size for entry in members.values()), max_bytes) + DISK_RESERVE_BYTES
        if shutil.disk_usage(target).free < needed:
            raise OSError(errno.ENOSPC, "no room to unpack an archive and keep the reserve", str(target))
        made = {"": _identity(target)}
        try:
            for name in folders:  # sorted, so a folder comes before what is in it
                path = _child(target, name, made)
                path.mkdir()  # new: a link that is there is never followed
                path.chmod(JOB_FOLDER_MODE)
                made[name] = _identity(path)
            left = max_bytes
            for name, entry in members.items():
                left = _write_member(opened, entry, target, name, made, left, max_bytes)
        except FileExistsError:  # two names that Windows holds for one, or a link that was already there
            raise BadArchive("must not contain two entries of one name") from None
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            raise BadArchive("must not contain a name too long to store") from None


@contextmanager
def _reading() -> Iterator[None]:
    """zipfile reading an archive that may be crafted: what it raises for one is BadArchive, without the cause, since
    zipfile quotes the names it read, up to 64 KB of the student's text. A disk that fails stays its OSError, except
    EINVAL, which here is a seek to an offset that the archive made up."""
    try:
        yield
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, ValueError):
        # ValueError: a bad offset or name encoding; NotImplementedError: a zip version or flag zipfile cannot read
        raise BadArchive("must be a zip archive that can be unpacked") from None
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
        raise BadArchive("must be a zip archive that can be unpacked") from None


def _plan(entries: Sequence[zipfile.ZipInfo], max_entries: int,
          archive_bytes: int) -> tuple[list[str], dict[str, zipfile.ZipInfo]]:
    """The folders to make, parents first, and the files to write, by name; BadArchive for an archive that the
    central directory alone already shows to be unacceptable."""
    if len(entries) > max_entries:
        raise BadArchive(f"must have at most {max_entries} entries")
    # Many records may name one member, or overlapping ones, which would be read again for each: a member that
    # unpacks to nothing never meets the cap on what is written. zipfile only warns when header offsets are equal,
    # and keeps and prints each warning, a name of up to 64 KB in it.
    if sum(entry.compress_size for entry in entries) > archive_bytes:
        raise BadArchive("must not name more data than it holds")
    if len({entry.header_offset for entry in entries}) < len(entries):
        raise BadArchive("must not name one member twice")
    folders: set[str] = set()
    members: dict[str, zipfile.ZipInfo] = {}
    for entry in entries:
        if len(entry.orig_filename.encode()) > ZIP_MAX_NAME_BYTES:  # the name before a NUL cut it short
            raise BadArchive("must not contain a name too long to store")
        if stat.S_ISLNK(entry.external_attr >> 16):
            raise BadArchive("must not contain a link")
        if entry.flag_bits & _ENCRYPTED:
            raise BadArchive("must not contain an encrypted entry")
        if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise BadArchive("must contain only stored or deflated entries")
        parts = _parts(entry.filename)
        if len(parts) > ZIP_MAX_DEPTH:
            raise BadArchive(f"must have names of at most {ZIP_MAX_DEPTH} levels")
        is_folder = entry.filename.endswith("/")
        above = parts if is_folder else parts[:-1]
        folders.update("/".join(above[:end]) for end in range(1, len(above) + 1))
        if len(folders) > max_entries:
            raise BadArchive(f"must have at most {max_entries} folders")
        if not is_folder:
            name = "/".join(parts)
            if not name:
                raise BadArchive("must not contain a file without a name")
            if name in members:
                raise BadArchive("must not contain two files of one name")
            members[name] = entry
    if not folders.isdisjoint(members):
        raise BadArchive("must not contain a file and a folder of one name")
    return sorted(folders), members


def _parts(name: str) -> list[str]:
    """The parts of an entry's name, '.' and empty ones dropped."""
    if name.startswith(("/", "\\")) or _DRIVE.match(name):
        raise BadArchive("must not contain an absolute path")
    if ".." in _SEPARATORS.split(name):
        raise BadArchive("must not contain a '..' part")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if (len(name.encode()) > ZIP_MAX_NAME_BYTES
            or any(len(part.encode()) > ZIP_MAX_PART_BYTES for part in parts)):
        raise BadArchive("must not contain a name too long to store")
    return parts


def _identity(folder: Path) -> tuple[int, int]:
    found = os.stat(folder)
    return found.st_dev, found.st_ino


def _child(target: Path, name: str, made: Mapping[str, tuple[int, int]]) -> Path:
    """target / name, where the folder it goes into is still the one that was made there. One stat(), however deep
    it lies: resolving the path again for every entry costs one call per level, 30 s for a hostile archive."""
    parent = name.rpartition("/")[0]
    if _identity(target / parent) != made[parent]:
        raise UnsafePath(f"{target}: a folder was replaced while the archive was unpacked")
    return target / name


def _write_member(opened: zipfile.ZipFile, entry: zipfile.ZipInfo, target: Path, name: str,
                  made: Mapping[str, tuple[int, int]], left: int, max_bytes: int) -> int:
    """Write one file, made new, a chunk at a time, and return how many of max_bytes are left after it."""
    with _reading():
        source = opened.open(entry)
    with source:
        path = _child(target, name, made)
        with open(path, "xb") as out:
            while True:
                with _reading():
                    chunk = source.read(_CHUNK)
                if not chunk:
                    break
                left -= len(chunk)
                if left < 0:  # before it is written
                    raise BadArchive(f"must unpack to at most {max_bytes} bytes")
                out.write(chunk)
        path.chmod(JOB_FILE_MODE)
    return left
