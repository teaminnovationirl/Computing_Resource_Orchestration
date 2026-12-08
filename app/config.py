"""Server configuration (plan section 3.3).

One frozen dataclass read from environment variables; .env.example lists
all of them. Each field is named after its variable in lower case.
Baseline numbers are fixed defaults. Changing a proposal default needs a
decision line in docs/decisions.md.
"""

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from functools import cached_property
from pathlib import Path
from typing import Any, Self, cast

# Allowed values of the variables that name a mode.
CHOICES: dict[str, tuple[str, ...]] = {
    "sandbox_backend": ("docker", "fake"),
    "gpu_mode": ("none", "simulated", "nvidia"),
    "capacity_profile": ("s0", "host"),
}
# At most 2 retries (FR-14, invariant 8): jobs.retry_count holds 0 to 2, so a larger MAX_RETRIES would
# make every third requeue fail on the CHECK (D-131).
RETRIES_MAX = 2
# The numbers that may be 0, every other one must be above it: the retries, and the headrooms of design 13 (D-272).
ZERO_ALLOWED = frozenset({"max_retries", "engine_headroom_millicores", "engine_headroom_mib",
                          "host_headroom_millicores", "host_headroom_mib"})
# The resource profiles of PRODUCT_SPEC section 12 (D-165, D-192), whole numbers separated by commas: a Run's
# "cpu_millicores,ram_mib", python_ml's "cpu_millicores,ram_mib,vram_mib,time_limit_s". Only vram_mib may be 0.
PROFILES: dict[str, int] = {"run_profile_c": 2, "run_profile_cpp": 2, "run_profile_java": 2, "run_profile_py": 2,
                            "ml_profile_cpu": 4, "ml_profile_gpu": 4}
_VRAM_PART = 2  # the one part of a profile that may be 0


