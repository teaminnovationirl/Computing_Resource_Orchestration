"""Status line for Claude Code, and the usage file that usage_guard.py reads (the owner's tooling of
2026-12-06, D-257; not a slice). Standard library only.

Claude Code passes the session as JSON on stdin and shows what this prints: the 5-hour usage and the
context window in percent ("5h 42% | ctx 17%", "--" when unknown). It saves rate_limits.five_hour's
used_percentage and resets_at (epoch seconds; a number, milliseconds or an ISO 8601 time is read)
with the time of the run to the usage file outside the repository. A run whose input lacks the field
keeps the saved window until its resets_at passes.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


def usage_path() -> Path:
    """USAGE_GUARD_FILE, else ~/.claude/usage-guard/usage.json; usage_guard.py reads the same file."""
    override = os.environ.get("USAGE_GUARD_FILE")
    return Path(override) if override else Path.home() / ".claude" / "usage-guard" / "usage.json"


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def epoch(value: object) -> float | None:
    """resets_at in epoch seconds: a number (milliseconds when above 1e11) or an ISO 8601 time (UTC when
    it names no zone)."""
    seconds = number(value)
    if seconds is None and isinstance(value, str):
        try:
            seconds = number(float(value))
        except ValueError:
            try:
                when = datetime.fromisoformat(value)
            except ValueError:
                return None
            return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
    if seconds is None:
        return None
    return seconds / 1000 if seconds > 1e11 else seconds


def five_hour(payload: dict[str, Any]) -> dict[str, float] | None:
    limits = payload.get("rate_limits")
    window = limits.get("five_hour") if isinstance(limits, dict) else None
    if not isinstance(window, dict):
        return None
    used, resets = number(window.get("used_percentage")), epoch(window.get("resets_at"))
    if used is None or resets is None:
        return None
    return {"used_percentage": used, "resets_at": resets}


def load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, data: dict[str, Any]) -> bool:
    """Write data whole (a temporary file, then a rename); False when the disk refuses."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False
    return True


def percent(value: float | None) -> str:
    return "--" if value is None else f"{int(value)}%"


def main(stdin: TextIO | None = None, stdout: TextIO | None = None, now: float | None = None) -> int:
    raw = stdin.read() if stdin is not None else sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    now = time.time() if now is None else now
    path = usage_path()
    window = five_hour(payload)
    if window is None:
        kept = load(path).get("five_hour")
        resets = number(kept.get("resets_at")) if isinstance(kept, dict) else None
        window = kept if isinstance(kept, dict) and resets is not None and resets > now else None
    save(path, {"updated_at": now, "five_hour": window})
    context = payload.get("context_window")
    used = number(window.get("used_percentage")) if window else None
    ctx = number(context.get("used_percentage")) if isinstance(context, dict) else None
    (stdout or sys.stdout).write(f"5h {percent(used)} | ctx {percent(ctx)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
