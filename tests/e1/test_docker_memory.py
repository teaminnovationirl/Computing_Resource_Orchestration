"""Memory limits on real containers (E1-3a, plan "Tests"): the memory verdict is oom_kill rising in the box's
memory.events, never exit 137. A job that uses twice its memory fails with memory_limit, in C and in Python; a program
that kills itself with SIGKILL gets RE; a slow allocator that reaches the limit near its time limit is memory_limit,
not timeout."""
from __future__ import annotations

import pytest

from app.common.types import Vector
from tests.e1.boxes import Box, Boxes
from tests.e1.rig import Rig
from tests.helpers import assert_invariants

pytestmark = pytest.mark.docker

HOG_C = """\
#include <stdlib.h>
int main(void) { /* volatile stores touch every page: -O2 drops memory nothing reads */
    size_t size = (size_t)256 << 20;
    volatile char *p = malloc(size);
    if (p == NULL) return 3;
    for (size_t i = 0; i < size; i += 4096) p[i] = 1;
    return 0;
}
"""
HOG_PY = "x = b'x' * (256 << 20)\nprint(len(x))\n"
SELF_KILL_C = "#include <signal.h>\nint main(void) { raise(SIGKILL); return 0; }\n"
SLOW_C = """\
#include <stdlib.h>
#include <unistd.h>
int main(void) {
    for (int i = 0; i < 64; i++) { /* 8 MiB every 100 ms: past 128 MiB after about 1.6 s */
        volatile char *p = malloc((size_t)8 << 20);
        if (p == NULL) return 3;
        for (size_t j = 0; j < ((size_t)8 << 20); j += 4096) p[j] = 1;
        usleep(100000);
    }
    return 0;
}
"""
SMALL = Vector(1000, 128)
# Fills the box's memory with one kind of what outlives a program, until what the box cannot give back (its memory
# less the file cache, tmpfs and shared memory kept) is within argv[2] bytes of memory.max, then exits 0 (E13-SR-3).
FILL_C = r"""
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/msg.h>
#include <sys/sem.h>
#include <sys/shm.h>
#include <unistd.h>

static long max_bytes, head;

static long number(const char *path) {
    FILE *f = fopen(path, "r");
    long value = -1;
    if (f != NULL) {
        if (fscanf(f, "%ld", &value) != 1) value = -1;
        fclose(f);
    }
    return value;
}

static long stat_of(const char *key) {
    FILE *f = fopen("/sys/fs/cgroup/memory.stat", "r");
    char name[64];
    long value, found = 0;
    if (f == NULL) return 0;
    while (fscanf(f, "%63s %ld", name, &value) == 2)
        if (strcmp(name, key) == 0) found = value;
    fclose(f);
    return found;
}

static long pinned(void) { return number("/sys/fs/cgroup/memory.current") - stat_of("file") + stat_of("shmem"); }

static int room(void) { return max_bytes - pinned() > head; }

static void files(void) {
    static char chunk[65536];
    const char *paths[] = {"/dev/shm/fill", "/tmp/fill", "/out/fill.data"};
    for (int i = 0; i < 3; i++) {
        int fd = open(paths[i], O_WRONLY | O_CREAT | O_APPEND, 0600);
        if (fd < 0) continue;
        while (room() && write(fd, chunk, sizeof chunk) == (ssize_t) sizeof chunk)
            ;
        close(fd);
    }
}

static void queues(void) {
    struct { long type; char text[1]; } message = {1, {0}};
    while (room()) {
        int queue = msgget(IPC_PRIVATE, 0600);
        if (queue < 0) return;
        for (long sent = 1; msgsnd(queue, &message, 0, IPC_NOWAIT) == 0; sent++)
            if (sent % 256 == 0 && !room()) return;
    }
}

static void semaphores(void) {
    while (room())
        if (semget(IPC_PRIVATE, 250, 0600) < 0) return;
}

static void segments(void) { /* each the size of what is left, until nothing is: the kernel frees slab meanwhile */
    while (room()) {
        long size = max_bytes - pinned() - head;
        if (size < 65536) size = 65536;
        int id = shmget(IPC_PRIVATE, (size_t) size, 0600);
        if (id < 0) return;
        volatile char *at = shmat(id, NULL, 0);
        if (at == (void *) -1) return;
        for (long i = 0; i < size && room(); i += 65536)
            for (long j = i; j < i + 65536 && j < size; j += 4096) at[j] = 1;
    }
}

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    max_bytes = number("/sys/fs/cgroup/memory.max");
    head = atol(argv[2]);
    if (strcmp(argv[1], "files") == 0) files();
    else if (strcmp(argv[1], "queues") == 0) queues();
    else if (strcmp(argv[1], "semaphores") == 0) semaphores();
    else if (strcmp(argv[1], "segments") == 0) segments();
    else return 2;
    printf("%s: %ld of %ld bytes pinned\n", argv[1], pinned(), max_bytes);
    return 0;
}
"""
HEAD = 512 << 10  # what the fill leaves free: an exec needs more (scratchpad sr3.py: 1 MiB and 512 KiB broke it)


