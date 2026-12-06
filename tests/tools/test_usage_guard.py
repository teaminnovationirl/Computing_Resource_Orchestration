"""The usage guard (the owner's tooling of 2026-12-06, D-257): .claude/hooks/statusline.py saves the 5-hour
usage and .claude/hooks/usage_guard.py refuses tool calls by it. Each docstring names the break the test
catches. The usage file is a fake in tmp_path, the clock is passed in, and docs/HANDOFF.md's time is set
with os.utime, so nothing waits."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / ".claude" / "hooks"
NOW = 2_000_000_000.0  # 2033-05-18T03:33:20Z
RESETS = NOW + 3_600.0
STOP = ("Under 10% left: do other work now and leave this for the next session; if nothing else is left, "
        "rewrite the handoff and stop.")


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, HOOKS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


statusline = _load("statusline")
usage_guard = _load("usage_guard")


def pause(used: int) -> str:
    return f"Usage is at {used}%: pause, rewrite docs/HANDOFF.md, then carry on."


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project folder with docs/, and the usage file in a folder of its own."""
    folder = tmp_path / "project"
    (folder / "docs").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(folder))
    monkeypatch.setenv("USAGE_GUARD_FILE", str(tmp_path / "usage" / "usage.json"))
    return folder


def usage_file() -> Path:
    return Path(os.environ["USAGE_GUARD_FILE"])


def fake_usage(used: float | None, resets: float = RESETS) -> None:
    """The fake usage file, as statusline.py writes it."""
    window = None if used is None else {"used_percentage": used, "resets_at": resets}
    usage_file().parent.mkdir(parents=True, exist_ok=True)
    usage_file().write_text(json.dumps({"updated_at": NOW, "five_hour": window}), encoding="utf-8")


def show(payload: dict[str, Any] | str, now: float = NOW) -> str:
    """One status line run; returns what it prints."""
    out = io.StringIO()
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    assert statusline.main(io.StringIO(raw), out, now=now) == 0
    return out.getvalue()


def call(tool: str, now: float = NOW, **tool_input: object) -> tuple[int, str]:
    """One PreToolUse call through usage_guard.main(); returns (exit code, stderr)."""
    payload = {"session_id": "test", "hook_event_name": "PreToolUse", "tool_name": tool,
               "tool_input": tool_input}
    err = io.StringIO()
    code = usage_guard.main(io.StringIO(json.dumps(payload)), err, now=now)
    return code, err.getvalue()


def refused(result: tuple[int, str], message: str) -> bool:
    return result == (2, f"Blocked by .claude/hooks/usage_guard.py: {message}\n")


def write_handoff(project: Path, mtime: float) -> None:
    handoff = project / "docs" / "HANDOFF.md"
    handoff.write_text("# Handoff\n", encoding="utf-8")
    os.utime(handoff, (mtime, mtime))


