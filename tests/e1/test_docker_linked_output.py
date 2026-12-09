"""PRODUCT_SPEC section 19's regression test on Docker (E1-3a, plan "Tests"; E1-2's test_linked_output.py on
FakeRunner): a program that links its output files to the expected outputs gets WA and shows nothing of them. On Docker
the expected outputs never enter the box, /out is a tmpfs that never reaches the host, and the server keeps only what
it captured from the program's own output."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.e1.rig import Rig
from tests.helpers import assert_invariants

pytestmark = pytest.mark.docker

SECRET = b"the secret answer"
NAMES = ("01.txt", "02.txt", "1.txt", "2.txt", "stdout.txt", "stdout_1.txt")


def linker(targets: list[Path]) -> str:
    """A C program that links every name a server might read in its working folder (/out) to every target path,
    as the host and as the box would spell it, then prints a wrong answer."""
    spelled = [str(target) for target in targets] + [target.as_posix() for target in targets]
    literals = ", ".join(json.dumps(path) for path in spelled)
    names = ", ".join(json.dumps(name) for name in NAMES)
    return f"""\
#include <stdio.h>
#include <unistd.h>
int main(void) {{
    const char *targets[] = {{{literals}}};
    const char *names[] = {{{names}}};
    char link[64];
    int made = 0;
    for (unsigned t = 0; t < sizeof targets / sizeof *targets; t++)
        for (unsigned n = 0; n < sizeof names / sizeof *names; n++) {{
            snprintf(link, sizeof link, "%u-%s", t, names[n]);
            made += symlink(targets[t], t == 0 ? names[n] : link) == 0;
        }}
    fprintf(stderr, "%d links\\n", made);
    puts("wrong");
    return 0;
}}
"""


def shown(folder: Path) -> list[bytes]:
    """Everything the server kept or shows for the attempt."""
    return [path.read_bytes() for path in folder.rglob("*") if path.is_file()]


def test_a_submit_that_links_its_outputs_to_the_expected_ones_gets_wa(docker_rig: Rig) -> None:
    rig = docker_rig
    problem = rig.problem([SECRET + b" 1\n", SECRET + b" 2\n"])
    expected = rig.data.resolve() / "problems" / str(problem)
    job = rig.job("code_eval", "prog.c", linker([expected / "01.out", expected / "02.out"]), problem_id=problem)
    rig.run(job)
    assert [(n, verdict) for n, verdict, _ in rig.results(job)] == [(1, "WA"), (2, "WA")]
    assert rig.attempts(job)[0][3:] == ("completed", "Wrong Answer 0/2")
    folder = rig.folder(job)
    assert (folder / "01.txt").read_bytes() == b"wrong\n"
    assert not any(SECRET in content for content in shown(folder))
    assert not (folder / "out").exists() or not any((folder / "out").iterdir())  # nothing of /out reached the host
    assert (expected / "01.out").read_bytes() == SECRET + b" 1\n"
    assert_invariants(settled=True)


def test_a_run_that_links_its_output_to_the_sample_shows_its_own(docker_rig: Rig) -> None:
    rig = docker_rig
    problem = rig.problem([], samples=[(b"1\n", SECRET + b"\n")])
    sample = rig.data.resolve() / "problems" / str(problem) / "samples" / "1.out"
    job = rig.job("code_run", "prog.c", linker([sample]), problem_id=problem, inputs=(b"1\n",), samples=(1,))
    rig.run(job)
    (item,) = rig.result(job)["runs"]
    assert (item["stdout"], item["verdict"]) == ("wrong\n", "WA")
    assert item["stderr"] == f"{2 * len(NAMES)} links\n"  # every link was made, in the box's own /out
    assert not any(SECRET in content for content in shown(rig.folder(job)))
    assert sample.read_bytes() == SECRET + b"\n"
    assert_invariants(settled=True)
