"""Slice E1-2: PRODUCT_SPEC section 19's regression test (E1-2 on FakeRunner, E1-3 on Docker): a program that links
its output file to a file under DATA_DIR/problems gets WA and shows nothing of it, on the judge's compare path and on
every display. D-143: the server reads captured output from the attempt's own folder, never from out/, where the
program does as it likes; and cleaning out/ up removes the links, never what they lead to.
"""
from __future__ import annotations

import os
from pathlib import Path

from tests.e1.rig import Rig, text
from tests.e1.support import Call

SECRET = b"the secret answer"


def plant(link: Path, target: Path) -> None:
    """What a program in the sandbox can do to /out: a symbolic link to the expected output. Where this OS refuses one
    (Windows without the privilege), a hard link, which a host reading out/ would follow just the same."""
    try:
        link.symlink_to(target)
    except OSError:
        os.link(target, link)


def shown(rig: Rig, folder: Path) -> list[bytes]:
    """Everything the server kept or shows for the attempt."""
    return [path.read_bytes() for path in folder.rglob("*") if path.is_file()]


def test_a_submit_that_links_its_outputs_to_the_expected_ones_gets_wa(rig: Rig):
    problem = rig.problem([SECRET + b" 1\n", SECRET + b" 2\n"])
    expected = rig.data / "problems" / str(problem)

    def answer(call: Call) -> None:
        if call.stdin is not None and call.stdin.parent == expected.resolve():
            out = rig.runner.specs[-1].out_dir
            for name in (f"{call.stdin.stem}.txt", f"{int(call.stdin.stem):02d}.txt", "stdout.txt"):
                if not (out / name).exists():
                    plant(out / name, call.stdin.with_suffix(".out"))

    rig.runner.answer = answer  # type: ignore[assignment]
    job = rig.job("code_eval", "prog.c", text("prog.c", "print wrong"), problem_id=problem)
    rig.run(job)
    assert [(n, verdict) for n, verdict, _ in rig.results(job)] == [(1, "WA"), (2, "WA")]
    assert rig.attempts(job)[0][3:] == ("completed", "Wrong Answer 0/2")
    folder = rig.folder(job)
    assert (folder / "01.txt").read_bytes() == b"wrong\n"
    assert not any(SECRET in content for content in shown(rig, folder))
    assert (expected / "01.out").read_bytes() == SECRET + b" 1\n"  # the clean-up removed the links only


def test_a_run_that_links_its_output_to_the_sample_shows_its_own(rig: Rig):
    problem = rig.problem([], samples=[(b"1\n", SECRET + b"\n")])
    sample = rig.data / "problems" / str(problem) / "samples" / "1.out"

    def answer(call: Call) -> None:
        if call.stdin is not None and call.stdin.name == "1.in":
            out = rig.runner.specs[-1].out_dir
            for name in ("stdout_1.txt", "1.txt", "stdout.txt"):
                plant(out / name, sample)

    rig.runner.answer = answer  # type: ignore[assignment]
    job = rig.job("code_run", "prog.c", text("prog.c", "print wrong"), problem_id=problem, inputs=(b"1\n",),
                  samples=(1,))
    rig.run(job)
    item, = rig.result(job)["runs"]
    assert (item["stdout"], item["verdict"]) == ("wrong\n", "WA")
    assert not any(SECRET in content for content in shown(rig, rig.folder(job)))
    assert sample.read_bytes() == SECRET + b"\n"