@dataclass(frozen=True)
class Config:
    # Proposals, except capacity_profile "s0", which comes from S0. The two URLs hold passwords, so the repr leaves
    # them out (C-1b's security review, finding 10).
    database_url: str = field(default="postgresql://orch_app:orch@localhost:5432/orch", repr=False)
    # Tests and scripts only.
    admin_database_url: str = field(default="postgresql://postgres:postgres@localhost:5432/postgres", repr=False)
    data_dir: Path = Path("./data")
    sandbox_backend: str = "docker"  # "fake" in tests
    sandbox_image: str = "judge-c:1"
    gpu_mode: str = "none"
    capacity_profile: str = "s0"

    # Baseline.
    admission_cycle_s: float = 0.5
    starvation_guard_s: float = 60.0  # FR-01
    heartbeat_s: float = 2.0
    lost_after_s: float = 6.0  # FR-12
    sweep_s: float = 1.0
    max_retries: int = 2  # FR-14
    stop_grace_s: float = 2.0  # SIGTERM, then SIGKILL after 2 s
    pids_limit: int = 64
    default_policy: str = "fcfs"

    # Proposals.
    token_ttl_s: float = 28800.0  # 8 h
    source_max_bytes: int = 65536
    # python_ml uploads (D-85): one .py or one .zip; the zip's caps count its entries and the sizes
    # they declare.
    python_ml_upload_max_bytes: int = 1073741824  # 1 GiB
    python_ml_unzipped_max_bytes: int = 4294967296  # 4 GiB
    python_ml_max_entries: int = 10000
    output_cap_bytes: int = 65536  # per test case
    compile_timeout_s: float = 10.0
    stop_confirm_timeout_s: float = 10.0
    db_pool_min: int = 4
    db_pool_max: int = 40
    # Host MemAvailable as a percentage of MemTotal; mirrors the 10% reserve.
    health_min_available_pct: int = 10
    # PRODUCT_SPEC section 12 (D-165, D-166): no user enters resources. A Submit gets this CPU and its
    # problem's memory_limit_mib; a Run its language's profile; python_ml the CPU or the GPU profile.
    judge_cpu_millicores: int = 1000
    run_profile_c: str = "1000,256"
    run_profile_cpp: str = "1000,256"
    run_profile_java: str = "1000,384"
    run_profile_py: str = "1000,512"
    ml_profile_cpu: str = "2000,4096,0,1800"
    ml_profile_gpu: str = "2000,8192,6144,1800"
    # The derived time limit: a playground input's limit before the language factor, and the start of each
    # command in the sandbox (EXEC_ALLOWANCE_S, measured by E1-3).
    playground_input_s: float = 5.0
    exec_allowance_s: float = 0.5
    # A Run's inputs (section 7, D-163): at most this many, each at most this many bytes (D-96).
    run_max_inputs: int = 5
    stdin_max_bytes: int = 1048576
    # The capacity of a Docker machine (E1-3's design 13, D-272): docker info's NCPU and MemTotal less what Docker and
    # the database need, always, and what the OS and the server need: its CPU always, its memory only when Docker
    # shares the server's OS (a VM's memory is its own). 0 is allowed: a machine that runs nothing else.
    engine_headroom_millicores: int = 1000
    engine_headroom_mib: int = 1024
    host_headroom_millicores: int = 1000
    host_headroom_mib: int = 2048

    def __post_init__(self) -> None:
        for f in fields(self):
            name, value = f.name.upper(), getattr(self, f.name)
            allowed = CHOICES.get(f.name)
            if allowed is not None and value not in allowed:
                raise ValueError(f"{name} must be one of {', '.join(allowed)}, got {value!r}")
            if f.type in (int, float):
                retries = f.name == "max_retries"
                zero_ok = f.name in ZERO_ALLOWED
                if (not math.isfinite(value) or value < 0 or (value == 0 and not zero_ok)
                        or (retries and value > RETRIES_MAX)):
                    rule = f"0 to {RETRIES_MAX}" if retries else "0 or more" if zero_ok else "more than 0"
                    raise ValueError(f"{name} must be {rule}, got {value!r}")
        _ = self._profiles  # parsed once here, so a bad profile fails at start-up

    def profile(self, name: str) -> tuple[int, ...]:
        """The whole numbers of the profile setting name (a key of PROFILES), parsed once per Config."""
        return self._profiles[name]

    @cached_property
    def _profiles(self) -> dict[str, tuple[int, ...]]:
        # cached_property writes the instance's __dict__ directly, which a frozen dataclass allows; not a field
        return {name: self._parse_profile(name) for name in PROFILES}

    def _parse_profile(self, name: str) -> tuple[int, ...]:
        """ValueError, naming the variable, unless the setting holds exactly PROFILES[name] parts, each a whole
        number above 0 (vram_mib may be 0)."""
        text: str = getattr(self, name)
        count = PROFILES[name]
        parts = text.split(",")
        try:
            numbers = tuple(int(part) for part in parts)
        except ValueError:
            numbers = ()
        if len(numbers) != count or any(n < 0 or (n == 0 and i != _VRAM_PART) for i, n in enumerate(numbers)):
            shape = "cpu_millicores,ram_mib" if count == 2 else "cpu_millicores,ram_mib,vram_mib,time_limit_s"
            raise ValueError(f"{name.upper()} must be {shape}, whole numbers above 0 (vram_mib may be 0), "
                             f"got {text!r}")
        return numbers

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        """Build a Config from env. A variable that is not set keeps its default."""
        values: dict[str, Any] = {}
        for f in fields(cls):
            name = f.name.upper()
            raw = env.get(name)
            if raw is None:
                continue
            text = raw.strip()
            if not text:
                raise ValueError(f"{name} is set but empty")
            parse = cast(Callable[[str], object], f.type)  # the annotation itself: str, Path, int or float
            try:
                values[f.name] = parse(text)
            except ValueError as exc:
                kind = "a whole number" if f.type is int else "a number"
                raise ValueError(f"{name} must be {kind}, got {raw!r}") from exc
        return cls(**values)
