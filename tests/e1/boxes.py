"""Real containers for the docker-marked tests of tests/e1 (E1-3a step 4). Each test gets a DockerRunner on its own
DATA_DIR, so its instance (the label orch.instance) is its own: it never lists, stops or removes a container of another
test, or of a server that shares Docker Desktop. The fixtures (tests/e1/conftest.py) remove every container of that
instance at teardown, and fail, never skip, when Docker does not answer or judge-c:1 is not built.
"""
from __future__ import annotations

import itertools
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.common.types import Limits
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner, find_docker
from app.e1_execution.sandbox import ExecResult, SandboxSpec

MIB: Final = 1 << 20
_numbers = itertools.count()


@dataclass(frozen=True)
class Said:
    """One command's result and what it printed."""
    result: ExecResult
    out: bytes
    err: bytes

    @property
    def text(self) -> str:
        return self.out.decode().strip()


class Boxes:
    """A DockerRunner on data (its DATA_DIR), the boxes a test starts on it, and their clean-up."""

    def __init__(self, data: Path) -> None:
        data.mkdir(parents=True, exist_ok=True)
        self.data = data
        self.config = Config(data_dir=data)
        self.runner = DockerRunner(self.config)
        self.files = data.parent / "captured"  # what the commands print, outside DATA_DIR as in the server
        self.files.mkdir(exist_ok=True)

    def start(self, name: str = "job-1-a1", *, millicores: int = 1000, ram_mib: int = 512,
              files: Mapping[str, bytes] | None = None) -> Box:
        """A box as the supervisor starts one: the payload folder (with files) at /job, labels of job <id>."""
        payload, out = self.data / "payloads" / name, self.data / "runs" / name
        payload.mkdir(parents=True)
        out.mkdir(parents=True)
        for file, content in (files or {}).items():
            (payload / file).write_bytes(content)
        spec = SandboxSpec(name, Limits(millicores, ram_mib, None, 60), payload, out,
                           {"orch.job_id": name.split("-")[1], "orch.attempt_id": "1"})
        self.runner.start(spec)
        return Box(self, spec)

    def clean(self) -> None:
        """Stop and remove every container of this instance; none is left after."""
        for name in self.runner.list_sandboxes():
            self.runner.stop(name, 0)
            self.runner.remove(name)
        assert self.runner.list_sandboxes() == []


class Box:
    """One started container and the commands run in it."""

    def __init__(self, boxes: Boxes, spec: SandboxSpec) -> None:
        self.boxes = boxes
        self.spec = spec

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def container(self) -> str:
        return f"orch-{self.boxes.runner.instance}-{self.name}"

    def run(self, *argv: str, stdin: bytes | None = None, timeout_s: float = 20.0, cap: int = 65536,
            merge: bool = False, err: bool = True, out: Path | None = None) -> Said:
        """argv as a job command; stderr in a file of its own unless merged or dropped (err False); stdout in out
        when given, so that a test can read it after an exec that raised."""
        n = next(_numbers)
        given = None
        if stdin is not None:
            given = self.boxes.files / f"{n}.in"
            given.write_bytes(stdin)
        out = out if out is not None else self.boxes.files / f"{n}.out"
        errors = self.boxes.files / f"{n}.err" if err and not merge else None
        result = self.boxes.runner.exec(self.name, list(argv), given, out, timeout_s, cap, merge, errors)
        return Said(result, out.read_bytes(), errors.read_bytes() if errors is not None else b"")

    def sh(self, script: str, *, timeout_s: float = 20.0, cap: int = 65536) -> Said:
        return self.run("/bin/sh", "-c", script, timeout_s=timeout_s, cap=cap)


def docker(*args: str, timeout_s: float = 30.0) -> str:
    """The docker CLI from the test itself, for what only the host sees (inspect, stats)."""
    done = subprocess.run([find_docker(), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout_s, check=True)
    return done.stdout
