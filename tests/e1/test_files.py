"""Slice E1-1: the paths E1 uses under DATA_DIR (plan 9.1 with R1, D-143 and D-144).

The oracle is plan 9.1 and the owner's plan review: a stored path must resolve inside DATA_DIR; a payload is a
payloads/<32 hex> folder that E2 wrote, with one of five stored names; an attempt gets a folder that did not
exist before, 0700, of which only out/ (0777) is mounted. The stored names come from E2's own tables.
"""
from __future__ import annotations

import errno
import json
import os
import stat
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.e1_execution import files as files_module
from app.e1_execution.files import (SOURCES, BadPayload, CaseFiles, Files, InputFile, Payload, RunFolder,
                                    UnsafePath)
from app.e2_scheduling import validation
from tests.helpers import link_folder, logged

HEX = "0123456789abcdef0123456789abcdef"
REF = f"payloads/{HEX}"
WINDOWS = sys.platform == "win32"


def write_inputs(folder: Path, *data: bytes, samples: tuple[int | None, ...] = ()) -> None:
    """A Run's inputs as E2's _write_inputs() writes them (D-194): inputs/<k>.in, k from 1, and inputs.json."""
    (folder / "inputs").mkdir()
    for k, content in enumerate(data, 1):
        (folder / "inputs" / f"{k}.in").write_bytes(content)
    listing = [{"k": k, "sample": samples[k - 1] if k <= len(samples) else None} for k in range(1, len(data) + 1)]
    (folder / "inputs.json").write_bytes(json.dumps(listing).encode())


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """DATA_DIR, with a secret beside it that nothing may reach."""
    root = tmp_path / "data"
    for name in ("payloads", "problems", "runs"):
        (root / name).mkdir(parents=True)
    for name in ("outside", "data2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "secret").write_bytes(b"secret")
    return root


@pytest.fixture
def files(data: Path) -> Files:
    return Files(data)


def tree(root: Path) -> dict[str, bytes | None]:
    """Everything below root by its relative path: a file's bytes, None for a folder."""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


# ---- safe_path ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["problems/12/01.in", "payloads", "a/b/c.txt", "a/../problems"])
def test_a_path_inside_data_dir_is_resolved(files: Files, data: Path, rel: str):
    """It need not exist yet; what comes back is absolute, with every '..' and link resolved."""
    assert files.safe_path(rel) == (data.resolve() / rel.replace("a/../", ""))


@pytest.mark.parametrize("rel", [
    "..", "../outside/secret", "a/../../outside/secret", "problems/../../outside/secret", "../data2/secret",
    "/etc/passwd", "//server/share/x", "", ".", "a/..", "payloads/\0x", "\0",
    *(["C:\\x", "C:x", "\\x", "\\\\server\\share\\x", "..\\outside\\secret"] if WINDOWS else []),
])
def test_a_path_that_leaves_data_dir_is_refused(files: Files, rel: str):
    """Catches a missing check, one on the path as written ('..' never resolved), one by string prefix (data2
    starts with data), DATA_DIR itself taken for a path inside it, and a NUL that cuts the path short."""
    with pytest.raises(UnsafePath):
        files.safe_path(rel)


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_an_absolute_path_is_refused_wherever_it_points(files: Files, data: Path, tmp_path: Path, where: str):
    """rel is relative to DATA_DIR: an absolute path is refused even when it points inside."""
    path = (data / "payloads" if where == "inside" else tmp_path / "outside" / "secret").resolve()
    with pytest.raises(UnsafePath):
        files.safe_path(str(path))


def test_a_folder_link_out_of_data_dir_is_refused_and_one_inside_is_followed(files: Files, data: Path,
                                                                             tmp_path: Path):
    """Catches a check made before links are resolved (a junction on Windows)."""
    link_folder(data / "problems" / "out", tmp_path / "outside")
    link_folder(data / "problems" / "in", data / "payloads")
    for rel in ("problems/out", "problems/out/secret", "problems/out/new"):
        with pytest.raises(UnsafePath):
            files.safe_path(rel)
    assert files.safe_path("problems/in/x") == data.resolve() / "payloads" / "x"


def test_no_link_is_followed_below_runs(files: Files, data: Path):
    """A program owns what lies in its out/, and a link it leaves there stays inside DATA_DIR: the expected outputs,
    another student's source, the server's log. Catches a path below runs/ that is handed on through one."""
    out = files.new_run(1042, 1).out
    (data / "problems" / "12").mkdir()
    (data / "problems" / "12" / "01.out").write_bytes(b"7\n")
    link_folder(out / "answers", data / "problems" / "12")
    (out / "plot.png").write_bytes(b"png")
    for rel in ("runs/1042/a1/out/answers", "runs/1042/a1/out/answers/01.out", "runs/./1042/a1/out/answers/01.out",
                "problems/../runs/1042/a1/out/answers/01.out"):
        with pytest.raises(UnsafePath):
            files.safe_path(rel)
    assert files.safe_path("runs/1042/a1/out/plot.png") == out / "plot.png"
    assert files.safe_path("problems/../runs/1042/a1/out/plot.png") == out / "plot.png"


def test_a_file_link_out_of_data_dir_is_refused(files: Files, data: Path, tmp_path: Path):
    """Skipped where the OS refuses to create a file link (Windows without the privilege)."""
    try:
        (data / "problems" / "01.in").symlink_to(tmp_path / "outside" / "secret")
    except OSError as exc:
        pytest.skip(f"this OS refuses a file symlink: {exc}")
    with pytest.raises(UnsafePath):
        files.safe_path("problems/01.in")


def test_a_link_loop_is_refused(files: Files, data: Path):
    """Catches a path that cannot be opened handed on as a good one: resolve() raises for a loop only before
    Python 3.13."""
    first, second = data / "problems" / "a", data / "problems" / "b"
    second.mkdir()  # a junction needs a target when it is made
    link_folder(first, second)
    second.rmdir()
    link_folder(second, first)
    for rel in ("problems/a", "problems/a/x", "problems/b/../a/x"):
        with pytest.raises(UnsafePath):
            files.safe_path(rel)


def failing_for(real: Callable[..., Any], name: str, number: int) -> Callable[..., Any]:
    """real, except that it fails with this errno for a path of this name."""
    def call(path: Any, *args: Any, **rest: Any) -> Any:
        if Path(path).name == name:
            raise OSError(number, os.strerror(number), str(path))
        return real(path, *args, **rest)

    return call


@pytest.mark.parametrize("number", [errno.EACCES, errno.EIO])
def test_a_disk_that_fails_is_no_path_attack(files: Files, data: Path, monkeypatch: pytest.MonkeyPatch, number: int):
    """Catches a wrong owner or a bad disk told as a path that leaves DATA_DIR: whoever is paged looks for an attack."""
    monkeypatch.setattr(Path, "stat", failing_for(Path.stat, "01.in", number))
    with pytest.raises(OSError) as caught:
        files.safe_path("problems/01.in")
    assert caught.value.errno == number and not isinstance(caught.value, ValueError)


def test_a_loop_that_only_stat_sees_is_refused(files: Files, data: Path, monkeypatch: pytest.MonkeyPatch):
    """What Linux says of a loop since Python 3.13. Catches exists() in place of stat(): it says False for a loop."""
    monkeypatch.setattr(Path, "stat", failing_for(Path.stat, "01.in", errno.ELOOP))
    with pytest.raises(UnsafePath):
        files.safe_path("problems/01.in")


def test_data_dir_may_itself_be_reached_through_a_link(data: Path, tmp_path: Path):
    link_folder(tmp_path / "linked", data)
    assert Files(tmp_path / "linked").safe_path("problems/x") == data.resolve() / "problems" / "x"


# ---- payload --------------------------------------------------------------------------------------------

def test_the_stored_names_are_e2s(files: Files):
    """Catches a name that only one engine knows: E1 may not import E2, so both write the names down."""
    assert set(SOURCES) == {*validation.CODE_FILES.values(), *validation.ML_FILES.values()}
    # D-163 (E2-7): a Run's payload holds inputs/<k>.in and inputs.json, no input.txt; E1-2 reads them and compares
    # its own names (and the samples' cap) with E2's, as INPUT_FILE was compared until E2-7.
    assert (validation.INPUTS_FOLDER, validation.INPUTS_LIST) == ("inputs", "inputs.json")
    assert (files_module.INPUTS_FOLDER, files_module.INPUTS_LIST, files_module.SAMPLES_MAX) == (
        validation.INPUTS_FOLDER, validation.INPUTS_LIST, validation.SAMPLES_MAX)


@pytest.mark.parametrize("source", ["prog.c", "prog.cpp", "Main.java", "prog.py", "payload.zip"])
@pytest.mark.parametrize("stdin", [False, True])
def test_a_payload_holds_one_source_and_perhaps_an_input(files: Files, data: Path, source: str, stdin: bool):
    folder = data / REF
    folder.mkdir()
    (folder / source).write_bytes(b"source")
    if stdin:
        write_inputs(folder, b"")
    folder = folder.resolve()
    inputs = (InputFile(1, None, folder / "inputs" / "1.in"),) if stdin else ()
    assert files.payload(REF, with_inputs=stdin) == Payload(folder, source, inputs)
    assert files.payload(REF).path == folder / source


def test_the_input_is_the_callers_to_ask_for(files: Files, data: Path):
    """Every code_run payload holds inputs.json and inputs/1.in at least, an empty input when none was given
    (D-194). Catches one that is missing run with an empty input, and an input handed to a run that has none."""
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    with pytest.raises(BadPayload, match="inputs.json"):
        files.payload(REF, with_inputs=True)
    write_inputs(folder, b"5")
    assert files.payload(REF).inputs == ()
    assert files.payload(REF, with_inputs=True).inputs == (InputFile(1, None, folder.resolve() / "inputs" / "1.in"),)


@pytest.mark.parametrize("name", ["prog.c", "inputs.json", "1.in"])
@pytest.mark.parametrize("number", [errno.EACCES, errno.EIO])
def test_a_payload_that_cannot_be_read_is_the_disks_error(files: Files, data: Path, monkeypatch: pytest.MonkeyPatch,
                                                          name: str, number: int):
    """Catches a file that cannot be looked at taken for one that is not there: a practice run would run with an
    empty input, and a payload would be called empty with no cause (os.path.lexists says False for any error)."""
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    write_inputs(folder, b"source")
    monkeypatch.setattr(files_module.os, "lstat", failing_for(os.lstat, name, number))
    with pytest.raises(OSError) as caught:
        files.payload(REF, with_inputs=True)
    assert caught.value.errno == number and not isinstance(caught.value, ValueError)


@pytest.mark.parametrize("ref", [
    "", "payloads", "payloads/", "payloads/test", f"payloads/{HEX[:-1]}", f"payloads/{HEX}0", f"payloads/{HEX.upper()}",
    f"payloads/{HEX}\n", f"payloads/{HEX}/", f"payloads/{HEX}/prog.c", f"runs/{HEX}", f"./payloads/{HEX}",
    f"payloads/../payloads/{HEX}", f"payloads//{HEX}", HEX, f"/payloads/{HEX}", f"xpayloads/{HEX}",
])
def test_a_reference_of_another_shape_is_refused(files: Files, data: Path, ref: str):
    """Catches a check that accepts a prefix or a suffix (a newline before the end included), or anything that
    resolves to the folder: jobs.payload_path is exactly payloads/<uuid4 hex> (D-80)."""
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    with pytest.raises(BadPayload):
        files.payload(ref)


@pytest.mark.parametrize("holds", ["nothing", "unknown", "two", "folder", "input folder"])
def test_a_payload_that_e2_did_not_write_is_refused(files: Files, data: Path, holds: str):
    """Catches the first of two sources picked, and a folder taken for a source."""
    folder = data / REF
    folder.mkdir()
    if holds == "unknown":
        (folder / "main.c").write_bytes(b"source")
    if holds == "folder":
        (folder / "prog.c").mkdir()
    if holds in ("two", "input folder"):
        (folder / "prog.c").write_bytes(b"source")
    if holds == "two":
        (folder / "Main.java").write_bytes(b"source")
    if holds == "input folder":
        (folder / "inputs.json").mkdir()
    with pytest.raises(BadPayload):
        files.payload(REF, with_inputs=holds == "input folder")


@pytest.mark.parametrize("missing", ["folder", "file"])
def test_a_payload_that_is_no_folder_is_refused(files: Files, data: Path, missing: str):
    if missing == "file":
        (data / REF).write_bytes(b"source")
    with pytest.raises(BadPayload):
        files.payload(REF)


@pytest.mark.parametrize("target", ["outside", "inside"])
def test_a_payload_reached_through_a_link_is_refused(files: Files, data: Path, tmp_path: Path, target: str):
    """Catches a payload folder that is a link, also to another payload inside DATA_DIR: E2 never makes one."""
    real = tmp_path / "outside" / "payload" if target == "outside" else data / "payloads" / ("f" * 32)
    real.mkdir()
    (real / "prog.c").write_bytes(b"source")
    link_folder(data / REF, real)
    with pytest.raises((UnsafePath, BadPayload)):
        files.payload(REF)


@pytest.mark.parametrize("name", ["prog.c", "inputs.json"])
def test_a_link_inside_a_payload_is_refused(files: Files, data: Path, tmp_path: Path, name: str):
    """Skipped where the OS refuses to create a file link (Windows without the privilege)."""
    folder = data / REF
    folder.mkdir()
    if name != "prog.c":
        (folder / "prog.c").write_bytes(b"source")
        (folder / "inputs").mkdir()
        (folder / "inputs" / "1.in").write_bytes(b"")
    try:
        (folder / name).symlink_to(tmp_path / "outside" / "secret")
    except OSError as exc:
        pytest.skip(f"this OS refuses a file symlink: {exc}")
    with pytest.raises(BadPayload):
        files.payload(REF, with_inputs=True)


# ---- case -----------------------------------------------------------------------------------------------

def test_a_case_resolves_both_of_its_paths(files: Files, data: Path):
    (data / "problems" / "12").mkdir()
    for name in ("03.in", "03.out"):
        (data / "problems" / "12" / name).write_bytes(b"7\n")
    folder = data.resolve() / "problems" / "12"
    assert files.case(3, "problems/12/03.in", "problems/12/03.out") == CaseFiles(3, folder / "03.in", folder / "03.out")


@pytest.mark.parametrize("which", ["input", "expected"])
def test_a_case_with_a_path_outside_or_missing_is_refused(files: Files, data: Path, which: str):
    """Catches one of the two paths left unchecked."""
    (data / "problems" / "ok").write_bytes(b"7\n")

    def case(bad: str) -> CaseFiles:
        return files.case(1, *((bad, "problems/ok") if which == "input" else ("problems/ok", bad)))

    with pytest.raises(UnsafePath):
        case("../outside/secret")
    with pytest.raises(FileNotFoundError):
        case("problems/missing")
    with pytest.raises(FileNotFoundError):
        case("problems")  # a folder


# ---- the run folder -------------------------------------------------------------------------------------

def test_a_new_run_folder_holds_only_an_empty_out(files: Files, data: Path):
    run = files.new_run(1042, 1)
    folder = data.resolve() / "runs" / "1042" / "a1"
    assert run == RunFolder(folder) and tree(data / "runs") == {"1042": None, "1042/a1": None, "1042/a1/out": None}


def test_the_host_keeps_its_files_outside_the_mounted_folder(files: Files):
    """R1: only out/ is mounted (and job/, read-only, for an extracted zip); everything the server writes or
    reads for an attempt lies beside it."""
    run = files.new_run(1042, 1)
    ours = [run.spec, run.compile_log, run.main_check, run.case_output(3), run.case_output(100), run.stdout, run.stderr,
            run.result]
    assert [path.name for path in ours] == ["spec.json", "compile.txt", "main.txt", "03.txt", "100.txt", "stdout.txt",
                                            "stderr.txt", "result.json"]
    assert all(path.parent == run.folder for path in [*ours, run.out, run.job])
    assert len({*ours, run.out, run.job}) == 10 and run.out.name == "out" and run.job.name == "job"


def test_each_attempt_has_a_folder_of_its_own(files: Files):
    first = files.new_run(1042, 1)
    first.compile_log.write_bytes(b"first")
    second = files.new_run(1042, 2)
    other = files.new_run(1043, 1)
    assert len({first.folder, second.folder, other.folder}) == 3
    assert first.compile_log.read_bytes() == b"first" and not second.compile_log.exists()


def test_a_stale_run_folder_is_moved_aside(files: Files, data: Path, json_log: Path):
    """Catches a folder of an older database used again (its binary, outputs and result file would speak for
    this attempt), and one deleted: the server may not be able to delete what user 65534 left, so it is renamed
    and stays whole."""
    stale = {"01.txt": b"7\n", "result.json": b"{}", "spec.json": b"{}", "out": None, "out/prog": b"old binary",
             "out/Main.class": b"old class"}
    old = data / "runs" / "1042" / "a1"
    (old / "out").mkdir(parents=True)
    for name, content in stale.items():
        if content is not None:
            (old / name).write_bytes(content)
    run = files.new_run(1042, 1)
    assert tree(run.folder) == {"out": None}
    aside = [p for p in (data / "runs" / "1042").iterdir() if p.name != "a1"]
    assert len(aside) == 1 and aside[0].name.startswith("a1.stale-") and tree(aside[0]) == stale
    line, = logged(json_log, "run_folder_stale")
    assert line["level"] == "WARNING" and line["job_id"] == 1042 and line["attempt_no"] == 1
    assert Path(line["path"]).name == aside[0].name and line["kind"] == "folder"


@pytest.mark.parametrize("kind", ["folder", "file", "link"])
def test_the_log_says_what_was_there_and_how_old_it_is(files: Files, data: Path, tmp_path: Path, json_log: Path,
                                                       kind: str):
    """A folder of last week is an older database's; one of a second ago is an attempt that was dispatched twice."""
    (data / "runs" / "1042").mkdir()
    old = data / "runs" / "1042" / "a1"
    if kind == "link":
        link_folder(old, tmp_path / "outside")
    elif kind == "file":
        old.write_bytes(b"1")
    else:
        old.mkdir()
    if kind != "link":
        os.utime(old, (1_700_000_000, 1_700_000_000))
    files.new_run(1042, 1)
    line, = logged(json_log, "run_folder_stale")
    assert line["kind"] == kind
    modified = datetime.fromisoformat(line["modified"])
    assert modified.tzinfo is not None
    if kind != "link":
        assert modified == datetime.fromtimestamp(1_700_000_000, UTC)


def test_a_stale_file_is_moved_aside(files: Files, data: Path):
    (data / "runs" / "1042").mkdir()
    (data / "runs" / "1042" / "a1").write_bytes(b"a file")
    assert tree(files.new_run(1042, 1).folder) == {"out": None}
    aside, = (p for p in (data / "runs" / "1042").iterdir() if p.name != "a1")
    assert aside.read_bytes() == b"a file"


def test_a_stale_link_is_moved_aside_and_never_followed(files: Files, data: Path, tmp_path: Path):
    """Catches a link at the attempt's path that is followed, emptied or deleted through (a junction on Windows)."""
    (data / "runs" / "1042").mkdir()
    link_folder(data / "runs" / "1042" / "a1", tmp_path / "outside")
    run = files.new_run(1042, 1)
    assert tree(run.folder) == {"out": None}
    assert run.folder.resolve() == data.resolve() / "runs" / "1042" / "a1"
    assert tree(tmp_path / "outside") == {"secret": b"secret"}


def test_a_stale_link_to_nothing_is_moved_aside(files: Files, data: Path, tmp_path: Path):
    """Catches a check with exists(), which a link that leads nowhere passes: the folder could not be made."""
    (data / "runs" / "1042").mkdir()
    gone = tmp_path / "gone"
    gone.mkdir()
    link_folder(data / "runs" / "1042" / "a1", gone)
    gone.rmdir()
    assert tree(files.new_run(1042, 1).folder) == {"out": None} and not gone.exists()


def test_moving_aside_twice_keeps_both(files: Files, data: Path):
    """Catches a fixed name for what was moved aside: the second move would fail or overwrite the first."""
    for _ in range(3):
        files.new_run(1042, 1)
    assert len(list((data / "runs" / "1042").iterdir())) == 3


@pytest.mark.parametrize("which", ["runs", "job"])
def test_a_run_folder_is_never_made_through_a_link(data: Path, tmp_path: Path, which: str):
    """Catches a runs folder, or a job's folder in it, that leads out of DATA_DIR."""
    if which == "runs":
        (data / "runs").rmdir()
        link_folder(data / "runs", tmp_path / "outside")
    else:
        link_folder(data / "runs" / "1042", tmp_path / "outside")
    with pytest.raises(UnsafePath):
        Files(data).new_run(1042, 1)
    assert tree(tmp_path / "outside") == {"secret": b"secret"}


def test_a_link_to_another_jobs_folder_is_refused(files: Files, data: Path):
    """Catches a check for "inside DATA_DIR" alone: job 1042 must not run in job 7's folder."""
    (data / "runs" / "7").mkdir()
    link_folder(data / "runs" / "1042", data / "runs" / "7")
    with pytest.raises(UnsafePath):
        files.new_run(1042, 1)
    assert tree(data / "runs" / "7") == {}


@pytest.mark.parametrize("bad", [0, -1, True, "1042", "1042/../7", "..", None, 1.0])
def test_ids_must_be_positive_integers(files: Files, data: Path, bad: Any):
    """Catches an id that reaches a path as text."""
    for job_id, attempt_no in ((bad, 1), (1042, bad)):
        with pytest.raises(ValueError):
            files.new_run(job_id, attempt_no)
    assert tree(data / "runs") == {}


@pytest.mark.skipif(WINDOWS, reason="chmod sets only the read-only flag on Windows; C-4 runs this on Linux")
@pytest.mark.parametrize("umask", [0o022, 0o077, 0o000])
def test_only_the_sandbox_folder_is_open_to_others(files: Files, umask: int):
    """Plan 9.1 and R1: the sandbox user 65534 writes to out/ through its mount, and no other local account
    reaches it, because the attempt's folder is the server's alone, whatever the umask."""
    old = os.umask(umask)
    try:
        runs = [files.new_run(1042, 1)]
        runs[0].folder.parent.chmod(0o777)  # as an older server may have left it
        runs.append(files.new_run(1042, 2))
    finally:
        os.umask(old)
    for run in runs:  # the job's folder too: whoever may write to it can put an a1 of their own there
        assert [stat.S_IMODE(p.stat().st_mode) for p in (run.folder.parent, run.folder, run.out)] == [0o700, 0o700,
                                                                                                    0o777]


# ---- E1-2: a Run's inputs, samples, and what goes once a job has ended ------------------------------------

def test_a_runs_inputs_come_in_k_order_with_their_samples(files: Files, data: Path):
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    write_inputs(folder, b"1", b"", b"3", samples=(2, None, 5))
    inside = folder.resolve() / "inputs"
    assert files.payload(REF, with_inputs=True).inputs == (
        InputFile(1, 2, inside / "1.in"), InputFile(2, None, inside / "2.in"), InputFile(3, 5, inside / "3.in"))


@pytest.mark.parametrize("listing", [
    b"x" * 4097, b"not json", b"{}", b"[]", json.dumps([{"k": k, "sample": None} for k in range(1, 7)]).encode(),
    b'[{"k": 2, "sample": null}]', b'[{"k": 1}]', b'[{"k": 1, "sample": null, "extra": 1}]',
    b'[{"k": 1, "sample": 0}]', b'[{"k": 1, "sample": 6}]', b'[{"k": 1, "sample": true}]', b'[{"k": true, "sample": null}]',
    b'[{"k": 1, "sample": "1"}]', b'[1]', b"\xff",
])
def test_an_input_list_that_e2_does_not_write_is_refused(files: Files, data: Path, listing: bytes):
    """D-194's inputs.json, read at most 4 KiB, then checked entry by entry: 1 to 5 inputs, k from 1 in order, a
    sample of null or 1 to 5 (a bool is no number). Catches a check that lets a sixth input or a sample 0 through."""
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    write_inputs(folder, *([b""] * 6))
    (folder / "inputs.json").write_bytes(listing)
    with pytest.raises(BadPayload):
        files.payload(REF, with_inputs=True)


@pytest.mark.parametrize("broken", ["no folder", "folder is a link", "an input is missing", "an input is a folder",
                                    "an input is too large"])
def test_an_input_that_is_not_a_plain_file_under_the_cap_is_refused(files: Files, data: Path, tmp_path: Path,
                                                                    broken: str):
    """Each input is checked by lstat before anything runs (the hostile input budget): never read here."""
    files = Files(data, max_input_bytes=4)
    folder = data / REF
    folder.mkdir()
    (folder / "prog.c").write_bytes(b"source")
    write_inputs(folder, b"1234", b"1234")
    inputs = folder / "inputs"
    if broken == "no folder":
        for path in inputs.iterdir():
            path.unlink()
        inputs.rmdir()
    elif broken == "folder is a link":
        for path in inputs.iterdir():
            path.unlink()
        inputs.rmdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        for k in (1, 2):
            (elsewhere / f"{k}.in").write_bytes(b"1")
        link_folder(inputs, elsewhere)
    elif broken == "an input is missing":
        (inputs / "2.in").unlink()
    elif broken == "an input is a folder":
        (inputs / "2.in").unlink()
        (inputs / "2.in").mkdir()
    else:
        (inputs / "2.in").write_bytes(b"12345")
    with pytest.raises(BadPayload):
        files.payload(REF, with_inputs=True)


def test_a_sample_is_found_in_the_problems_folder_or_is_none(files: Files, data: Path):
    """D-93: samples/<n>.in and samples/<n>.out beside the problem's statement; a sample it does not have is None."""
    samples = data / "problems" / "12" / "samples"
    samples.mkdir(parents=True)
    (samples / "1.in").write_bytes(b"1\n")
    (samples / "1.out").write_bytes(b"1\n")
    (samples / "2.in").write_bytes(b"2\n")
    assert files.sample(12, 1) == CaseFiles(1, samples.resolve() / "1.in", samples.resolve() / "1.out")
    assert files.sample(12, 2) is None and files.sample(12, 3) is None and files.sample(13, 1) is None
    for problem_id, n in ((12, 0), (12, 6), (0, 1), (12, True)):
        with pytest.raises(ValueError):
            files.sample(problem_id, n)


def test_reads_stop_at_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """same_bytes() and read_capped() read at most cap + 1 bytes of a file, whatever its size."""
    small, same, big = tmp_path / "small", tmp_path / "same", tmp_path / "big"
    small.write_bytes(b"12345")
    same.write_bytes(b"12345")
    big.write_bytes(b"1" * (1 << 20))
    sizes: list[int] = []
    real_open = open

    def counting(path: Any, mode: str = "r", *args: Any, **rest: Any) -> Any:
        file = real_open(path, mode, *args, **rest)
        real_read = file.read

        def read(size: int = -1) -> bytes:
            data = real_read(size)
            sizes.append(len(data))
            return data

        file.read = read
        return file

    monkeypatch.setattr(files_module, "open", counting, raising=False)
    assert files_module.read_capped(small, 5) == b"12345" and files_module.read_capped(big, 5) is None
    assert files_module.same_bytes(small, same, 5) and not files_module.same_bytes(small, big, 5)
    assert not files_module.same_bytes(big, big, 5)  # larger than the cap equals nothing
    assert max(sizes) == 6


def test_prune_keeps_only_what_it_is_told(files: Files, data: Path, tmp_path: Path):
    """The owner's bound: everything else goes, out/ with its tree; a link in out/ is removed, never followed."""
    run = files.new_run(1042, 1)
    for name in ("compile.txt", "cases.json", "01.txt", "02.txt", "spec.json", "main.txt"):
        (run.folder / name).write_bytes(name.encode())
    (run.out / "deep" / "deeper").mkdir(parents=True)
    (run.out / "deep" / "deeper" / "prog").write_bytes(b"binary")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "kept").write_bytes(b"kept")
    link_folder(run.out / "away", victim)
    files_module.prune(run, {"compile.txt", "cases.json", "01.txt"}, job_id=1042, attempt_id=77)
    assert sorted(path.name for path in run.folder.iterdir()) == ["01.txt", "cases.json", "compile.txt"]
    assert (victim / "kept").read_bytes() == b"kept"


