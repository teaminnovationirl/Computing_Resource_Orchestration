"""The pages' logic under Node's built-in test runner (the owner's answer of 2026-12-10; D-303): `node --test` over
tests/web/js, run as a child process with an argument list. Skipped, naming the version needed, where Node is missing
or older than 22.7 (module syntax detection runs web/js's .js files as ES modules with no package.json)."""
from __future__ import annotations

import re
import shutil
import subprocess
from typing import Final

import pytest

from tests.helpers import ROOT

NODE_MIN: Final = (22, 7)
GLOB: Final = "tests/web/js/*.test.mjs"  # node expands it itself; a folder argument is read as a file (D-303)
NODE_S: Final = 120


def node() -> str:
    exe = shutil.which("node")
    if exe is None:
        pytest.skip("Node 22.7 or later is needed for tests/web/js; node is not on PATH")
    shown = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30, check=False).stdout
    found = re.match(r"v(\d+)\.(\d+)", shown.strip())
    if found is None or (int(found.group(1)), int(found.group(2))) < NODE_MIN:
        pytest.skip(f"Node 22.7 or later is needed for tests/web/js; found {shown.strip() or 'no version'}")
    return exe


def test_the_pages_logic_passes_under_nodes_test_runner():
    """Every tests/web/js file passes, with no warning on node's stderr (a module-type warning would mean a
    package.json without "type" appeared above web/js). Node's own output is shown on failure."""
    done = subprocess.run([node(), "--test", "--test-reporter=spec", GLOB], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=NODE_S, check=False)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-3000:]
    assert "Warning" not in done.stderr, done.stderr[-3000:]
    assert re.search(r"(?m)^\S*\s*fail 0\s*$", done.stdout), done.stdout[-3000:]
