"""The capacity profiles of the resources table (plan 6.5, slice A-3; E1-3's design 13, D-272): E3 owns resources, so
the rows, their reserve and their write live here, for scripts/capacity.py's CLI and for the server's capacity step.

s0 is the S0 benchmark machine: 32,000 millicores, 131,072 MiB of RAM and two GPUs of 16,384 MiB. host reads this
machine: os.cpu_count(), MemTotal from /proc/meminfo, and the GPUs that GPU_MODE names (none; two simulated GPUs of
16,384 MiB; or nvidia-smi). docker reads the Docker machine from docker info, less the headrooms (docker_rows()); the
server applies it at every start on SANDBOX_BACKEND=docker, writing only when a number changed (load_docker()). Every
row gets reserved = ceil(10% of total), as resources_reserve_ck requires.

apply() refuses while any allocation is open, and never removes a GPU row that allocation history still names.
"""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, TypeGuard

import psycopg

from app.common.db import Tx, retrying, tx
from app.common.logging import log
from app.config import Config

S0_CPU_MILLICORES = 32000
S0_RAM_MIB = 131072
S0_VRAM_MIB = 16384          # each of the two S0 GPUs
SIMULATED_VRAM_MIB = 16384   # each of the two GPUs of GPU_MODE=simulated
NVIDIA_SMI = ["nvidia-smi", "--query-gpu=index,memory.total", "--format=csv,noheader,nounits"]
NVIDIA_SMI_TIMEOUT_S = 10
MEMINFO: Final = Path("/proc/meminfo")
MIB: Final = 1 << 20
# The settings whose largest part one judge job needs: every language of a Run, and a Submit's CPU (D-165, D-166).
JUDGE_PROFILES: Final = ("run_profile_c", "run_profile_cpp", "run_profile_java", "run_profile_py")
ML_PROFILES: Final = ("ml_profile_cpu", "ml_profile_gpu")

LOCK_ALL = "SELECT resource_id FROM resources ORDER BY resource_id FOR UPDATE"
ANY_OPEN = "SELECT EXISTS (SELECT 1 FROM allocations WHERE status = 'open')"
CURRENT = "SELECT resource_id, kind, gpu_index FROM resources"
HELD = "SELECT kind, gpu_index, total, reserved FROM resources"
USED = ("SELECT DISTINCT r.gpu_index FROM resources r JOIN allocation_items i USING (resource_id) "
        "WHERE r.resource_id = ANY(%s) ORDER BY r.gpu_index")
UPDATE = "UPDATE resources SET total = %s, reserved = %s WHERE resource_id = %s"
INSERT = "INSERT INTO resources (kind, gpu_index, total, reserved) VALUES (%s, %s, %s, %s)"
DELETE = "DELETE FROM resources WHERE resource_id = ANY(%s)"
FREE = ("SELECT resource_id, kind, gpu_index, total, reserved, total - reserved - allocated "
        "FROM resources ORDER BY resource_id")


class CapacityError(Exception):
    """The profile cannot be read or applied. Raised before any write, so nothing changes."""


class AllocationOpen(CapacityError):
    """apply(): an allocation is open, so the capacity cannot change under it."""


class GpuInHistory(CapacityError):
    """apply(): allocation history names a GPU row that the profile leaves out."""

    def __init__(self, gpus: list[str]) -> None:
        super().__init__(f"cannot remove GPU {', '.join(gpus)}: allocation_items still name the row; "
                         "keep it in the profile")
        self.gpus = gpus


def reserve(total: int) -> int:
    """ceil(10% of total) in integers, the rule resources_reserve_ck enforces (invariant 7)."""
    return (total + 9) // 10


@dataclass(frozen=True)
class Row:
    """One wanted resources row: cpu in millicores, ram and gpu in MiB."""
    kind: str
    gpu_index: int | None
    total: int

    @property
    def reserved(self) -> int:
        return reserve(self.total)

    @property
    def allocatable(self) -> int:
        return self.total - self.reserved


class Free(NamedTuple):
    """One resources row after the write; free = total - reserved - allocated."""
    resource_id: int
    kind: str
    gpu_index: int | None
    total: int
    reserved: int
    free: int


