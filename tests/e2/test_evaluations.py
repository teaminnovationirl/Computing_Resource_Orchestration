"""Slice E2-8, step 1 (docs/plans/E2-8.md sections 2, 6 and 7): create() writes a draft, all of it or nothing, and publish()
opens it to its students. Whom an evaluation is for (R4) and create() beside E1's publish_problems() (R2), on real
PostgreSQL."""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

import psycopg
import pytest

from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import User
from app.e1_execution.problems import publish_problems
from app.e2_scheduling import E2Service
from app.e2_scheduling.evaluations import NewEvaluation, create, publish
from tests.helpers import Start, TempDb, assert_invariants, logged, login_of, make_user, school_class, together

TEACHER, ADMINISTRATOR, STUDENT = "FAC001", "ADM001", "01FE24BCS901"  # db/demo.sql's
NOW = datetime.now(UTC).replace(microsecond=0)
HOUR = timedelta(hours=1)
TIMES = 100
FIELDS = ("faculty_id, kind, title, status, opens_at, closes_at, duration_s, scoring, roster_only, ip_range::text, "
          "results_held, cases_released_at")


def rows(query: str, *params: object) -> list[tuple[Any, ...]]:
    with tx("E2") as t:
        return t.execute(query.encode(), params).fetchall()


def problems(count: int = 1, owner: str = TEACHER, visibility: str = "private") -> list[int]:
    with tx("E1") as t:
        return [row[0] for row in t.execute(
            "INSERT INTO problems (created_by, title, time_limit_ms, visibility) SELECT %s, 'P', 1000, %s "
            "FROM generate_series(1, %s) RETURNING problem_id", (owner, visibility, count)).fetchall()]


def exam(**changed: Any) -> NewEvaluation:
    """An exam that began an hour ago and that anybody may join; its problem is new unless problems are given."""
    given: dict[str, Any] = {
        "kind": "exam", "title": "Test 1", "opens_at": NOW - HOUR, "closes_at": NOW + HOUR, "languages": ("c", "py"),
        "open_to_all": True} | changed
    if "problems" not in given:
        given["problems"] = ((problems()[0], 100),)
    return NewEvaluation(**given)


def practice(**changed: Any) -> NewEvaluation:
    return exam(**{"kind": "practice", "duration_s": 3600, "open_to_all": False} | changed)


def refusal(call: partial[Any]) -> tuple[int, str | None, str]:
    with pytest.raises(ApiError) as refused:
        call()
    return refused.value.status, refused.value.field, refused.value.error


# ---- what create() writes ----------------------------------------------------------------------------------------------

