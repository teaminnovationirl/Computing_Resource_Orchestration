"""scripts/measure_exec.py (E1-3's design 14, plan step 6): EXEC_ALLOWANCE_S measured through DockerRunner. The
arithmetic and the arguments run anywhere; one docker-marked test runs a short measurement on a real box."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.common.clock import RealClock
from app.config import Config
from app.e1_execution.docker_runner import DockerRunner
from scripts import measure_exec


def test_the_percentile_is_the_nearest_rank():
    """Catches an interpolated or off-by-one percentile: of 50 samples the p95 is the 48th smallest."""
    samples = [n / 100 for n in range(50, 0, -1)]  # 0.01 to 0.50, unsorted
    assert measure_exec.percentile(samples, 0.95) == 0.48
    assert measure_exec.percentile(samples, 0.50) == 0.25
    assert measure_exec.percentile(samples, 1.0) == 0.50


@pytest.mark.parametrize(("p95_s", "value"), [(0.27, 0.3), (0.3, 0.3), (0.301, 0.35), (0.05, 0.05), (0.0001, 0.05),
                                              (0.61, 0.65)])
def test_the_value_to_set_is_the_p95_rounded_up_to_a_twentieth(p95_s: float, value: float):
    """Catches a value rounded down (below the p95 it must cover) or carrying float noise into the setting."""
    assert measure_exec.allowance(p95_s) == value


@pytest.mark.parametrize("count", ["19", "1001", "x"])
def test_a_count_outside_20_to_1000_is_a_usage_error(count: str, capsys: pytest.CaptureFixture[str]):
    """Catches a p95 taken from too few samples to have one (nearest rank needs 20)."""
    with pytest.raises(SystemExit) as raised:
        measure_exec.main(["--count", count])
    assert raised.value.code == 2
    assert "--count" in capsys.readouterr().err


@pytest.mark.docker
def test_a_measurement_on_a_real_box_times_each_command_and_leaves_no_box(docker_ready: None, tmp_path: Path):
    """Catches a measurement that counts a failed command, a box left behind on the instance of its DATA_DIR, or a
    file written outside that DATA_DIR (CLAUDE.md's path rule, review 2's nit)."""
    config = Config(data_dir=tmp_path / "data")
    samples = measure_exec.run(config, 20, RealClock())
    assert len(samples) == 20
    assert all(0 < sample < 10 for sample in samples), samples
    assert DockerRunner(config).list_sandboxes() == []
    assert [path.name for path in tmp_path.iterdir()] == ["data"]
