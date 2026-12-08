"""Every limit of design 3 inside a real container (E1-3a, plan "Tests"): a 1,000-millicore, 512 MiB box of
judge-c:1, each limit its own assertion, read from inside as a job command sees it."""
from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.e1.boxes import MIB, Box, Boxes

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def box(docker_ready: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Box]:
    """One box for the module's reads; a test that writes removes what it wrote."""
    boxes = Boxes(tmp_path_factory.mktemp("limits") / "data")
    try:
        yield boxes.start("job-1-a1", millicores=1000, ram_mib=512)
    finally:
        boxes.clean()


def cgroup(box: Box, name: str) -> str:
    said = box.sh(f"cat /sys/fs/cgroup/{name}")
    assert said.result.exit_code == 0, said.err
    return said.text


def mount_options(box: Box, folder: str) -> list[str]:
    said = box.sh(f"awk '$2 == \"{folder}\" {{print $4}}' /proc/mounts")
    return said.text.split(",")


def test_cpu_max_is_one_core_for_1000_millicores(box: Box) -> None:
    assert cgroup(box, "cpu.max") == "100000 100000"


def test_memory_max_is_ram_mib(box: Box) -> None:
    assert cgroup(box, "memory.max") == str(512 * MIB)


def test_swap_is_off(box: Box) -> None:
    """Catches --memory-swap left out (planted bug 1): Docker then gives as much swap as memory."""
    assert cgroup(box, "memory.swap.max") == "0"


def test_pids_max_is_64(box: Box) -> None:
    assert cgroup(box, "pids.max") == "64"


def test_the_only_network_is_loopback_and_nothing_routes_out(box: Box) -> None:
    assert box.sh("ls /sys/class/net").text.split() == ["lo"]
    said = box.run("python3", "-c", "import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)")
    assert said.result.exit_code != 0
    assert b"Network is unreachable" in said.err


def test_the_root_and_job_are_read_only(box: Box) -> None:
    for folder in ("/", "/job"):
        assert mount_options(box, folder)[0] == "ro", folder
        said = box.sh(f"touch {folder.rstrip('/')}/x")
        assert said.result.exit_code != 0, folder
        assert b"Read-only file system" in said.err, folder


def test_out_and_tmp_take_32_mib_then_enospc_and_nothing_reaches_the_host(box: Box) -> None:
    """Catches /out bind-mounted without a cap (spare planted bug): then it fills the host's run folder."""
    for folder in ("/out", "/tmp"):  # noqa: S108 (the box's tmpfs)
        said = box.sh(f"dd if=/dev/zero of={folder}/big bs=1M count=40; stat -c %s {folder}/big; rm -f {folder}/big")
        assert b"No space left on device" in said.err, folder
        assert said.text == str(32 * MIB), folder
        assert mount_options(box, folder)[0] == "rw", folder
    assert list(box.spec.out_dir.iterdir()) == []


def test_job_commands_run_as_65534_and_the_idle_processes_as_65533(box: Box) -> None:
    assert box.sh("id -u; id -g").text.split() == ["65534", "65534"]
    processes = [line.split() for line in box.run("ps", "-eo", "uid=,comm=").text.splitlines()]
    idle = sorted(comm for uid, comm in processes if uid == "65533")
    assert idle == ["docker-init", "sleep"]
    assert all(uid == "65534" for uid, comm in processes if comm not in idle)


def test_a_job_command_has_no_capabilities_and_no_new_privileges(box: Box) -> None:
    status = box.sh("cat /proc/self/status").text.splitlines()
    assert "CapEff:\t0000000000000000" in status
    assert "NoNewPrivs:\t1" in status


def test_the_stack_limit_is_ram_mib(box: Box) -> None:
    assert box.sh("ulimit -s").text == str(512 * 1024)  # KiB


def test_core_files_are_off(box: Box) -> None:
    assert box.sh("ulimit -c").text == "0"
