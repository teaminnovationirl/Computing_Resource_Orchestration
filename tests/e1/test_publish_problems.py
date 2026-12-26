"""E1Port.publish_problems() (PRODUCT_SPEC sections 16 and 17; slice E1-4): problems move to the bank, all of them or
none, and a repeat changes nothing."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.common.db import tx
from app.common.errors import NotFound
from app.common.ports import engines
from tests.e1.rig import Rig
from tests.helpers import logged, make_user


def make(count: int) -> list[int]:
    owner = make_user("faculty")
    with tx("E1") as t:
        return [row[0] for row in t.execute(
            "INSERT INTO problems (created_by, title, time_limit_ms) SELECT %s, 'P', 1000 FROM generate_series(1, %s) "
            "RETURNING problem_id", (owner, count)).fetchall()]


def bank() -> list[tuple[int, str]]:
    """(problem_id, xmin) of each bank problem: xmin changes with every write of the row."""
    with tx("E1") as t:
        return [(row[0], row[1]) for row in t.execute(
            "SELECT problem_id, xmin::text FROM problems WHERE visibility = 'bank' ORDER BY problem_id").fetchall()]


def test_the_problems_named_and_no_other_become_bank_problems(rig: Rig, json_log: Path):
    """Catches a missing WHERE, which would put every teacher's exam problems before the students."""
    first, second, third = make(3)
    engines().e1.publish_problems([third, first], "FAC001")
    assert [problem for problem, _ in bank()] == [first, third]
    [line] = logged(json_log, "problems_published")
    assert (line["user_id"], line["problem_ids"], line["changed"]) == ("FAC001", [first, third], [first, third])
    assert second not in line["problem_ids"]


def test_a_repeat_writes_nothing(rig: Rig):
    """E4 repeats the request when it failed between E2's event and this change (section 16)."""
    ids = make(2)
    engines().e1.publish_problems(ids, "FAC001")
    before = bank()
    engines().e1.publish_problems([*ids, ids[0]], "ADM001")
    engines().e1.publish_problems([], "ADM001")
    assert bank() == before and len(before) == 2


def test_an_unknown_problem_publishes_none(rig: Rig):
    known = make(1)
    with pytest.raises(NotFound, match="987654"):
        engines().e1.publish_problems([*known, 987654], "FAC001")
    assert bank() == []


def test_two_at_once_in_opposite_orders_both_succeed(rig: Rig):
    """Two teachers name the same problems at once: neither gets an error, whichever order they name them in."""
    ids = make(40)
    for _ in range(25):
        with tx("E1") as t:
            t.execute("UPDATE problems SET visibility = 'private'")
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def publish(order: list[int], barrier: threading.Barrier = barrier,
                    errors: list[Exception] = errors) -> None:
            barrier.wait()
            try:
                engines().e1.publish_problems(order, "FAC001")
            except Exception as error:  # noqa: BLE001 (shown by the assert below)
                errors.append(error)

        threads = [threading.Thread(target=publish, args=(order,)) for order in (ids, ids[::-1])]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert errors == [] and len(bank()) == 40