def s0_rows() -> list[Row]:
    return [Row("cpu", None, S0_CPU_MILLICORES), Row("ram", None, S0_RAM_MIB),
            Row("gpu", 0, S0_VRAM_MIB), Row("gpu", 1, S0_VRAM_MIB)]


def host_rows(gpu_mode: str, cpu_count: int | None = None,
              meminfo_path: Path = MEMINFO,
              nvidia_smi: Callable[[], str] | None = None) -> list[Row]:
    """The rows of this machine. Every outside call happens here, before any transaction."""
    cpus = os.cpu_count() if cpu_count is None else cpu_count
    if not cpus:
        raise CapacityError("the number of CPUs is unknown")
    rows = [Row("cpu", None, cpus * 1000), Row("ram", None, _mem_total_kib(meminfo_path, "--profile host") // 1024)]
    if gpu_mode == "simulated":
        rows += [Row("gpu", index, SIMULATED_VRAM_MIB) for index in (0, 1)]
    elif gpu_mode == "nvidia":
        rows += _nvidia_gpus(nvidia_smi or _run_nvidia_smi)
    return rows


@dataclass(frozen=True)
class Machine:
    """What docker_rows() read of a Docker machine and made of it, for the capacity_applied line."""
    ncpu: int
    mem_total_mib: int
    shared: bool               # Docker shares the server's OS: the host's memory headroom applies
    rows: list[Row]
    unfit: tuple[str, ...]     # the ML profiles that cannot run here, for one WARNING


def docker_rows(info: Mapping[str, Any], config: Config, *, meminfo_path: Path = MEMINFO,
                platform: str = sys.platform) -> Machine:
    """The rows of the Docker machine that docker info describes (E1-3's design 13, D-272): cpu = NCPU x 1000 and
    ram = MemTotal in MiB, less ENGINE_HEADROOM_MILLICORES and ENGINE_HEADROOM_MIB (Docker and the database) always,
    less HOST_HEADROOM_MILLICORES always and HOST_HEADROOM_MIB only when Docker shares the server's OS: the server
    runs on Linux and its MemTotal is Docker's (native Linux, a VM holding both, WSL2 beside Docker Desktop). A VM's
    vCPUs run on the cores the server and the OS run on, so the CPU headroom holds under Docker Desktop too; its memory
    is its own. GPU rows as GPU_MODE says; nvidia waits for slice E1-3b or X-7. CapacityError, naming the numbers and
    the settings to change, when docker info holds no whole NCPU and MemTotal above 0, when a total is 0 or less, and
    when an allocatable total cannot hold one judge job of every language (JUDGE_PROFILES, JUDGE_CPU_MILLICORES)."""
    ncpu, mem_bytes = info.get("NCPU"), info.get("MemTotal")
    if not _whole(ncpu) or not _whole(mem_bytes):
        raise CapacityError(f"docker info gives no whole NCPU and MemTotal above 0: NCPU {ncpu!r}, "
                            f"MemTotal {mem_bytes!r}")
    mem_total_mib = mem_bytes // MIB
    shared = platform == "linux" and _mem_total_kib(meminfo_path, "the capacity step") * 1024 == mem_bytes
    host_mib = config.host_headroom_mib if shared else 0
    cpu = ncpu * 1000 - config.engine_headroom_millicores - config.host_headroom_millicores
    ram = mem_total_mib - config.engine_headroom_mib - host_mib
    if cpu <= 0:
        raise CapacityError(f"cpu total {cpu} millicores: {ncpu} CPUs less ENGINE_HEADROOM_MILLICORES "
                            f"{config.engine_headroom_millicores} and HOST_HEADROOM_MILLICORES "
                            f"{config.host_headroom_millicores}; give Docker more CPUs or lower a headroom")
    if ram <= 0:
        raise CapacityError(f"ram total {ram} MiB: Docker's {mem_total_mib} MiB less ENGINE_HEADROOM_MIB "
                            f"{config.engine_headroom_mib} and HOST_HEADROOM_MIB {host_mib}; give Docker more memory "
                            "or lower a headroom")
    if config.gpu_mode == "nvidia":
        raise CapacityError("GPU_MODE=nvidia needs GPU pinning, which slice E1-3b or X-7 builds: set GPU_MODE to none "
                            "or simulated")
    gpus = [Row("gpu", index, SIMULATED_VRAM_MIB) for index in (0, 1)] if config.gpu_mode == "simulated" else []
    rows = [Row("cpu", None, cpu), Row("ram", None, ram), *gpus]
    _check_judge(rows[0], rows[1], config)
    return Machine(ncpu, mem_total_mib, shared, rows, _unfit_ml(rows, config))


def _whole(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _check_judge(cpu: Row, ram: Row, config: Config) -> None:
    """CapacityError unless one judge job of every language fits in what may be allocated (design 13): the largest CPU
    and the largest memory of the judge profiles, both read from the settings."""
    need_cpu = max(config.judge_cpu_millicores, *(config.profile(name)[0] for name in JUDGE_PROFILES))
    need_ram = max(config.profile(name)[1] for name in JUDGE_PROFILES)
    if cpu.allocatable < need_cpu:
        raise CapacityError(f"allocatable cpu {cpu.allocatable} millicores ({cpu.total} less the reserve "
                            f"{cpu.reserved}) is below the {need_cpu} millicores of one judge job (JUDGE_CPU_MILLICORES, "
                            "RUN_PROFILE_*): give Docker more CPUs or lower ENGINE_HEADROOM_MILLICORES or "
                            "HOST_HEADROOM_MILLICORES")
    if ram.allocatable < need_ram:
        raise CapacityError(f"allocatable ram {ram.allocatable} MiB ({ram.total} less the reserve {ram.reserved}) is "
                            f"below the {need_ram} MiB of one judge job (RUN_PROFILE_*): give Docker more memory or "
                            "lower ENGINE_HEADROOM_MIB or HOST_HEADROOM_MIB")


def _unfit_ml(rows: list[Row], config: Config) -> tuple[str, ...]:
    """The ML profiles that cannot run on rows: E2 refuses such a submit already (D-116); the server only warns."""
    cpu, ram = rows[0].allocatable, rows[1].allocatable
    vram = max((row.allocatable for row in rows if row.kind == "gpu"), default=0)
    unfit: list[str] = []
    for name in ML_PROFILES:
        need_cpu, need_ram, need_vram, _ = config.profile(name)
        if need_cpu > cpu or need_ram > ram or need_vram > vram:
            unfit.append(name)
    return tuple(unfit)


def _mem_total_kib(path: Path, needed_by: str) -> int:
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except OSError as exc:
        raise CapacityError(f"cannot read {path} ({exc.strerror}); {needed_by} needs Linux") from exc
    for line in lines:
        name, _, value = line.partition(":")
        fields = value.split()
        if name == "MemTotal" and len(fields) == 2 and fields[1] == "kB" and fields[0].isdigit():
            return int(fields[0])
    raise CapacityError(f"{path} has no MemTotal line in kB")


def _run_nvidia_smi() -> str:
    return subprocess.run(NVIDIA_SMI, capture_output=True, text=True, check=True,
                          timeout=NVIDIA_SMI_TIMEOUT_S).stdout


def _output_of(exc: Exception) -> str:
    """What a failed nvidia-smi printed, on one line. A timeout keeps bytes even with text=True."""
    streams = (getattr(exc, "stdout", None), getattr(exc, "stderr", None))
    text = " ".join(s.decode(errors="replace") if isinstance(s, bytes) else s for s in streams if s)
    return " ".join(text.split())


def _nvidia_gpus(run: Callable[[], str]) -> list[Row]:
    try:
        output = run()
    except (OSError, subprocess.SubprocessError) as exc:
        said = _output_of(exc)
        raise CapacityError(f"GPU_MODE is nvidia, but nvidia-smi failed: {exc}"
                            + (f" It said: {said}" if said else "")) from exc
    gpus: list[Row] = []
    for line in filter(str.strip, output.splitlines()):
        try:
            index, vram_mib = (int(field) for field in line.split(","))
        except ValueError:
            raise CapacityError(f"cannot read this nvidia-smi line: {line!r}") from None
        gpus.append(Row("gpu", index, vram_mib))
    if not gpus:
        raise CapacityError("GPU_MODE is nvidia, but nvidia-smi listed no GPU (D-44); "
                            "on a machine without GPUs use GPU_MODE=none")
    return gpus


def apply(conn: psycopg.Connection[Any] | Tx, rows: list[Row]) -> list[Free]:
    """Make the resources rows match rows, inside the caller's transaction, which already acts as
    e3_role. Every resources row is locked first, in resource_id order (invariant 2), so no
    allocation can start or commit between the checks and the writes. Rows are matched by kind and
    gpu_index and updated in place, so resource ids never change. Raises CapacityError before
    any write."""
    conn.execute(LOCK_ALL)
    open_row = conn.execute(ANY_OPEN).fetchone()
    if open_row is None or open_row[0]:  # EXISTS always returns one row
        raise AllocationOpen("an allocation is open; let every job end, then stop the server")
    # Read again after the lock: this also sees rows that another run added while this one waited.
    current = {(kind, gpu_index): rid for rid, kind, gpu_index in conn.execute(CURRENT)}
    wanted = {(row.kind, row.gpu_index): row for row in rows}
    gone = [rid for key, rid in current.items() if key[0] == "gpu" and key not in wanted]
    used = [str(gpu) for (gpu,) in conn.execute(USED, (gone,))] if gone else []
    if used:
        raise GpuInHistory(used)
    for key, row in wanted.items():
        if key in current:
            conn.execute(UPDATE, (row.total, row.reserved, current[key]))
        else:
            conn.execute(INSERT, (row.kind, row.gpu_index, row.total, row.reserved))
    if gone:
        conn.execute(DELETE, (gone,))
    return [Free(*row) for row in conn.execute(FREE)]


def load_docker(info: Mapping[str, Any], config: Config, *, meminfo_path: Path = MEMINFO,
                platform: str = sys.platform) -> list[Free]:
    """The server's capacity step on SANDBOX_BACKEND=docker (design 13): docker_rows(), then apply() in one
    tx("E3") on the server's pool, after the reconciliation and before admission, unless the rows already hold
    exactly these numbers: then nothing is written (the owner's answer of 2026-12-08, E13-CR-4b). One INFO line
    capacity_applied (what docker info said, whether Docker shares the server's OS, each headroom as applied, each row,
    and changed: whether the rows were written), and one WARNING ml_profile_unfit naming the ML profiles that cannot
    run here. CapacityError, nothing written, when the machine cannot hold one judge job, when the capacity would change
    while an allocation is still open (a recovery the reconciliation could not finish), or when allocation history
    names a GPU that GPU_MODE leaves out."""
    machine = docker_rows(info, config, meminfo_path=meminfo_path, platform=platform)
    try:
        free, changed = retrying(partial(_write, machine.rows))
    except AllocationOpen as exc:
        raise CapacityError("an allocation is still open after the reconciliation, so the capacity cannot change: a "
                            "recovery did not finish in time (the reconcile lines name it); start the server "
                            "again") from exc
    except GpuInHistory as exc:
        raise CapacityError(f"allocation history names GPU {', '.join(exc.gpus)}, which GPU_MODE={config.gpu_mode} "
                            "leaves out: reset the database (scripts/reset_db), or set GPU_MODE=simulated") from exc
    log.info("capacity_applied", engine="E3", ncpu=machine.ncpu, mem_total_mib=machine.mem_total_mib,
             shared=machine.shared, engine_headroom_millicores=config.engine_headroom_millicores,
             engine_headroom_mib=config.engine_headroom_mib, host_headroom_millicores=config.host_headroom_millicores,
             host_headroom_mib=config.host_headroom_mib if machine.shared else 0,
             rows=[row._asdict() for row in free], changed=changed)
    if machine.unfit:
        log.warning("ml_profile_unfit", engine="E3", profiles=list(machine.unfit))
    return free


def _write(rows: list[Row]) -> tuple[list[Free], bool]:
    """apply() in one tx("E3"), and True; or, when every row already holds the numbers wanted (no row to add, update
    or delete), the rows as they are and False: nothing is written, so an open allocation refuses nothing. The check
    runs under apply()'s lock, so no other write comes between it and its answer."""
    with tx("E3") as t:
        t.execute(LOCK_ALL)
        held = {(kind, gpu_index): (total, reserved) for kind, gpu_index, total, reserved in t.execute(HELD)}
        if held == {(row.kind, row.gpu_index): (row.total, row.reserved) for row in rows}:
            return [Free(*row) for row in t.execute(FREE)], False
        return apply(t, rows), True
