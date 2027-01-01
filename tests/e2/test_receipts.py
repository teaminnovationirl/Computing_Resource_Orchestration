"""Slice E2-8, step 4 (docs/plans/E2-8.md, question 4 and section 5): the receipts alone, on a clock that the test moves.
What submit() does with them is in test_sitting_submit.py."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.common.clock import FakeClock
from app.e2_scheduling.receipts import IN_ALL, KEPT_AT_MOST_S, KEPT_S, OF_ONE_STUDENT, Receipts, Sent, digest_of

CAP = 65536  # Config.source_max_bytes


def sent(number: int = 0, user_id: str = "S1", sitting_id: int = 1, problem_id: int = 12) -> Sent:
    return Sent(user_id, sitting_id, problem_id, hashlib.sha256(str(number).encode()).digest())


def never(_job_id: int) -> float | None:
    raise AssertionError("no job is asked about")


def kept(receipts: Receipts, which: Sent) -> bool:
    """Whether a Submit that arrives now would count as of the receipt's moment, which every test here sets to 0.0."""
    return receipts.first_arrival(which, 1e9, never) == 0.0


def test_the_numbers_of_the_plan():
    assert (KEPT_S, KEPT_AT_MOST_S, OF_ONE_STUDENT, IN_ALL) == (120.0, 900.0, 20, 5000)


def test_a_receipt_is_for_one_student_sitting_problem_and_file():
    """Catches a key that leaves one of the four out: another file, or somebody else's, would count as of this one's
    arrival."""
    receipts = Receipts(FakeClock())
    assert receipts.note(sent(), 0.0)
    assert kept(receipts, sent())
    for other in (sent(1), sent(user_id="S2"), sent(sitting_id=2), sent(problem_id=13)):
        assert not kept(receipts, other)
    receipts.used(sent())
    receipts.used(sent())  # nothing to drop any more: no error
    assert not kept(receipts, sent()) and len(receipts) == 0


def test_a_receipt_lasts_120_s_from_the_last_refusal_and_keeps_the_first_arrival():
    """Catches a second refusal that moves the arrival, by which the student's own retry would make them late, and one
    that leaves the 120 s as they were, so that a server busy for two minutes would end a faithful student's claim."""
    clock = FakeClock()
    receipts = Receipts(clock)
    receipts.note(sent(), 0.0)
    clock.advance(119)
    receipts.note(sent(), 119.0)
    clock.advance(120)
    assert kept(receipts, sent()) and len(receipts) == 1
    clock.advance(1)
    assert not kept(receipts, sent())
    receipts.note(sent(), 240.0)  # the old one is over: this is a new arrival
    assert receipts.first_arrival(sent(), 1e9, never) == 240.0


def test_a_receipt_never_makes_a_submit_later_than_it_is():
    clock = FakeClock()
    receipts = Receipts(clock)
    receipts.note(sent(), 5.0)
    assert receipts.first_arrival(sent(), 3.0, never) == 3.0
    receipts.note(sent(), 3.0)
    assert receipts.first_arrival(sent(), 9.0, never) == 3.0


def test_behind_another_submit_the_120_s_start_when_that_one_has_ended():
    """R3. Catches 120 s from the refusal: one Submit may itself be judged for 300 s. And no receipt is older than
    15 min, whatever the other job does."""
    clock = FakeClock()
    receipts = Receipts(clock)
    receipts.note(sent(), 0.0, behind=77)
    asked: list[int] = []

    def ended(ago: float | None):
        def answer(job_id: int) -> float | None:
            asked.append(job_id)
            return ago
        return answer

    clock.advance(500)
    for ago, counts in ((None, True), (0.0, True), (120.0, True), (120.5, False)):
        assert (receipts.first_arrival(sent(), 500.0, ended(ago)) == 0.0) is counts
    assert asked == [77] * 4
    clock.advance(400)
    assert receipts.first_arrival(sent(), 900.0, ended(None)) == 0.0
    clock.advance(1)
    assert receipts.first_arrival(sent(), 901.0, never) == 901.0


def test_a_student_has_20_receipts_and_pushes_out_only_their_own():
    """The hostile input budget (D-156). Catches a cap that one student fills for everybody, by other files or by made-up
    sittings: while the database is down nobody can say whose a sitting is."""
    receipts = Receipts(FakeClock())
    receipts.note(sent(user_id="S2"), 0.0)
    for number in range(50):
        assert receipts.note(sent(number, sitting_id=number), 0.0)
    assert len(receipts) == 21 and kept(receipts, sent(user_id="S2"))
    assert [number for number in range(50) if kept(receipts, sent(number, sitting_id=number))] == list(range(30, 50))
    receipts.note(sent(30, sitting_id=30), 0.0)  # sent again, so the newest: the next one pushes out 31
    receipts.note(sent(99), 0.0)
    assert kept(receipts, sent(30, sitting_id=30)) and not kept(receipts, sent(31, sitting_id=31))


def test_at_5000_a_new_student_gets_none_and_old_ones_make_room():
    """Catches a table that grows on, one that pushes out another student's, and one that stays full of old entries."""
    clock = FakeClock()
    receipts = Receipts(clock)
    for student in range(IN_ALL // OF_ONE_STUDENT):
        for number in range(OF_ONE_STUDENT):
            assert receipts.note(sent(number, user_id=f"S{student}"), 0.0)
    assert len(receipts) == IN_ALL
    assert not receipts.note(sent(user_id="new"), 0.0)
    assert receipts.note(sent(99, user_id="S7"), 0.0)  # in place of their own oldest
    assert len(receipts) == IN_ALL and not kept(receipts, sent(0, user_id="S7")) and kept(receipts, sent(0, user_id="S8"))
    clock.advance(121)
    assert receipts.note(sent(user_id="new"), 0.0) and len(receipts) == 1


def test_nothing_is_left_once_the_receipts_are_old():
    """D-157: no later Submit is needed for it. Catches an entry, or a student without any, that stays for good."""
    clock = FakeClock()
    receipts = Receipts(clock)
    receipts.note(sent(), 0.0)
    receipts.note(sent(1, user_id="S2"), 0.0, behind=77)
    clock.advance(121)
    receipts.drop_old()
    assert len(receipts) == 1 and list(receipts._kept) == ["S2"]
    clock.advance(780)
    receipts.drop_old()
    assert len(receipts) == 0 and receipts._kept == {}


def test_only_a_file_of_at_most_64_kib_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The hostile input budget (D-156): the hash comes before validation, which alone refuses a longer file. Counts the
    bytes that are read."""
    read: list[int] = []
    real = Path.read_bytes

    def counting(self: Path) -> bytes:
        data = real(self)
        read.append(len(data))
        return data

    monkeypatch.setattr(Path, "read_bytes", counting)
    path = tmp_path / "upload"
    path.write_bytes(b"x" * CAP)
    assert digest_of(path, CAP) == hashlib.sha256(b"x" * CAP).digest()
    with path.open("r+b") as file:
        file.truncate(50 * 1024 * 1024)
    assert digest_of(path, CAP) is None
    assert read == [CAP]