def oom_kills(box: Box) -> int:
    said = box.sh("cat /sys/fs/cgroup/memory.events")
    return next(int(value) for key, value in map(str.split, said.text.splitlines()) if key == "oom_kill")


def test_twice_its_memory_raises_oom_kill_and_the_box_goes_on(boxes: Boxes) -> None:
    box = boxes.start(ram_mib=128)
    before = oom_kills(box)
    said = box.run("python3", "-c", "x = b'x' * (256 << 20)")
    assert (said.result.oom_killed, said.result.timed_out) == (True, False)
    assert oom_kills(box) == before + 1
    assert box.sh("echo next").out == b"next\n"


def filler(boxes: Boxes, ram_mib: int) -> Box:
    box = boxes.start(ram_mib=ram_mib, files={"fill.c": FILL_C.encode()})
    built = box.run("gcc", "-O2", "-o", "/out/fill", "/job/fill.c", merge=True)
    assert built.result.exit_code == 0, built.out
    return box


@pytest.mark.parametrize("kind", ["files", "queues", "semaphores", "segments"])
def test_what_a_program_leaves_behind_cannot_fill_the_smallest_box(boxes: Boxes, kind: str) -> None:
    """E13-SR-3: a program that filled its box's memory with what outlives it, to 512 KiB under memory.max, then exited
    0, left no memory for the control read: the read failed after the helper too and the case was a sandbox error, a
    failure of the server caused by a program, and the next command did not start. The box's files, message queues
    and semaphores now stay well under the smallest memory limit (128 MiB, problems' CHECK), and a shared memory
    segment goes with its last process (the owner's decision, D-287): the program's own result, and the next runs."""
    box = filler(boxes, 128)
    said = box.run("/out/fill", kind, str(HEAD))
    assert (said.result.exit_code, said.result.oom_killed) == (0, False), said.out
    assert box.sh("echo next").out == b"next\n"


def test_a_box_its_files_can_fill_gives_memory_limit_never_a_sandbox_error(boxes: Boxes) -> None:
    """E13-SR-3's backstop (D-287): a box smaller than its files' total (a Run profile set under 128 MiB) can still be
    filled. When the control read fails again after the helper has killed every job process, only what the program
    left holds the memory: memory_limit, which ends the job, never a sandbox error."""
    box = filler(boxes, 64)
    said = box.run("/out/fill", "files", str(HEAD))
    assert said.result.oom_killed, said.out


def test_sigkill_by_the_program_itself_is_no_memory_kill(boxes: Boxes) -> None:
    """Catches the memory verdict read from exit 137 (planted bug 2)."""
    said = boxes.start(ram_mib=128).sh("kill -9 $$")
    assert (said.result.exit_code, said.result.oom_killed) == (137, False)


@pytest.mark.parametrize(("source", "program"), [("prog.c", HOG_C), ("prog.py", HOG_PY)])
def test_a_job_using_twice_its_memory_fails_with_memory_limit(docker_rig: Rig, source: str, program: str) -> None:
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=5000, memory_limit_mib=128)
    job = rig.job("code_eval", source, program, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert rig.reasons(job)[-2] == ("failed", "E1", "memory limit exceeded")
    assert rig.attempts(job)[0][3] == "memory_limit"
    assert rig.sandbox.list_sandboxes(job.job_id) == []
    assert_invariants(settled=True)


def test_a_program_that_kills_itself_with_sigkill_gets_re(docker_rig: Rig) -> None:
    """Catches the memory verdict read from exit 137 (planted bug 2), through the judge."""
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=2000, memory_limit_mib=128)
    job = rig.job("code_eval", "prog.c", SELF_KILL_C, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert [(n, verdict) for n, verdict, _ in rig.results(job)] == [(1, "RE")]
    assert rig.attempts(job)[0][3:] == ("completed", "Runtime Error 0/1")
    assert_invariants(settled=True)


def test_a_slow_allocator_reaching_the_limit_near_its_time_limit_is_memory_limit_not_timeout(
        docker_rig: Rig) -> None:
    rig = docker_rig
    problem = rig.problem([b"1\n"], time_limit_ms=2000, memory_limit_mib=128)
    job = rig.job("code_eval", "prog.c", SLOW_C, problem_id=problem, vector=SMALL)
    rig.run(job)
    assert rig.reasons(job)[-2] == ("failed", "E1", "memory limit exceeded")
    assert rig.attempts(job)[0][3] == "memory_limit"
    assert_invariants(settled=True)
