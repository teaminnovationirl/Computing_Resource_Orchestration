"""Slice E1-3a, design 13 (the owner's Must 1, D-272): on SANDBOX_BACKEND=docker the server sets the capacity at every
start from docker info: NCPU x 1000 millicores and MemTotal in MiB, less ENGINE_HEADROOM_* always, less
HOST_HEADROOM_MILLICORES always and HOST_HEADROOM_MIB only when Docker shares the server's OS (the server runs on Linux
and its /proc/meminfo MemTotal is Docker's); reserved = ceil(10%) on top; GPU rows as GPU_MODE says. The start is
refused when a total is 0 or less, when one Run of every judge language cannot fit, and by apply()'s own refusals; an
ML profile that does not fit gets one WARNING.

The oracle is D-272 and design 13; every number below is worked by hand. The machine: 16 CPUs and a MemTotal of
16,333,128 kB, which is 15,950 MiB.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import app.e3_allocation as e3
from app.common.db import tx
from app.common.types import Vector
from app.config import Config
from app.e3_allocation.capacity import CapacityError, Row, docker_rows, load_docker
from app.e4_monitoring.state import transition
from tests.helpers import TempDb, assert_invariants, logged, make_job

KIB = 16333128
INFO: dict[str, Any] = {"NCPU": 16, "MemTotal": KIB * 1024, "CgroupVersion": "2"}
MIB = 15950


def meminfo(tmp_path: Path, kib: int = KIB) -> Path:
    path = tmp_path / "meminfo"
    path.write_text(f"MemTotal:       {kib} kB\nMemFree:         1048576 kB\n", encoding="ascii")
    return path


def rows(info: dict[str, Any], config: Config, tmp_path: Path, platform: str, kib: int = KIB) -> list[Row]:
    return docker_rows(info, config, meminfo_path=meminfo(tmp_path, kib), platform=platform).rows


@pytest.mark.parametrize(("platform", "kib", "shared", "ram"), [
    ("linux", KIB, True, MIB - 1024 - 2048),        # native Linux, a VM holding both, WSL2 with Docker Desktop
    ("win32", KIB, False, MIB - 1024),              # Docker Desktop's VM: its memory is its own
    ("linux", KIB // 2, False, MIB - 1024),         # a Linux server beside another kernel's Docker
])
def test_the_hosts_memory_headroom_applies_only_when_docker_shares_the_servers_os(
        tmp_path: Path, platform: str, kib: int, shared: bool, ram: int):
    """Catches planted bug 9: the host's memory headroom taken under Docker Desktop, or left out natively. The CPU
    headroom is taken in every case: a VM's vCPUs run on the cores the server and the OS run on."""
    machine = docker_rows(INFO, Config(), meminfo_path=meminfo(tmp_path, kib), platform=platform)
    assert (machine.ncpu, machine.mem_total_mib, machine.shared) == (16, MIB, shared)
    assert machine.rows == [Row("cpu", None, 16000 - 1000 - 1000), Row("ram", None, ram)]
    assert machine.unfit == ("ml_profile_gpu",)  # GPU_MODE none: no GPU for the GPU profile


@pytest.mark.parametrize(("setting", "value", "cpu", "ram"), [
    ("engine_headroom_millicores", 500, 14500, MIB - 1024 - 2048),
    ("engine_headroom_mib", 512, 14000, MIB - 512 - 2048),
    ("host_headroom_millicores", 0, 15000, MIB - 1024 - 2048),
    ("host_headroom_mib", 4096, 14000, MIB - 1024 - 4096),
])
def test_each_headroom_is_its_setting(tmp_path: Path, setting: str, value: int, cpu: int, ram: int):
    config = Config.from_env({setting.upper(): str(value)})  # as .env sets it
    assert rows(INFO, config, tmp_path, "linux") == [Row("cpu", None, cpu), Row("ram", None, ram)]


def test_gpu_rows_as_gpu_mode_says(tmp_path: Path):
    assert [row for row in rows(INFO, Config(gpu_mode="none"), tmp_path, "win32") if row.kind == "gpu"] == []
    simulated = docker_rows(INFO, Config(gpu_mode="simulated"), platform="win32")
    assert [row for row in simulated.rows if row.kind == "gpu"] == [Row("gpu", 0, 16384), Row("gpu", 1, 16384)]
    assert simulated.unfit == ()
    with pytest.raises(CapacityError, match="E1-3b"):
        docker_rows(INFO, Config(gpu_mode="nvidia"), platform="win32")


@pytest.mark.parametrize("info", [
    {}, {"NCPU": 16}, {"MemTotal": KIB * 1024}, {"NCPU": "16", "MemTotal": KIB * 1024},
    {"NCPU": True, "MemTotal": KIB * 1024}, {"NCPU": 0, "MemTotal": KIB * 1024}, {"NCPU": 16, "MemTotal": -1},
    {"NCPU": 16, "MemTotal": 1.5e10},
])
def test_docker_info_without_whole_numbers_is_refused(info: dict[str, Any]):
    with pytest.raises(CapacityError, match="docker info"):
        docker_rows(info, Config(), platform="win32")