def test_both_scripts_use_one_usage_file_outside_the_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Break: the status line writes one file and the guard reads another, or the file lands in the repository."""
    monkeypatch.delenv("USAGE_GUARD_FILE", raising=False)
    default = Path.home() / ".claude" / "usage-guard" / "usage.json"
    assert statusline.usage_path() == usage_guard.usage_path() == default
    assert not default.resolve().is_relative_to(ROOT)
    monkeypatch.setenv("USAGE_GUARD_FILE", "elsewhere/usage.json")
    assert statusline.usage_path() == usage_guard.usage_path() == Path("elsewhere/usage.json")


def test_the_status_line_saves_the_window_and_prints_both_percentages(project: Path) -> None:
    """Break: the guard has nothing to read, or the line shows the wrong numbers."""
    payload = {"rate_limits": {"five_hour": {"used_percentage": 42.7, "resets_at": RESETS},
                               "seven_day": {"used_percentage": 12, "resets_at": RESETS + 86_400}},
               "context_window": {"used_percentage": 17}}
    assert show(payload) == "5h 42% | ctx 17%\n"
    assert json.loads(usage_file().read_text(encoding="utf-8")) == {
        "updated_at": NOW, "five_hour": {"used_percentage": 42.7, "resets_at": RESETS}}


def test_a_run_without_the_field_keeps_the_window_until_its_reset(project: Path) -> None:
    """Break: a run before a session's first answer (no rate_limits yet) wipes the window and blinds the
    guard, or a window past its reset is still shown."""
    show({"rate_limits": {"five_hour": {"used_percentage": 86, "resets_at": RESETS}}})
    assert show({}, now=NOW + 5) == "5h 86% | ctx --\n"
    saved = json.loads(usage_file().read_text(encoding="utf-8"))
    assert saved == {"updated_at": NOW + 5, "five_hour": {"used_percentage": 86, "resets_at": RESETS}}
    assert show("not json", now=RESETS + 1) == "5h -- | ctx --\n"
    assert json.loads(usage_file().read_text(encoding="utf-8")) == {"updated_at": RESETS + 1, "five_hour": None}


@pytest.mark.parametrize(("resets_at", "expected"), [
    (RESETS, RESETS),
    (int(RESETS), RESETS),
    (RESETS * 1000, RESETS),  # milliseconds
    (str(RESETS), RESETS),
    ("2033-05-18T04:33:20Z", RESETS),
    ("2033-05-18T04:33:20", RESETS),  # no zone: UTC
    ("2033-05-18T10:03:20+05:30", RESETS),
    ("soon", None),
    (True, None),
    (None, None),
    ("NaN", None),
])
def test_resets_at_is_read_as_epoch_seconds(project: Path, resets_at: object, expected: float | None) -> None:
    """Break: a resets_at in another form is saved wrong, so the guard takes a live window for a past one."""
    show({"rate_limits": {"five_hour": {"used_percentage": 50, "resets_at": resets_at}}})
    window = json.loads(usage_file().read_text(encoding="utf-8"))["five_hour"]
    assert (window and window["resets_at"]) == expected


def test_no_usage_or_a_past_window_lets_everything_through(project: Path) -> None:
    """Break: a missing field, a stale file (its resets_at passed) or a broken file still refuses work."""
    assert call("Agent", prompt="review") == (0, "")  # no file at all
    fake_usage(None)
    assert call("Agent", prompt="review") == (0, "")
    fake_usage(99, resets=NOW - 1)
    assert call("Agent", prompt="review") == (0, "")
    assert call("Bash", command="pytest -q") == (0, "")
    usage_file().write_text("{broken", encoding="utf-8")
    assert call("Bash", command="pytest -q") == (0, "")


def test_below_85_nothing_is_refused(project: Path) -> None:
    """Break: the pause or the 90% rule fires early."""
    fake_usage(84.9)
    assert call("Bash", command="pytest -q") == (0, "")
    assert call("Agent", prompt="review") == (0, "")
    assert call("Edit", file_path=str(project / "app" / "x.py"), old_string="a", new_string="b") == (0, "")


def test_at_85_the_pause_refuses_all_but_reads_and_the_handoff_until_it_is_rewritten(project: Path) -> None:
    """Break: the pause lets work through before the handoff is rewritten, refuses the reads or the
    handoff's own edit, counts a handoff written before it began, or never ends."""
    fake_usage(85.0)
    write_handoff(project, NOW - 60)  # written before the pause began: does not count
    assert refused(call("Bash", command="git status"), pause(85))
    assert refused(call("Edit", file_path=str(project / "app" / "x.py"), old_string="a", new_string="b"), pause(85))
    assert refused(call("Write", file_path=str(project / "docs" / "SUMMARY.md"), content="x"), pause(85))
    assert refused(call("Agent", prompt="review"), pause(85))
    assert call("Read", file_path=str(project / "docs" / "SUMMARY.md")) == (0, "")
    assert call("Grep", pattern="x") == (0, "")
    assert call("Glob", pattern="*") == (0, "")
    assert call("Edit", file_path=str(project / "docs" / "HANDOFF.md"), old_string="a", new_string="b") == (0, "")
    assert call("Write", file_path="docs/HANDOFF.md", content="x") == (0, "")  # relative to the project
    assert refused(call("Bash", command="git status", now=NOW + 20), pause(85))
    write_handoff(project, NOW + 30)
    assert call("Bash", command="git status", now=NOW + 40) == (0, "")
    assert call("Agent", prompt="review", now=NOW + 41) == (0, "")  # below 90%


def test_the_pause_comes_once_a_window(project: Path) -> None:
    """Break: the pause comes back in the same window after the handoff, or not at all in the next one."""
    fake_usage(86)
    assert refused(call("Bash", command="ls"), pause(86))
    write_handoff(project, NOW + 10)
    assert call("Bash", command="ls", now=NOW + 20) == (0, "")
    fake_usage(88)  # the same window, higher
    assert call("Bash", command="ls", now=NOW + 30) == (0, "")
    fake_usage(86, resets=RESETS + 5 * 3_600)
    assert refused(call("Bash", command="ls", now=RESETS + 60), pause(86))