def test_an_evaluation_is_written_as_it_was_given(seeded: TempDb, json_log: Path):
    """The problems keep the order they were given in, whatever order they are inserted in (R2)."""
    first, second, third = problems(3)
    class_id = school_class()
    opens = datetime(2027, 3, 1, 10, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    new = NewEvaluation(kind="exam", title="  Lab test 2  ", opens_at=opens, closes_at=opens + 6 * HOUR,
                        problems=((third, 1), (first, 1000), (second, 30)), languages=("py", "c"), classes=(class_id,),
                        scoring="all_or_nothing", ip_range="10.1.0.0/16", results_held=True)
    made = create("fac001", new)
    assert rows(f"SELECT {FIELDS} FROM lab_sessions WHERE lab_session_id = %s", made) == [  # noqa: S608 (a constant)
        (TEACHER, "exam", "Lab test 2", "draft", opens, opens + 6 * HOUR, None, "all_or_nothing", True, "10.1.0.0/16",
         True, None)]
    assert rows("SELECT position, problem_id, points FROM evaluation_problems WHERE lab_session_id = %s ORDER BY position",
                made) == [(1, third, 1), (2, first, 1000), (3, second, 30)]
    assert rows("SELECT language FROM evaluation_languages WHERE lab_session_id = %s ORDER BY language", made) == [
        ("c",), ("py",)]
    assert rows("SELECT class_id FROM evaluation_classes WHERE lab_session_id = %s", made) == [(class_id,)]
    [line] = logged(json_log, "evaluation_created")
    assert (line["lab_session_id"], line["user_id"], line["kind"]) == (made, TEACHER, "exam")


def test_a_practice_evaluation_without_a_window_is_open_for_ten_years(seeded: TempDb):
    """PRODUCT_SPEC section 11: no timestamp may be infinite."""
    made = create(TEACHER, practice(opens_at=None, closes_at=None))
    assert rows("SELECT opens_at BETWEEN clock_timestamp() - interval '1 minute' AND clock_timestamp(), "
                "closes_at = opens_at + interval '10 years', duration_s FROM lab_sessions WHERE lab_session_id = %s",
                made) == [(True, True, 3600)]


def test_the_largest_evaluation_is_taken(seeded: TempDb):
    """Every cap at its value: the title, the window, the problems and their points, the languages and the classes."""
    made = create(TEACHER, exam(title="t" * 200, opens_at=NOW, closes_at=NOW + 6 * HOUR,
                                problems=tuple((n, 1000) for n in problems(20)), languages=("py", "java", "cpp", "c"),
                                classes=tuple(school_class() for _ in range(10))))
    assert rows("SELECT count(*), max(position) FROM evaluation_problems WHERE lab_session_id = %s", made) == [(20, 20)]
    for seconds in (300, 21600):
        assert create(TEACHER, practice(duration_s=seconds)) > made


@pytest.mark.parametrize(("changed", "field"), [
    ({"kind": "lab"}, "kind"), ({"title": ""}, "title"), ({"title": " \t "}, "title"), ({"title": "t" * 201}, "title"),
    ({"title": "one\ntwo"}, "title"), ({"title": "a\0b"}, "title"),
    ({"opens_at": None}, "opens_at"), ({"closes_at": None}, "closes_at"), ({"opens_at": None, "closes_at": None}, "opens_at"),
    ({"opens_at": datetime(2027, 3, 1, 10)}, "opens_at"),  # noqa: DTZ001 (that it has no offset is the case)
    ({"closes_at": datetime(2099, 3, 1, 10)}, "closes_at"),  # noqa: DTZ001
    ({"closes_at": NOW - HOUR}, "closes_at"), ({"closes_at": NOW - 2 * HOUR}, "closes_at"),
    ({"opens_at": datetime(1999, 12, 31, 23, tzinfo=UTC), "closes_at": datetime(2000, 1, 1, 1, tzinfo=UTC)}, "opens_at"),
    ({"opens_at": datetime(2100, 12, 31, 23, tzinfo=UTC), "closes_at": datetime(2101, 1, 1, 1, tzinfo=UTC)}, "closes_at"),
    ({"closes_at": NOW + 5 * HOUR + timedelta(seconds=1)}, "closes_at"),
    ({"duration_s": 3600}, "duration_s"),
    ({"problems": ()}, "problems"), ({"problems": tuple((n, 1) for n in range(1, 22))}, "problems"),
    ({"problems": ((12, 1), (12, 2))}, "problems"), ({"problems": ((12, 0),)}, "problems"),
    ({"problems": ((12, 1001),)}, "problems"),
    ({"languages": ()}, "languages"), ({"languages": ("c", "c")}, "languages"), ({"languages": ("c", "rust")}, "languages"),
    ({"classes": (1, 1)}, "classes"), ({"classes": tuple(range(1, 12))}, "classes"),
    ({"scoring": "best"}, "scoring"),
    ({"ip_range": "10.1.0.1/16"}, "ip_range"), ({"ip_range": "the lab"}, "ip_range"), ({"ip_range": ""}, "ip_range"),
    ({"ip_range": "fe80::%eth0/64"}, "ip_range"),
], ids=str)
def test_what_an_exam_may_not_be_is_a_400(changed: dict[str, Any], field: str):
    """Before anything is asked of the database: there is none here, and tx() would say so."""
    status, named, error = refusal(partial(create, TEACHER, exam(**{"problems": ((12, 100),)} | changed)))
    assert (status, named) == (400, field) and error


@pytest.mark.parametrize(("changed", "field"), [
    ({"duration_s": None}, "duration_s"), ({"duration_s": 299}, "duration_s"), ({"duration_s": 21601}, "duration_s"),
    ({"opens_at": None}, "opens_at"), ({"closes_at": None}, "closes_at"),
    ({"ip_range": "10.1.0.0/16"}, "ip_range"), ({"results_held": True}, "results_held"),
], ids=str)
def test_what_a_practice_evaluation_may_not_be_is_a_400(changed: dict[str, Any], field: str):
    """Sections 11 and 14: no address range and nothing held back; a window has both its ends or neither."""
    assert refusal(partial(create, TEACHER, practice(problems=((12, 100),), **changed)))[:2] == (400, field)


# ---- whose problems and classes, and whom it is for (R4) -----------------------------------------------------------------

@pytest.mark.parametrize("owner", [STUDENT, ADMINISTRATOR, "NOBODY"])
def test_only_a_teacher_owns_an_evaluation(seeded: TempDb, owner: str):
    new = exam()
    status, field, error = refusal(partial(create, owner, new))
    assert (status, field) == (400, "owner") and owner in error


def test_a_teacher_uses_their_own_problems_and_classes(seeded: TempDb):
    """Another teacher's private problem is answered like one that does not exist, so nobody learns of it here."""
    other = make_user("faculty")
    [mine], [theirs], [shared] = problems(), problems(owner=other), problems(owner=other, visibility="bank")
    for new in (exam(problems=((mine, 1), (theirs, 1))), exam(problems=((mine, 1), (987654, 1))),
                exam(problems=((mine, 1), (shared, 1))), practice(problems=((mine, 1), (theirs, 1)))):
        named = new.problems[1][0]
        assert refusal(partial(create, TEACHER, new)) == (400, "problems", f"has no problem {named} of yours")
    my_class, their_class = school_class(), school_class(other)
    for named in (their_class, 987654):
        assert refusal(partial(create, TEACHER, exam(classes=(my_class, named)))) == (
            400, "classes", f"has no class {named} of yours")
    made = create(TEACHER, practice(problems=((shared, 1), (mine, 1))))  # the bank is everybody's to practise
    assert rows("SELECT count(*) FROM evaluation_problems WHERE lab_session_id = %s", made) == [(2,)]


def test_an_exams_problems_are_secret_until_its_cases_are_out(seeded: TempDb):
    """EV003 in a teacher's words: a 409 that names the problem, and nothing is written."""
    [public], [practised], [hidden] = problems(visibility="bank"), problems(), problems()
    create(TEACHER, practice(problems=((practised, 1),)))
    create(TEACHER, exam(problems=((hidden, 1),)))
    before = rows("SELECT count(*) FROM lab_sessions")
    for new in (exam(problems=((public, 1),)), exam(problems=((practised, 1),)), practice(problems=((hidden, 1),))):
        status, field, error = refusal(partial(create, TEACHER, new))
        assert (status, field) == (409, "problems") and f"problem {new.problems[0][0]} " in error
    assert rows("SELECT count(*) FROM lab_sessions") == before


def may_sit(lab_session_id: int, kind: str, user_id: str) -> bool:
    """Whether the database lets user_id sit it (EV004), taken back at once."""
    try:
        with tx("E2") as t:
            t.execute("INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (%s, %s, %s)",
                      (lab_session_id, kind, user_id))
            raise psycopg.Rollback
    except psycopg.Rollback:
        return True
    except psycopg.Error as exc:
        assert exc.sqlstate == "EV004", exc
        return False


def enters(e2: E2Service, lab_session_id: int, kind: str, user_id: str) -> int | None:
    """The status with which join() or start() refuses user_id, None when it lets them in."""
    user = User(user_id, "student")
    try:
        if kind == "exam":
            e2.join(user, lab_session_id, login_of(user_id), "10.0.0.5")
        else:
            e2.start(user, lab_session_id)
    except ApiError as refused:
        return refused.status
    return None


@pytest.mark.parametrize(("make", "named", "open_to_all", "for_all"), [
    (exam, True, False, False), (exam, True, True, True), (exam, False, True, True),
    (practice, True, False, False), (practice, True, True, True), (practice, False, False, True),
    (practice, False, True, True)])
def test_an_evaluation_that_names_classes_is_for_them(seeded: TempDb, e2: E2Service, make: Any, named: bool, open_to_all: bool, for_all: bool):
    """R4: naming classes is enough. Only open_to_all lets everybody else in too."""
    listed, outsider = make_user(), make_user()
    classes = (school_class(TEACHER, listed),) if named else ()
    new = make(classes=classes, open_to_all=open_to_all)
    made = create(TEACHER, new)
    publish(made, TEACHER)
    assert may_sit(made, new.kind, listed) and may_sit(made, new.kind, outsider) == for_all
    assert enters(e2, made, new.kind, listed) is None
    assert enters(e2, made, new.kind, outsider) == (None if for_all else 403)
    assert rows("SELECT count(*) FROM evaluation_classes WHERE lab_session_id = %s", made) == [(int(named),)]


def test_an_exam_says_whom_it_is_for():
    """R4: without a class and without open_to_all, everybody would get in and nobody would have said so."""
    status, field, error = refusal(partial(create, TEACHER, exam(problems=((12, 100),), open_to_all=False)))
    assert (status, field) == (400, "classes") and "open_to_all" in error


# ---- publish() -----------------------------------------------------------------------------------------------------------

def events(lab_session_id: int) -> list[tuple[Any, ...]]:
    return rows("SELECT kind, actor_id, sitting_id FROM evaluation_events WHERE lab_session_id = %s ORDER BY event_id",
                lab_session_id)


def status_of(lab_session_id: int) -> str:
    return rows("SELECT status FROM lab_sessions WHERE lab_session_id = %s", lab_session_id)[0][0]


@pytest.mark.parametrize("by", [TEACHER, "fac001", ADMINISTRATOR])
def test_its_teacher_or_an_administrator_publishes_it_once(seeded: TempDb, json_log: Path, by: str):
    made = create(TEACHER, exam())
    assert not may_sit(made, "exam", STUDENT)
    publish(made, by)
    publish(made, by)
    assert status_of(made) == "published" and may_sit(made, "exam", STUDENT)
    assert events(made) == [("publish", by.upper(), None)]
    assert [line["lab_session_id"] for line in logged(json_log, "evaluation_published")] == [made]


def test_nobody_else_publishes_it(seeded: TempDb):
    made = create(TEACHER, exam())
    for who in (make_user("faculty"), STUDENT, "NOBODY"):
        assert refusal(partial(publish, made, who)) == (404, None, "not found")
    assert refusal(partial(publish, 987654, TEACHER)) == refusal(partial(publish, 2**70, TEACHER)) == (404, None, "not found")
    assert (status_of(made), events(made)) == ("draft", [])


@pytest.mark.parametrize(("what", "says"), [
    ("status = 'cancelled'", "cancelled"),
    ("opens_at = now() - interval '2 hours', closes_at = now() - interval '1 second'",
     "its end has passed, so nobody could sit it: make it again with another window"),
    ("roster_only = true", "a class")], ids=["cancelled", "over", "for its classes, without one"])
def test_an_evaluation_that_nobody_could_sit_is_not_published(seeded: TempDb, what: str, says: str):
    made = create(TEACHER, exam())
    with psycopg.connect(seeded.owner_url, autocommit=True) as conn:
        conn.execute(f"UPDATE lab_sessions SET {what} WHERE lab_session_id = %s".encode(), (made,))  # noqa: S608 (constants)
    before = status_of(made)
    status, _, error = refusal(partial(publish, made, TEACHER))
    assert status == 409 and says in error
    assert (status_of(made), events(made)) == (before, [])


# ---- two at once ----------------------------------------------------------------------------------------------------------

@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(2) as made:
        yield made


def test_two_who_publish_at_once_write_one_event(seeded: TempDb, pool: ThreadPoolExecutor, json_log: Path):
    new = practice()
    for turn in range(TIMES):
        made = create(TEACHER, new)
        assert together(pool, partial(publish, made, TEACHER), partial(publish, made, ADMINISTRATOR)) == [None, None], turn
        assert len(events(made)) == 1, turn
    assert logged(json_log, "tx_retry") == []
    assert_invariants()


@pytest.mark.parametrize("count", [1, 2])
def test_an_exam_made_while_its_problems_go_to_the_bank(seeded: TempDb, pool: ThreadPoolExecutor, json_log: Path,
                                                        count: int):
    """R2 (the reviewer's finding): publish_problems() held a problem's row FOR UPDATE and waited for the lock of EV003,
    while create()'s insert held that lock and needed the row for its foreign key (40P01). With two problems, an exam that
    lists them the other way round would take the two locks the other way round. One of the two wins, the other hears why,
    and no problem of an exam is ever in the bank."""
    start = Start(seeded, late_most=12)  # create() asks the database five things before it takes the first lock
    exams = 0
    for start.turn in range(TIMES):
        ids = problems(count)
        new = exam(problems=tuple((n, 10) for n in reversed(ids)))
        made, published = together(pool, partial(start.first, partial(create, TEACHER, new)),
                                   partial(start.other, partial(publish_problems, ids, TEACHER)))
        in_bank = rows("SELECT count(*) FROM problems WHERE problem_id = ANY(%s) AND visibility = 'bank'", ids)[0][0]
        if isinstance(made, int):
            exams += 1
            assert isinstance(published, psycopg.Error) and published.sqlstate == "EV003", (start.turn, published)
            assert in_bank == 0, start.turn
        else:
            assert isinstance(made, ApiError) and (made.status, made.field) == (409, "problems"), (start.turn, made)
            assert published is None and in_bank == count, (start.turn, published)
    start.close()
    print(f"\nthe exam came first in {exams} of {TIMES} turns")
    assert 0 < exams < TIMES
    assert logged(json_log, "tx_retry") == []
    assert_invariants()


def test_neither_runs_inside_a_transaction(seeded: TempDb):
    new = exam()
    for call in (partial(create, TEACHER, new), partial(publish, 7, TEACHER)):
        with pytest.raises(RuntimeError, match="open transaction"), tx("E2"):
            call()
