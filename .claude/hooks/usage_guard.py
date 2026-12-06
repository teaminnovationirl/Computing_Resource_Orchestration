"""PreToolUse usage guard (the owner's tooling of 2026-12-06, D-257; not a slice). Standard library only.

It reads the 5-hour usage that statusline.py saves outside the repository, and ignores it when the field
is missing or its resets_at has passed. Otherwise:
- from 85%, once per 5-hour window, a pause: every tool call is refused except reading files (Read, Grep,
  Glob) and editing docs/HANDOFF.md (Edit, Write), until docs/HANDOFF.md has been written after the pause
  began; then everything is allowed again;
- from 90%: new subagents (Agent, Task) and full-suite pytest runs are refused, since a run cut off by the
  limit is lost. A pytest run is the full suite unless it names a test file, a node id or a folder below
  tests/, or only collects.
A refusal exits 2 with one line on stderr, as guard.py's do; anything else exits 0, input that is not a
tool call included. The pause's state (its window, when it began, whether it ended) is kept next to the
usage file.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import time
from itertools import pairwise
from pathlib import Path
from typing import Any, TextIO

PAUSE_AT, STOP_AT = 85.0, 90.0
SAME_WINDOW_S = 600.0  # two resets_at this close name the same 5-hour window
READS = frozenset({"Read", "Grep", "Glob"})
EDITS = frozenset({"Edit", "Write", "MultiEdit"})
AGENTS = frozenset({"Agent", "Task"})
SHELLS = frozenset({"Bash", "PowerShell"})
WRAPPERS = frozenset({"env", "nohup", "time", "timeout", "nice", "exec", "command", "sudo",
                      "bash", "sh", "zsh", "wsl", "powershell", "pwsh", "cmd"})
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
WRAPPER_ARG = re.compile(r"-.*|/[A-Za-z]|[0-9.]+[smhd]?")  # an option, a cmd switch, a timeout's length
PYTHON = re.compile(r"python[0-9.]*|py")
STOP = ("Under 10% left: do other work now and leave this for the next session; if nothing else is left, "
        "rewrite the handoff and stop.")


def usage_path() -> Path:
    """USAGE_GUARD_FILE, else ~/.claude/usage-guard/usage.json; statusline.py writes the same file."""
    override = os.environ.get("USAGE_GUARD_FILE")
    return Path(override) if override else Path.home() / ".claude" / "usage-guard" / "usage.json"


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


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


def program(word: str) -> str:
    """A program's name: no folder, lower case, no .exe."""
    base = re.split(r"[\\/]", word)[-1].lower()
    return base[:-4] if base.endswith((".exe", ".cmd", ".bat")) else base


def names_tests(word: str) -> bool:
    """A test file, a node id or a folder below tests/: what makes a pytest run less than the suite."""
    if word.startswith("-"):
        return False
    if "::" in word or word.endswith(".py"):
        return True
    parts = [p for p in re.split(r"[\\/]+", word) if p not in ("", ".")]
    return "tests" in parts[:-1]


def full_suite(command: str) -> bool:
    """True if some part of command runs pytest on the whole suite. The split is rough (at ; & | and line
    breaks, quotes only stripped), and errs towards refusing: a quoted -k expression names no test."""
    for segment in re.split(r"[;&|\n]+", command):
        words = [w.strip("\"'`") for w in segment.split()]
        i = 0
        while i < len(words) and (ASSIGNMENT.fullmatch(words[i]) or program(words[i]) in WRAPPERS
                                  or (i > 0 and WRAPPER_ARG.fullmatch(words[i]))):
            i += 1
        if i == len(words):
            continue
        prog, rest = program(words[i]), words[i + 1:]
        if PYTHON.fullmatch(prog) and any(a == "-m" and b == "pytest" for a, b in pairwise(rest)):
            rest = rest[rest.index("pytest") + 1:]
        elif prog not in ("pytest", "py.test"):
            continue
        if not any(names_tests(w) or w in ("--co", "--collect-only") for w in rest):
            return True
    return False


def same_file(path: object, target: Path, project: Path) -> bool:
    if not isinstance(path, str) or not path:
        return False
    full = os.path.join(project, path)  # an absolute path stays as it is
    return os.path.normcase(os.path.abspath(full)) == os.path.normcase(os.path.abspath(target))


def paused(used: float, resets: float, tool: str, tool_input: dict[str, Any], project: Path,
           now: float) -> str | None:
    """The 85% pause's refusal, or None. The pause begins at the window's first call at 85% or more and
    ends once docs/HANDOFF.md has been written after it began."""
    state_path = usage_path().with_name("guard-state.json")
    state = load(state_path)
    window, began = number(state.get("resets_at")), number(state.get("began"))
    if window is None or began is None or abs(window - resets) >= SAME_WINDOW_S:
        began = now
        if not save(state_path, {"resets_at": resets, "began": began, "ended": False}):
            return None  # with no saved start the pause could never end
    elif state.get("ended") is True:
        return None
    handoff = project / "docs" / "HANDOFF.md"
    try:
        written = handoff.stat().st_mtime
    except OSError:
        written = 0.0
    if written > began:
        save(state_path, {"resets_at": resets, "began": began, "ended": True})
        return None
    if tool in READS or (tool in EDITS and same_file(tool_input.get("file_path"), handoff, project)):
        return None
    return f"Usage is at {int(used)}%: pause, rewrite docs/HANDOFF.md, then carry on."


def decide(tool: str, tool_input: dict[str, Any], now: float) -> str | None:
    """The reason to refuse the call, or None."""
    five = load(usage_path()).get("five_hour")
    if not isinstance(five, dict):
        return None
    used, resets = number(five.get("used_percentage")), number(five.get("resets_at"))
    if used is None or resets is None or resets <= now:
        return None
    if used >= PAUSE_AT:
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2])
        reason = paused(used, resets, tool, tool_input, project, now)
        if reason:
            return reason
    if used >= STOP_AT:
        command = tool_input.get("command")
        if tool in AGENTS or (tool in SHELLS and isinstance(command, str) and full_suite(command)):
            return STOP
    return None


def main(stdin: TextIO | None = None, stderr: TextIO | None = None, now: float | None = None) -> int:
    """Decide one PreToolUse call: 2 and one stderr line to refuse it, 0 to let it run."""
    raw = stdin.read() if stdin is not None else sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    tool = payload.get("tool_name") if isinstance(payload, dict) else None
    if not isinstance(tool, str):
        return 0
    tool_input = payload.get("tool_input")
    reason = decide(tool, tool_input if isinstance(tool_input, dict) else {},
                    time.time() if now is None else now)
    if reason is None:
        return 0
    line = f"Blocked by .claude/hooks/usage_guard.py: {reason}\n"
    if stderr is not None:
        stderr.write(line)
    else:
        sys.stderr.buffer.write(line.encode("utf-8", "replace"))
        sys.stderr.buffer.flush()
    return 2


if __name__ == "__main__":
    sys.exit(main())
