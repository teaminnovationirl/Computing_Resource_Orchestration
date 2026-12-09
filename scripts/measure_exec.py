"""EXEC_ALLOWANCE_S on this machine (E1-3's design 14, plan step 6; spec section 12): what each command in a sandbox
costs beyond the program's own run, measured through the server's own DockerRunner.

One box of the judge image starts on a temporary DATA_DIR, so its instance (orch.instance) is its own: no server's box
is listed, stopped or removed, and the server's DATA_DIR is not touched. COUNT commands that do nothing (/bin/true) then
run through exec(), each timed from the call to its return: the command's docker exec and the control read after it
(memory.events and the peak). The box is stopped and removed at the end, also after an error. The script prints the
p50, the p95 and the slowest, then the value to set: the p95 rounded up to the next 0.05 s. A value above the spec's
0.5 s goes to the owner before the setting changes, since it moves section 12's worked time limits.

    python -m scripts.measure_exec              # 50 commands
    python -m scripts.measure_exec --count 200

Needs Docker running and the judge image (docker build -t judge-c:1 sandbox/); reads SANDBOX_IMAGE and the other
settings as the server does. Exit 0 with the value, 1 when Docker, the image or a command fails, 2 on a bad argument
or setting."""
from __future__ import annotations

import argparse
import dataclasses
import math
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from app.common.clock import Clock, RealClock
from app.common.types import Limits
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner
from app.e1_execution.sandbox import SandboxError, SandboxSpec

COUNT: Final = 50  # plan step 6: the p95 of 50 commands
COUNT_MIN, COUNT_MAX = 20, 1000  # nearest rank needs 20 samples for a p95 of its own
STEP_S: Final = 0.05  # the value to set is the p95 rounded up to this
SPEC_S: Final = 0.5  # spec section 12's EXEC_ALLOWANCE_S until measured
NAME: Final = "job-1-a1"
LIMITS: Final = Limits(1000, 256, None, 60)  # a C judge box: RUN_PROFILE_C's default
COMMAND_S: Final = 10.0  # each command's timeout: /bin/true never comes near it
CAP_BYTES: Final = 1024


def percentile(samples: Sequence[float], q: float) -> float:
    """The nearest-rank percentile: the ceil(q x n)-th smallest sample."""
    ordered = sorted(samples)
    return ordered[max(1, math.ceil(q * len(ordered))) - 1]


def allowance(p95_s: float) -> float:
    """The value to set: p95_s rounded up to the next STEP_S (STEP_S at least), with no float noise."""
    return round(max(1, math.ceil(round(p95_s / STEP_S, 9))) * STEP_S, 2)


def run(config: Config, count: int, clock: Clock) -> list[float]:
    """count commands that do nothing, each through exec() in one box on config.data_dir (its folders and its output
    file made inside it, as every path must be); the seconds of each, from the call to its return. The box is stopped
    and removed at the end, also after an error. SandboxError when Docker, the image or a command fails."""
    runner = DockerRunner(config, clock)
    runner.check()
    job_dir, out_dir = config.data_dir / "job", config.data_dir / "out"
    for folder in (job_dir, out_dir):
        folder.mkdir(parents=True, exist_ok=True)
    stdout = config.data_dir / "measure_exec.out"  # what /bin/true prints: nothing
    samples: list[float] = []
    try:
        runner.start(SandboxSpec(NAME, LIMITS, job_dir, out_dir, {"orch.job_id": "1", "orch.attempt_id": "1"}))
        for _ in range(count):
            stdout.unlink(missing_ok=True)  # exec() makes the file afresh, as for each case in the server
            started = clock.monotonic()
            result = runner.exec(NAME, ["/bin/true"], None, stdout, COMMAND_S, CAP_BYTES)
            took = clock.monotonic() - started
            if result.exit_code != 0 or result.timed_out:
                raise SandboxError(f"/bin/true failed in the box: {result}")
            samples.append(took)
        return samples
    finally:
        runner.stop(NAME, 0.0)
        runner.remove(NAME)


def _count(text: str) -> int:
    try:
        count = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if not COUNT_MIN <= count <= COUNT_MAX:
        raise argparse.ArgumentTypeError(f"must be {COUNT_MIN} to {COUNT_MAX}, not {count}")
    return count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.measure_exec",
                                     description="Measure EXEC_ALLOWANCE_S through DockerRunner on this machine.")
    parser.add_argument("--count", type=_count, default=COUNT,
                        help=f"commands to time, {COUNT_MIN} to {COUNT_MAX} (default {COUNT})")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env()
    except ValueError as exc:  # a bad setting is a usage error, like a bad argument
        print(f"measure_exec.py: {exc}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="measure_exec_", ignore_cleanup_errors=True) as folder:
        data = Path(folder) / "data"
        data.mkdir()
        try:
            samples = run(dataclasses.replace(config, data_dir=data), args.count, RealClock())
        except SandboxError as exc:
            print(f"measure_exec.py: {exc}", file=sys.stderr)
            return 1
    p95 = percentile(samples, 0.95)
    value = allowance(p95)
    print(f"{len(samples)} commands through DockerRunner in {config.sandbox_image}, each from exec() to its return "
          f"(its docker exec and the control read): p50 {percentile(samples, 0.5):.3f} s, p95 {p95:.3f} s, "
          f"slowest {max(samples):.3f} s.")
    print(f"EXEC_ALLOWANCE_S={value:g}  (the p95 rounded up to {STEP_S:g} s; this server's setting is "
          f"{config.exec_allowance_s:g})")
    if value > SPEC_S:
        print(f"Above the spec's {SPEC_S:g} s: bring this number to the owner before changing the setting; it moves "
              "section 12's worked time limits.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