def test_past_90_the_pause_still_comes_first(project: Path) -> None:
    """Break: a jump straight past 90% skips the handoff."""
    fake_usage(91)
    assert refused(call("Agent", prompt="review"), pause(91))
    assert refused(call("Bash", command="git status"), pause(91))
    write_handoff(project, NOW + 5)
    assert call("Bash", command="git status", now=NOW + 6) == (0, "")
    assert refused(call("Agent", prompt="review", now=NOW + 7), STOP)


@pytest.mark.parametrize("command", [
    "pytest -q",
    ".venv/Scripts/pytest -q -m docker",
    r".venv\Scripts\python.exe -m pytest -q",
    "pytest -q tests",
    "pytest -q tests/",
    'pytest -q -k "test_a or test_b"',
    "cd x && pytest -q",
    "FOO=1 timeout 900 python -m pytest -q",
    'bash -c "pytest -q"',
    r"& .venv\Scripts\pytest.exe -q",
])
def test_from_90_a_full_suite_run_is_refused(project: Path, command: str) -> None:
    """Break: a pytest run that names no test below tests/ gets through past 90%."""
    fake_usage(92)
    write_handoff(project, NOW + 1)
    call("Read", file_path="x", now=NOW)  # the pause begins, and ends with the handoff above
    tool = "PowerShell" if command.startswith("&") else "Bash"
    assert refused(call(tool, command=command, now=NOW + 2), STOP)


@pytest.mark.parametrize("command", [
    "pytest -q tests/e1/test_breaker.py",
    "pytest -q tests/e1",
    r".venv\Scripts\pytest -q tests\system",
    "pytest tests/e4/test_roles.py::test_one -q",
    "pytest --collect-only -q",
    "git status",
    "pip install pytest",
    'git commit -m "run pytest -q later"',
])
def test_from_90_other_commands_go_on(project: Path, command: str) -> None:
    """Break: past 90% the guard refuses targeted runs or commands that only mention pytest."""
    fake_usage(92)
    write_handoff(project, NOW + 1)
    call("Read", file_path="x", now=NOW)
    assert call("Bash", command=command, now=NOW + 2) == (0, "")


def test_from_90_new_subagents_are_refused_and_edits_go_on(project: Path) -> None:
    """Break: a review pass starts past 90%, or ordinary work stops there."""
    fake_usage(95)
    write_handoff(project, NOW + 1)
    call("Read", file_path="x", now=NOW)
    assert refused(call("Agent", prompt="review", subagent_type="x", now=NOW + 2), STOP)
    assert refused(call("Task", prompt="review", now=NOW + 2), STOP)
    assert call("Edit", file_path=str(project / "app" / "x.py"), old_string="a", new_string="b",
                now=NOW + 2) == (0, "")
    assert call("Write", file_path=str(project / "docs" / "HANDOFF.md"), content="x", now=NOW + 2) == (0, "")


@pytest.mark.parametrize("raw", ["", "not json", "[]", "{}", '{"tool_name": ["Agent"]}'])
def test_input_that_is_not_a_tool_call_passes(project: Path, raw: str) -> None:
    """Break: the guard blocks on input it cannot read."""
    fake_usage(95)
    err = io.StringIO()
    assert usage_guard.main(io.StringIO(raw), err, now=NOW) == 0
    assert err.getvalue() == ""


def test_the_scripts_run_as_claude_code_runs_them(project: Path) -> None:
    """Break: a script that fails as a process (its entry point, stdin, stdout or the exit code) while its
    functions pass."""
    payload = {"rate_limits": {"five_hour": {"used_percentage": 92.5, "resets_at": time.time() + 3_600}},
               "context_window": {"used_percentage": 3.2}}
    shown = subprocess.run([sys.executable, str(HOOKS / "statusline.py")], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=60, check=False)
    assert (shown.returncode, shown.stdout) == (0, "5h 92% | ctx 3%\n")
    tool_call = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": {"prompt": "review"}}
    guarded = subprocess.run([sys.executable, str(HOOKS / "usage_guard.py")], input=json.dumps(tool_call),
                             capture_output=True, text=True, timeout=60, check=False)
    assert guarded.returncode == 2
    assert guarded.stderr == f"Blocked by .claude/hooks/usage_guard.py: {pause(92)}\n"