@pytest.mark.parametrize(("info", "words"), [
    ({"NCPU": 2, "MemTotal": KIB * 1024}, "cpu total 0 millicores"),            # 2,000 less 2,000
    ({"NCPU": 16, "MemTotal": 1024 << 20}, "ram total 0 MiB"),                   # 1,024 less 1,024
    ({"NCPU": 3, "MemTotal": KIB * 1024}, "900 millicores"),                     # 1,000 total, 100 reserved
    ({"NCPU": 16, "MemTotal": 1590 << 20}, "509 MiB"),                           # 566 total, 57 reserved
])
def test_a_machine_that_cannot_run_one_job_of_every_judge_language_is_refused(info: dict[str, Any], words: str):
    """Design 13: a total of 0 or less, or an allocatable total below the largest judge profile (1,000 millicores
    and 512 MiB, from the settings), refuses the start, naming the numbers and the settings to change. 1,590 MiB less
    1,024 is 566, reserved 57, 509 allocatable; 1,600 MiB would leave 518, which fits."""
    with pytest.raises(CapacityError, match=words):
        docker_rows(info, Config(), platform="win32")
    assert docker_rows({"NCPU": 16, "MemTotal": 1600 << 20}, Config(), platform="win32").rows[1] == Row("ram", None, 576)


def test_the_largest_judge_profile_comes_from_the_settings():
    """A Java profile of 2,000 millicores needs 2,223 total: 4 CPUs (2,000 after the headroom, 1,800 allocatable) no
    longer do, 5 do."""
    with pytest.raises(CapacityError, match="2000 millicores"):
        docker_rows({"NCPU": 4, "MemTotal": KIB * 1024}, Config(run_profile_java="2000,384"), platform="win32")
    docker_rows({"NCPU": 5, "MemTotal": KIB * 1024}, Config(run_profile_java="2000,384"), platform="win32")


def test_load_docker_writes_the_rows_and_logs_them(s0: TempDb, tmp_path: Path, json_log: Path):
    """The seed's S0 becomes this machine: the same ids, the GPUs gone (GPU_MODE none); one capacity_applied line
    with what was read, each headroom and each row, and one WARNING for the GPU profile."""
    free = load_docker(INFO, Config(), meminfo_path=meminfo(tmp_path), platform="win32")
    assert [tuple(row) for row in free] == [(1, "cpu", None, 14000, 1400, 12600),
                                            (2, "ram", None, MIB - 1024, 1493, MIB - 1024 - 1493)]
    [applied] = logged(json_log, "capacity_applied")
    assert {key: applied[key] for key in ("ncpu", "mem_total_mib", "shared", "engine_headroom_millicores",
                                          "engine_headroom_mib", "host_headroom_millicores", "host_headroom_mib")} == {
        "ncpu": 16, "mem_total_mib": MIB, "shared": False, "engine_headroom_millicores": 1000,
        "engine_headroom_mib": 1024, "host_headroom_millicores": 1000, "host_headroom_mib": 0}
    assert applied["rows"] == [
        {"resource_id": 1, "kind": "cpu", "gpu_index": None, "total": 14000, "reserved": 1400, "free": 12600},
        {"resource_id": 2, "kind": "ram", "gpu_index": None, "total": 14926, "reserved": 1493, "free": 13433}]
    [warning] = logged(json_log, "ml_profile_unfit")
    assert warning["level"] == "WARNING" and warning["profiles"] == ["ml_profile_gpu"]
    assert_invariants()


def test_load_docker_refuses_while_an_allocation_is_open(s0: TempDb):
    """A recovery that the reconciliation could not finish still holds its allocation: a start that would change the
    capacity (here S0 to this machine) is refused."""
    make_job("running")
    with pytest.raises(CapacityError, match="still open after the reconciliation"):
        load_docker(INFO, Config(), platform="win32")
    assert_invariants()


VERSIONS = "SELECT resource_id, xmin::text FROM resources ORDER BY resource_id"  # a write makes a new row version


def test_an_unchanged_machine_is_left_as_it_is_while_an_allocation_is_open(s0: TempDb, json_log: Path):
    """E13-CR-4b, the owner's answer of 2026-12-08: a recovery the reconciliation could not finish (a box Docker cannot
    remove) keeps its allocation open, and the next start on the same machine is no longer refused: the rows already
    hold the numbers computed, so nothing is written and capacity_applied says so. A real change is still refused while
    the allocation is open (here one CPU less: the same rows, another total). Catches the refusal of an unchanged
    machine, a skip that writes anyway, and a skip that compares the rows but not their numbers."""
    load_docker(INFO, Config(), platform="win32")  # the first start on this machine: S0 becomes it
    make_job("running")  # 1,000 millicores and 512 MiB, its allocation open
    with tx("E3") as t:
        before = t.execute(VERSIONS).fetchall()
    free = load_docker(INFO, Config(), platform="win32")
    assert [tuple(row) for row in free] == [(1, "cpu", None, 14000, 1400, 11600),
                                            (2, "ram", None, 14926, 1493, 12921)]
    with tx("E3") as t:
        assert t.execute(VERSIONS).fetchall() == before
    assert [line["changed"] for line in logged(json_log, "capacity_applied")] == [True, False]
    with pytest.raises(CapacityError, match="still open after the reconciliation"):
        load_docker({**INFO, "NCPU": 15}, Config(), platform="win32")
    assert_invariants()


def test_load_docker_names_the_fix_when_history_holds_a_gpu(s0: TempDb):
    """GPU_MODE none deletes the seed's GPU rows; one that allocation history names cannot go, and the refusal names
    the fix (design 13): reset the database or set GPU_MODE=simulated."""
    job = make_job("running", Vector(100, 64, 1024))
    with tx("E1") as cur:
        transition(cur, job, "completed", "E1", "test: completed")
    e3.release(job)
    with pytest.raises(CapacityError, match="GPU_MODE=simulated"):
        load_docker(INFO, Config(), platform="win32")
    load_docker(INFO, Config(gpu_mode="simulated"), platform="win32")
    assert_invariants()
