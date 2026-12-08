"""The four languages on real containers (E1-3a, plan "Tests"): the judge's Program over DockerRunner, each language
at its Run profile, giving AC, WA, RE and TLE and a compile error; Java's class Main message; deep recursion in C (the
stack limit is the memory limit, D-100) and in Java (-Xss64m); javac and the JVM in 128 MiB."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.e1_execution.files import RunFolder
from app.e1_execution.judge import JAVA_CLASS_MESSAGE, Program, case_verdict
from tests.e1.boxes import Boxes

pytestmark = pytest.mark.docker

PROFILE = {"prog.c": "run_profile_c", "prog.cpp": "run_profile_cpp", "Main.java": "run_profile_java",
           "prog.py": "run_profile_py"}
GIVEN, EXPECTED = b"21\n", b"42\n"

C_DOUBLE = '#include <stdio.h>\nint main(void) { long n; if (scanf("%ld", &n) != 1) return 1; printf("%ld\\n", n * K); }\n'
CPP_DOUBLE = "#include <iostream>\nint main() { long n; std::cin >> n; std::cout << n * K << \"\\n\"; }\n"
JAVA_DOUBLE = ("import java.util.Scanner;\npublic class Main { public static void main(String[] args) {\n"
               "  long n = new Scanner(System.in).nextLong(); System.out.println(n * K); } }\n")
PY_DOUBLE = "n = int(input())\nprint(n * K)\n"
PROGRAMS = {
    "prog.c": {
        "AC": C_DOUBLE.replace("K", "2"),
        "WA": C_DOUBLE.replace("K", "2 + 1"),
        "RE": "int main(void) { volatile int *p = 0; *p = 1; return 0; }\n",
        "TLE": "int main(void) { volatile unsigned long x = 0; for (;;) x++; }\n",
    },
    "prog.cpp": {
        "AC": CPP_DOUBLE.replace("K", "2"),
        "WA": CPP_DOUBLE.replace("K", "2 + 1"),
        "RE": "#include <stdexcept>\nint main() { throw std::runtime_error(\"boom\"); }\n",
        "TLE": "int main() { volatile unsigned long x = 0; for (;;) x++; }\n",
    },
    "Main.java": {
        "AC": JAVA_DOUBLE.replace("K", "2"),
        "WA": JAVA_DOUBLE.replace("K", "2 + 1"),
        "RE": "public class Main { public static void main(String[] args) { throw new RuntimeException(\"boom\"); } }\n",
        "TLE": "public class Main { public static void main(String[] args) { while (true) { } } }\n",
    },
    "prog.py": {
        "AC": PY_DOUBLE.replace("K", "2"),
        "WA": PY_DOUBLE.replace("K", "2 + 1"),
        "RE": "raise ValueError('boom')\n",
        "TLE": "while True:\n    pass\n",
    },
}
BROKEN = {"prog.c": "int main(void) { return }\n", "prog.cpp": "int main() { return }\n",
          "Main.java": "public class Main { public static void main(String[] args) { int x = } }\n",
          "prog.py": "def f(:\n    pass\n"}
DEEP_C = """\
#include <stdio.h>
__attribute__((noinline)) static int depth(int n) { /* about 128 bytes a frame: 64 MiB at 500,000 */
    volatile char pad[100];
    pad[0] = (char)n;
    if (n == 0) return 0;
    return depth(n - 1) + (pad[0] & 1);
}
int main(void) { depth(500000); puts("ok"); return 0; }
"""
DEEP_JAVA = ("public class Main {\n  static int depth(int n) { return n == 0 ? 0 : 1 + depth(n - 1); }\n"
             "  public static void main(String[] args) { System.out.println(depth(200000)); } }\n")


def attempt(boxes: Boxes, source: str, text: str, ram_mib: int | None = None) -> Program:
    """A started box with the source at /job, at its language's Run profile unless ram_mib is given."""
    ram = ram_mib if ram_mib is not None else boxes.config.profile(PROFILE[source])[1]
    box = boxes.start(ram_mib=ram, files={source: text.encode()})
    folder = boxes.data.parent / "attempt"
    folder.mkdir()
    return Program(boxes.runner, box.name, source, ram, RunFolder(folder), boxes.config.compile_timeout_s,
                   boxes.config.output_cap_bytes)


def case(program: Program) -> tuple[Path, Path]:
    given, expected = program.run.folder / "01.in", program.run.folder / "01.expected"
    given.write_bytes(GIVEN)
    expected.write_bytes(EXPECTED)
    return given, expected


@pytest.mark.parametrize("verdict", ["AC", "WA", "RE", "TLE"])
@pytest.mark.parametrize("source", list(PROGRAMS))
def test_each_language_gives_each_verdict(boxes: Boxes, source: str, verdict: str) -> None:
    program = attempt(boxes, source, PROGRAMS[source][verdict])
    assert program.compile(), program.run.compile_log.read_text()
    given, expected = case(program)
    result = program.run_case(1, given, 1000 if verdict == "TLE" else 5000)
    assert case_verdict(result, program.run.case_output(1), expected) == verdict


@pytest.mark.parametrize("source", list(BROKEN))
def test_a_compile_error_ends_the_compile_with_the_compilers_message(boxes: Boxes, source: str) -> None:
    program = attempt(boxes, source, BROKEN[source])
    assert not program.compile()
    assert program.run.compile_log.stat().st_size > 0


def test_java_without_class_main_gets_the_class_main_message(boxes: Boxes) -> None:
    program = attempt(boxes, "Main.java", "class Solution { public static void main(String[] args) { } }\n")
    assert not program.compile()
    assert program.run.compile_log.read_text().startswith(JAVA_CLASS_MESSAGE)


@pytest.mark.parametrize(("source", "text", "printed"), [("prog.c", DEEP_C, b"ok\n"),
                                                         ("Main.java", DEEP_JAVA, b"200000\n")])
def test_deep_recursion_runs(boxes: Boxes, source: str, text: str, printed: bytes) -> None:
    """C's stack limit is its memory limit (an 8 MiB stack ends this at about 65,000 frames); Java's -Xss64m."""
    program = attempt(boxes, source, text)
    assert program.compile(), program.run.compile_log.read_text()
    given, _ = case(program)
    result = program.run_case(1, given, 10000)
    assert (result.exit_code, result.timed_out) == (0, False), program.run.case_output(1).read_bytes()
    assert program.run.case_output(1).read_bytes() == printed


def test_javac_and_the_jvm_fit_in_128_mib(boxes: Boxes) -> None:
    program = attempt(boxes, "Main.java", PROGRAMS["Main.java"]["AC"], ram_mib=128)
    assert program.compile(), program.run.compile_log.read_text()
    given, expected = case(program)
    result = program.run_case(1, given, 5000)
    assert case_verdict(result, program.run.case_output(1), expected) == "AC"
