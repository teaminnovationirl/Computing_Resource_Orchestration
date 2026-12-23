"""DockerRunner.exec on real containers (E1-3a, plan "Tests"): capture, caps, merge and drop; stdin from a file and
empty; the flood, its bytes counted; exit codes a program gives, 125 to 127 included; peak memory per command; a FIFO
or a link at the peak file's path."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.e1_execution.docker_runner import CHUNK_BYTES, FLOOD_BYTES
from tests.e1.boxes import Box, Boxes

pytestmark = pytest.mark.docker

CAP = 65536
HELLO = b'#include <stdio.h>\nint main(void) { puts("hello"); return 0; }\n'


@pytest.fixture
def box(boxes: Boxes) -> Box:
    return boxes.start(files={"prog.c": HELLO})


def records(log: Path, event: str) -> list[dict[str, Any]]:
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [record for record in map(json.loads, lines) if record["event"] == event]


def test_stdout_and_stderr_are_kept_apart(box: Box) -> None:
    said = box.sh("echo out; echo err >&2")
    assert (said.out, said.err) == (b"out\n", b"err\n")
    assert (said.result.exit_code, said.result.timed_out, said.result.oom_killed) == (0, False, False)


def test_merged_stderr_goes_to_the_output_file(box: Box) -> None:
    said = box.run("/bin/sh", "-c", "echo out; echo err >&2", merge=True)
    assert sorted(said.out.splitlines()) == [b"err", b"out"]


def test_stderr_with_no_file_is_dropped(box: Box) -> None:
    said = box.run("/bin/sh", "-c", "echo out; echo err >&2", err=False)
    assert said.out == b"out\n"


def test_each_file_keeps_its_first_cap_bytes(box: Box) -> None:
    said = box.sh("head -c 100000 /dev/zero; head -c 70000 /dev/zero >&2", cap=CAP)
    assert (len(said.out), said.result.output_truncated) == (CAP, True)
    assert (len(said.err), said.result.stderr_truncated) == (CAP, True)
    assert said.result.exit_code == 0


def test_stdin_comes_from_a_file_byte_for_byte_and_none_is_empty(box: Box) -> None:
    given = bytes(range(256)) * 1000 + b"\r\n\x1a\x00"
    assert box.run("cat", stdin=given, cap=1 << 20).out == given
    empty = box.run("cat")
    assert (empty.out, empty.result.exit_code) == (b"", 0)


def test_a_stdout_flood_ends_as_exit_0_truncated_after_cap_plus_flood_bytes(box: Box, json_log: Path) -> None:
    """Catches no flood bound (planted bug 7): the program then runs to its timeout, read all the while."""
    said = box.run("cat", "/dev/zero", cap=CAP, timeout_s=60)
    assert (said.result.exit_code, said.result.output_truncated, said.result.timed_out) == (0, True, False)
    assert len(said.out) == CAP
    (flood,) = records(json_log, "exec_flood_ended")
    assert CAP + FLOOD_BYTES < flood["stdout_read"] <= CAP + FLOOD_BYTES + CHUNK_BYTES
    assert box.sh("echo next").out == b"next\n"


def test_a_flood_of_dropped_stderr_ends_the_same_way(box: Box, json_log: Path) -> None:
    said = box.run("/bin/sh", "-c", "cat /dev/zero >&2", err=False, cap=CAP, timeout_s=60)
    assert (said.result.exit_code, said.result.output_truncated, said.result.timed_out) == (0, True, False)
    (flood,) = records(json_log, "exec_flood_ended")
    assert FLOOD_BYTES < flood["stderr_read"] <= FLOOD_BYTES + CHUNK_BYTES


def test_exit_codes_the_program_gives_are_its_own_125_to_127_included(box: Box) -> None:
    for code in (1, 3, 124, 125, 126, 127, 137, 255):
        said = box.sh(f"exit {code}")
        assert (said.result.exit_code, said.result.timed_out, said.result.oom_killed) == (code, False, False), code
    assert box.run("/out/missing").result.exit_code == 127  # no such file: GNU time's code, still the program's
    assert box.run("/etc/passwd").result.exit_code == 126  # not executable


def test_peak_memory_is_each_commands_own_never_the_compiles(box: Box) -> None:
    big = box.run("python3", "-c", "x = b'x' * (150 << 20)")
    assert big.result.peak_ram_mib is not None and 150 <= big.result.peak_ram_mib < 200
    small = box.run("true")
    assert small.result.peak_ram_mib is not None and small.result.peak_ram_mib < 10
    compiled = box.run("gcc", "-O2", "-o", "/out/prog", "/job/prog.c", merge=True)
    assert compiled.result.exit_code == 0, compiled.out
    ran = box.run("/out/prog")
    assert ran.out == b"hello\n"
    assert compiled.result.peak_ram_mib is not None and ran.result.peak_ram_mib is not None
    assert ran.result.peak_ram_mib < compiled.result.peak_ram_mib


def test_a_fifo_or_a_link_at_the_peak_path_gives_no_peak_and_no_hang(box: Box) -> None:
    fifo = box.sh("rm -f /tmp/.orch-peak; mkfifo /tmp/.orch-peak", timeout_s=10)
    assert (fifo.result.exit_code, fifo.result.timed_out, fifo.result.peak_ram_mib) == (0, False, None)
    link = box.sh("rm -f /tmp/.orch-peak; ln -s /proc/self/status /tmp/.orch-peak", timeout_s=10)
    assert (link.result.exit_code, link.result.timed_out, link.result.peak_ram_mib) == (0, False, None)
    assert box.run("true").result.peak_ram_mib is not None  # the next command's prologue clears the path


def test_a_number_the_program_wrote_before_it_was_killed_is_no_measured_peak(box: Box) -> None:
    """D-342: the kill ends GNU time too, so nothing writes over the program's own number."""
    forge = "rm -f /tmp/.orch-peak; echo 102400 >/tmp/.orch-peak; "
    flood = box.sh(forge + "exec cat /dev/zero", timeout_s=60)
    assert (flood.result.output_truncated, flood.result.timed_out, flood.result.peak_ram_mib) == (True, False, None)
    late = box.sh(forge + "exec sleep 30", timeout_s=2)
    assert (late.result.timed_out, late.result.peak_ram_mib) == (True, None)