def test_prune_goes_on_past_what_it_cannot_remove(files: Files, data: Path, monkeypatch: pytest.MonkeyPatch,
                                                  json_log: Path):
    """What user 65534 left may not be the server's to delete (D-144): logged, and the rest still goes."""
    run = files.new_run(1042, 1)
    for name in ("a.txt", "b.txt", "c.txt"):
        (run.folder / name).write_bytes(b"x")
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "b.txt":
            raise PermissionError(errno.EACCES, "not ours", str(self))
        real(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    files_module.prune(run, set(), job_id=1042, attempt_id=77)
    assert sorted(path.name for path in run.folder.iterdir()) == ["b.txt"]
    line, = logged(json_log, "attempt_cleanup_failed")
    assert line["level"] == "ERROR" and line["path"].endswith("b.txt")


def test_cut_to_keeps_the_first_bytes(tmp_path: Path):
    long, short = tmp_path / "long", tmp_path / "short"
    long.write_bytes(b"x" * 5000)
    short.write_bytes(b"y" * 10)
    files_module.cut_to(long, 4096)
    files_module.cut_to(short, 4096)
    assert long.read_bytes() == b"x" * 4096 and short.read_bytes() == b"y" * 10


@pytest.mark.parametrize("what", ["folder", "link", "nothing"])
def test_remove_run_removes_one_attempt_and_follows_no_link(files: Files, data: Path, tmp_path: Path, what: str):
    first, second = files.new_run(1042, 1), files.new_run(1042, 2)
    (first.out / "prog").write_bytes(b"binary")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "kept").write_bytes(b"kept")
    if what == "link":
        files_module.remove_tree(first.folder)
        link_folder(first.folder, victim)
    elif what == "nothing":
        files_module.remove_tree(first.folder)
    files.remove_run(1042, 1, 77)
    assert not os.path.lexists(first.folder) and second.folder.is_dir()
    assert (data / "runs" / "1042").is_dir() and (victim / "kept").read_bytes() == b"kept"


def test_remove_run_never_goes_through_a_linked_job_folder(files: Files, data: Path, tmp_path: Path, json_log: Path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "a1").mkdir(parents=True)
    link_folder(data / "runs" / "1042", elsewhere)
    files.remove_run(1042, 1, 77)
    assert (elsewhere / "a1").is_dir()
    assert logged(json_log, "attempt_cleanup_failed")[0]["job_id"] == 1042
