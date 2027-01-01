"""E2-8's tables (docs/plans/E2-8.md section 1; D-388, D-389): P-1's open cases of docs/drafts/p1_ddl_cases.sql under their
numbers (E2-7 took 21, 22, 30 to 34 and 113), then a good and a bad row for each difference from PRODUCT_SPEC section 16's
draft. As P-1 ran them: one database with the fixtures below, and a transaction for each case that is rolled back. All
statements of a case but its last must succeed; the last one succeeds, or fails with the SQLSTATE and, where the case names
one, the constraint."""
import secrets
from collections.abc import Iterator
from typing import Any, NamedTuple

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.helpers import invariant_queries

FIXTURES = """
INSERT INTO users (user_id, role, password_hash) VALUES
    ('S001', 'student', '$2b$x'), ('S002', 'student', '$2b$x'), ('S003', 'student', '$2b$x'),
    ('F001', 'faculty', '$2b$x'), ('F002', 'faculty', '$2b$x'), ('A001', 'administrator', '$2b$x');
INSERT INTO workload_types VALUES ('code_eval', 3, 300), ('code_run', 3, 300), ('python_ml', 3, 3600);
INSERT INTO problems (problem_id, created_by, title, time_limit_ms)
VALUES (1, 'F001', 'P1', 1000), (2, 'F001', 'P2', 1000), (3, 'F001', 'P3', 1000), (4, 'F001', 'P4', 1000);
INSERT INTO classes (faculty_id, name) VALUES ('F001', 'A'), ('F002', 'B');  -- class 1 and class 2
INSERT INTO class_members VALUES (1, 'S001');
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at, duration_s, roster_only) VALUES
    (10, 'F001', 'exam', 'Exam', now() - interval '1 hour', now() + interval '5 hours', NULL, true),
    (11, 'F001', 'practice', 'Practice', now() - interval '1 hour', now() + interval '3650 days', 3600, false),
    (12, 'F001', 'exam', 'Draft', now(), now() + interval '1 hour', NULL, false),
    (13, 'F001', 'exam', 'Later', now() + interval '1 day', now() + interval '1 day 2 hours', NULL, false),
    (15, 'F001', 'practice', 'Draft practice', now(), now() + interval '30 days', 600, false);
INSERT INTO evaluation_problems VALUES (11, 3, 1, 100);
INSERT INTO evaluation_problems VALUES (10, 1, 1, 100), (12, 1, 1, 100), (13, 2, 1, 100);
INSERT INTO evaluation_languages VALUES (10, 'c'), (10, 'py'), (11, 'c'), (12, 'c'), (13, 'c');
INSERT INTO evaluation_classes VALUES (10, 1);
UPDATE lab_sessions SET status = 'published' WHERE lab_session_id IN (10, 11, 13);
"""
WRITER = "SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true)"
END_S1 = "UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1"
REOPEN_S1 = "UPDATE sittings SET ended_at = NULL, end_reason = NULL WHERE sitting_id = :s1"
EXPIRE_S1 = ("UPDATE sittings SET started_at = now() - interval '2 hours', deadline = now() - interval '1 hour' "
             "WHERE sitting_id = :s1")
ONE_ID = "'00000000-0000-0000-0000-000000000001'"


def job(**changed: object) -> str:
    """A Submit of S001 for problem 1 in its sitting :s1 of evaluation 10, with the changed columns; None is NULL."""
    row = {"user_id": "'S001'", "type_code": "'code_eval'", "lab_session_id": 10, "problem_id": 1, "cpu_millicores": 1000,
           "ram_mib": 256, "time_limit_s": 48, "need_class": 1, "payload_path": "'p'", "language": "'c'",
           "sitting_id": ":s1"} | changed
    values = ["NULL" if value is None else str(value) for value in row.values()]
    return f"INSERT INTO jobs ({', '.join(row)}) VALUES ({', '.join(values)}) RETURNING job_id"  # noqa: S608


def bank(**changed: object) -> str:
    """A job of S002 for problem 3 outside any sitting."""
    return job(**({"user_id": "'S002'", "lab_session_id": None, "sitting_id": None, "problem_id": 3, "need_class": 3} | changed))


def event(kind: str, sitting: str = "NULL", actor: str = "'F001'", detail: str = "'{}'", request: str = "NULL",
          session: int = 10) -> str:
    return ("INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail, request_id) "  # noqa: S608
            f"VALUES ({session}, {sitting}, {actor}, '{kind}', {detail}, {request})")


def flags(detail: str, session: int = 10) -> str:
    return event("flags", ":s1", "'S001'", detail, session=session)


def sitting(session: int, kind: str, user: str, **more: str) -> str:
    row = {"lab_session_id": str(session), "kind": f"'{kind}'", "user_id": f"'{user}'"} | more
    return f"INSERT INTO sittings ({', '.join(row)}) VALUES ({', '.join(row.values())})"  # noqa: S608


def evaluation(session: int, kind: str = "'exam'", opens: str = "now()", closes: str = "now() + interval '1 hour'",
               **more: str) -> str:
    row = {"lab_session_id": str(session), "faculty_id": "'F001'", "kind": kind, "title": "'t'", "opens_at": opens,
           "closes_at": closes} | more
    return f"INSERT INTO lab_sessions ({', '.join(row)}) VALUES ({', '.join(row.values())})"  # noqa: S608


def change(session: int, what: str) -> str:
    return f"UPDATE lab_sessions SET {what} WHERE lab_session_id = {session}"  # noqa: S608


# An exam that is open now, for anybody, and that nobody sits: 19, with problem 4
OPEN_19 = (evaluation(19, opens="now() - interval '1 hour'"), "INSERT INTO evaluation_problems VALUES (19, 4, 1, 100)",
           "INSERT INTO evaluation_languages VALUES (19, 'c')", change(19, "status = 'published'"))
# One that closed 20 minutes ago: 18, with problem 4
OVER_18 = (evaluation(18, opens="now() - interval '2 hours'", closes="now() - interval '20 minutes'"),
           "INSERT INTO evaluation_problems VALUES (18, 4, 1, 100)")
TO_BANK_4 = "UPDATE problems SET visibility = 'bank' WHERE problem_id = 4"
RELEASE = "cases_released_at = now(), closes_at = least(closes_at, now())"


class Case(NamedTuple):
    name: str
    does: tuple[str, ...]
    expect: str = "ok"  # or "SQLSTATE", "SQLSTATE constraint", or two SQLSTATEs with "or" between them
    role: str = "owner"


def one(name: str, statement: str, expect: str = "ok", role: str = "owner") -> Case:
    return Case(name, (statement,), expect, role)


P1 = [
    one("1 a rejudge in the sitting", job(rejudge_of=":j1", need_class=3)),
    one("2 a bank job, no sitting", bank()),
    Case("3 join, publish and an end without an actor", (
        event("join", ":s1", "'S001'"), event("publish"), event("end", ":s1", "NULL", """'{"reason": "deadline"}'"""))),
    one("4 an announcement of 1,000 Kannada characters",
        event("announce", detail="jsonb_build_object('text', repeat(U&'\\0C95', 1000))")),
    Case("5 extend and flags", (event("extend", detail="""'{"seconds": 600}'"""),
                                flags("""'{"tab": 1, "blur": 0, "paste": 2}'"""))),
    Case("8 a practice sitting after the exam's ended", (END_S1, sitting(11, "practice", "S001"))),
    Case("9 reopened with time left", (END_S1, REOPEN_S1)),
    one("10 extended past 6 h once published", change(10, "closes_at = closes_at + interval '3 hours'")),
    one("11 a draft lab evaluation of exactly 6 hours", evaluation(20, closes="now() + interval '6 hours'")),
    one("12 a draft's problems change", "INSERT INTO evaluation_problems VALUES (12, 2, 2, 50)"),
    one("13 a draft deleted with its rows", "DELETE FROM lab_sessions WHERE lab_session_id = 12"),
    one("14 a draft published with a problem and a language", change(12, "status = 'published'")),
    one("15 a practice evaluation takes a problem of no lab evaluation", "INSERT INTO evaluation_problems VALUES (15, 3, 1, 50)"),
    one("16 a student without rows changes role", "UPDATE users SET role = 'faculty' WHERE user_id = 'S003'"),
    one("17 E2 writes a sitting", sitting(11, "practice", "S002"), role="e2_role"),
    one("18 E2 locks and moves an exam sitting",
        "UPDATE sittings SET locked_at = now(), bound_token_hash = NULL WHERE sitting_id = :s1", role="e2_role"),
    one("19 E2 changes a draft's problems", "INSERT INTO evaluation_problems VALUES (12, 2, 2, 50)", role="e2_role"),
    one("20 E2 writes an event", event("announce", detail="""'{"text": "hi"}'"""), role="e2_role"),
    one("23 a control with a request_id", event("extend", detail="""'{"seconds": 60}'""", request=ONE_ID)),
    Case("24 closed 20 min ago and not released: its cases stay hidden (changed, difference 4)",
         (*OVER_18, TO_BANK_4), "EV003"),
    Case("25 a flag count of 1000 and a negative extension", (
        flags("""'{"tab": 1000, "blur": 0, "paste": 0}'"""), event("extend", detail="""'{"seconds": -600}'"""))),
    one("26 E2 writes a control with a request_id", event("extend", detail="""'{"seconds": 60}'""", request=ONE_ID), role="e2_role"),
    Case("27 undo, a cancelled rejudge and the reserve", (
        event("undo_end_now"), event("rejudge_cancelled"), event("reserve_changed", actor="'A001'", detail="""'{"on": false}'"""))),
    Case("28 a request_id twice", (event("extend", detail="""'{"seconds": 60}'""", request=ONE_ID),
                                   event("extend", detail="""'{"seconds": 60}'""", request=ONE_ID)),
         "23505 evaluation_events_request_uk"),
    one("29 reserve_changed with a sitting", event("reserve_changed", ":s1", "'A001'"), "23514 evaluation_events_scope_ck"),
    one("35 a live lab evaluation's problem to the bank", "UPDATE problems SET visibility = 'bank' WHERE problem_id = 1", "EV003"),
    one("36 a later one's problem to the bank", "UPDATE problems SET visibility = 'bank' WHERE problem_id = 2", "EV003"),
    one("37 E1 publishes a hidden problem", "UPDATE problems SET visibility = 'bank' WHERE problem_id = 1", "EV003", "e1_role"),
    one("38 a live lab evaluation's problem into a practice one", "INSERT INTO evaluation_problems VALUES (15, 1, 1, 50)", "EV003"),
    Case("39 a bank problem into a lab evaluation", (TO_BANK_4, "INSERT INTO evaluation_problems VALUES (12, 4, 2, 50)"), "EV003"),
    one("40 a practice problem into a lab evaluation", "INSERT INTO evaluation_problems VALUES (12, 3, 2, 50)", "EV003"),
    Case("41 closed 5 min ago: its cases stay hidden", (
        evaluation(17, opens="now() - interval '2 hours'", closes="now() - interval '5 minutes'"),
        "INSERT INTO evaluation_problems VALUES (17, 4, 1, 100)", TO_BANK_4), "EV003"),
    Case("42 reopened after the release (changed: a release closes the window too)", (END_S1, change(10, RELEASE), REOPEN_S1), "EV004"),
    one("43 a negative flag count", flags("""'{"tab": -5, "blur": 0, "paste": 0}'"""), "23514 evaluation_events_detail_ck"),
    one("44 a flag count of 1e30", flags("""'{"tab": 1e30, "blur": 0, "paste": 0}'"""), "23514 evaluation_events_detail_ck"),
    one("45 a flag count of 1001", flags("""'{"tab": 1001, "blur": 0, "paste": 0}'"""), "23514 evaluation_events_detail_ck"),
    one("46 half a second more", event("extend", detail="""'{"seconds": 1.5}'"""), "23514 evaluation_events_detail_ck"),
    one("47 kind lab", evaluation(20, "'lab'"), "23514 lab_sessions_kind_ck"),
    one("48 practice without a duration", evaluation(20, "'practice'"), "23514 lab_sessions_duration_ck"),
    one("49 an exam with a duration", evaluation(20, duration_s="600"), "23514 lab_sessions_duration_ck"),
    one("50 a draft lab evaluation of 7 hours", evaluation(20, closes="now() + interval '7 hours'"), "EV005"),
    one("51 an exam without an end", evaluation(20, closes="'infinity'"), "EV005"),
    one("52 practice with an infinite window",
        evaluation(20, "'practice'", "'-infinity'", "'infinity'", duration_s="600"), "23514 lab_sessions_finite_ck"),
    one("53 an empty title", evaluation(20, title="''"), "23514 lab_sessions_title_check"),
    one("54 no title", evaluation(20, title="NULL"), "23502"),
    one("55 made published", evaluation(20, status="'published'"), "EV005"),
    Case("56 published without a problem", (
        evaluation(20), "INSERT INTO evaluation_languages VALUES (20, 'c')", change(20, "status = 'published'")), "EV005"),
    one("57 back to draft", change(10, "status = 'draft'"), "EV005"),
    one("58 scoring changed under sittings", change(10, "scoring = 'all_or_nothing'"), "EV005"),
    one("59 a draft stretched past 6 h", change(12, "closes_at = opens_at + interval '7 hours'"), "EV005"),
    one("60 the kind changed under sittings (changed: always refused)", change(10, "kind = 'practice', duration_s = 600"), "EV005"),
    one("61 an evaluation with sittings deleted", "DELETE FROM lab_sessions WHERE lab_session_id = 10", "23503 or EV001"),
    one("62 position 21", "INSERT INTO evaluation_problems VALUES (12, 2, 21, 50)", "23514 evaluation_problems_position_check"),
    one("63 points 0", "INSERT INTO evaluation_problems VALUES (12, 2, 2, 0)", "23514 evaluation_problems_points_check"),
    one("64 a position twice", "INSERT INTO evaluation_problems VALUES (12, 2, 1, 50)", "23505 evaluation_problems_position_uk"),
    one("65 language rust", "INSERT INTO evaluation_languages VALUES (12, 'rust')", "23514 evaluation_languages_language_check"),
    one("66 a problem added under sittings", "INSERT INTO evaluation_problems VALUES (10, 2, 2, 50)", "EV001"),
    one("67 a problem removed under sittings", "DELETE FROM evaluation_problems WHERE lab_session_id = 10", "EV001"),
    one("68 points changed under sittings", "UPDATE evaluation_problems SET points = 5 WHERE lab_session_id = 10", "EV001"),
    one("69 a language added under sittings", "INSERT INTO evaluation_languages VALUES (10, 'java')", "EV001"),
    one("70 a teacher in the class (changed: a class in place of the roster)", "INSERT INTO class_members VALUES (1, 'F002')", "EV002"),
    one("71 a teacher's sitting", sitting(11, "practice", "F002"), "EV002"),
    one("72 a sitting in a draft", sitting(12, "exam", "S002"), "EV004"),
    one("73 a sitting before the window", sitting(13, "exam", "S002"), "EV004"),
    one("74 a sitting of a student outside its classes (changed: a class in place of the roster)", sitting(10, "exam", "S002"), "EV004"),
    Case("75 a kind that is not the evaluation's", (END_S1, sitting(10, "practice", "S001")), "23503 sittings_evaluation_fk"),
    one("76 two open sittings", sitting(11, "practice", "S001"), "23505 sittings_one_open_uk"),
    Case("77 two exam sittings", (END_S1, sitting(10, "exam", "S001")), "23505 sittings_one_exam_uk"),
    one("78 a deadline before the start",
        "UPDATE sittings SET deadline = started_at - interval '1 hour' WHERE sitting_id = :s1", "23514 sittings_deadline_ck"),
    one("79 ended without a reason", sitting(11, "practice", "S002", ended_at="now()"), "23514 sittings_end_ck"),
    one("80 a practice sitting bound", sitting(11, "practice", "S002", bound_token_hash="repeat('a', 64)"),  # noqa: S106
        "23514 sittings_exam_only_ck"),
    one("81 a bad token hash", "UPDATE sittings SET bound_token_hash = 'xyz' WHERE sitting_id = :s1",
        "23514 sittings_bound_token_hash_check"),
    Case("82 a practice sitting locked", (
        sitting(11, "practice", "S002"), "UPDATE sittings SET locked_at = now() WHERE user_id = 'S002'"), "23514 sittings_exam_only_ck"),
    one("83 an exam sitting replaced",
        "UPDATE sittings SET ended_at = now(), end_reason = 'replaced' WHERE sitting_id = :s1", "23514 sittings_replaced_ck"),
    one("84 ended after the deadline",
        "UPDATE sittings SET ended_at = deadline + interval '1 hour', end_reason = 'student' WHERE sitting_id = :s1",
        "23514 sittings_end_ck"),
    Case("85 reopened with no time left", (
        END_S1, "UPDATE sittings SET ended_at = NULL, end_reason = NULL, deadline = clock_timestamp() WHERE sitting_id = :s1"), "EV004"),
    Case("86 a student with a sitting promoted", (
        "DELETE FROM class_members WHERE user_id = 'S001'", "UPDATE users SET role = 'faculty' WHERE user_id = 'S001'"), "EV002"),
    Case("87 E4 promotes a student with a sitting", (
        "DELETE FROM class_members WHERE user_id = 'S001'", "UPDATE users SET role = 'faculty' WHERE user_id = 'S001'"),
        "EV002", "e4_role"),
    one("88 an event changed", "UPDATE evaluation_events SET kind = 'end'", "AO001"),
    one("89 an event deleted", "DELETE FROM evaluation_events", "AO001"),
    one("90 a join without a sitting", event("join", actor="'S001'"), "23514 evaluation_events_scope_ck"),
    one("91 a publishing with a sitting", event("publish", ":s1"), "23514 evaluation_events_scope_ck"),
    one("92 a join without an actor", event("join", ":s1", "NULL"), "23514 evaluation_events_actor_ck"),
    one("93 a detail over 8 KiB", event("announce", detail="jsonb_build_object('text', repeat('a', 9000))"),
        "23514 evaluation_events_detail_ck"),
    one("94 a detail that is an array", event("publish", detail="'[1, 2]'"), "23514 evaluation_events_detail_ck"),
    one("95 extend without seconds", event("extend"), "23514 evaluation_events_detail_ck"),
    one("96 announce without a text", event("announce"), "23514 evaluation_events_detail_ck"),
    one("97 a flag count that is a text", flags("""'{"tab": "1", "blur": 0, "paste": 0}'"""), "23514 evaluation_events_detail_ck"),
    one("98 a flag count missing", flags("""'{"tab": 1, "blur": 0}'"""), "23514 evaluation_events_detail_ck"),
    one("99 a sitting of another evaluation", flags("""'{"tab": 0, "blur": 0, "paste": 0}'""", session=11),
        "23503 evaluation_events_sitting_fk"),
    one("100 an unknown kind", event("chat"), "23514 evaluation_events_kind_check"),
    one("101 a sitting without its session", job(lab_session_id=None), "23514 jobs_sitting_session_ck"),
    one("102 a session without a sitting", job(sitting_id=None), "23514 jobs_sitting_session_ck"),
    one("103 another user's sitting", job(user_id="'S002'"), "23503 jobs_sitting_fk"),
    one("104 a problem outside the evaluation", job(problem_id=3), "23503 jobs_evaluation_problem_fk"),
    one("105 python_ml in a sitting", job(type_code="'python_ml'", language="'py'"), "23514 jobs_sitting_type_ck"),
    one("106 a Run without a problem in a sitting", job(type_code="'code_run'", problem_id=None), "23514 jobs_sitting_type_ck"),
    one("107 a rejudge as a code_run", job(type_code="'code_run'", lab_session_id=None, sitting_id=None, problem_id=None,
                                            rejudge_of=":j1"), "EV006"),
    one("108 a rejudge of itself", job(lab_session_id=None, sitting_id=None, problem_id=2, job_id=9999, rejudge_of=9999), "EV006"),
    one("109 a rejudge with another payload", job(payload_path="'q'", rejudge_of=":j1"), "EV006"),
    Case("110 a rejudge of a rejudge", (job(rejudge_of=":j1", job_id=5000), job(rejudge_of=5000)), "EV006"),
    one("111 a rejudge outside a sitting", bank(rejudge_of=":j2"), "EV006"),
    one("112 E4 writes a sitting", sitting(11, "practice", "S002"), "42501", "e4_role"),
    one("114 E2 changes an event", "UPDATE evaluation_events SET kind = 'end'", "42501", "e2_role"),
    one("115 E2 backdates an event", "INSERT INTO evaluation_events (lab_session_id, actor_id, kind, at) "
                                     "VALUES (10, 'F001', 'publish', now() - interval '1 day')", "42501", "e2_role"),
    one("116 E3 writes an event", event("announce", detail="""'{"text": "x"}'"""), "42501", "e3_role"),
    one("117 E2 deletes a sitting", "DELETE FROM sittings", "42501", "e2_role"),
    one("118 E2 gives a sitting to another user", "UPDATE sittings SET user_id = 'S002' WHERE sitting_id = :s1", "42501", "e2_role"),
    one("119 E2 backdates a sitting's start", sitting(11, "practice", "S002", started_at="now() - interval '1 day'"),
        "42501", "e2_role"),
]

# The ten differences from the draft (docs/plans/E2-8.md section 1); 7 and 9 have tests of their own below and in
# tests/e2/test_evaluations.py, 8 and 10 change no row that is taken or refused
CLASSES = [
    one("a class is added while a student writes", "INSERT INTO evaluation_classes VALUES (10, 2)", role="e2_role"),
    one("no class is taken away under sittings", "DELETE FROM evaluation_classes WHERE lab_session_id = 10", "EV001"),
    one("no class is swapped for another under sittings",
        "UPDATE evaluation_classes SET class_id = 2 WHERE lab_session_id = 10", "EV001"),
    Case("a draft's class may go", ("INSERT INTO evaluation_classes VALUES (12, 1)",
                                    "DELETE FROM evaluation_classes WHERE lab_session_id = 12"), role="e2_role"),
    Case("a student who came into the class a moment ago", (
        "INSERT INTO class_members VALUES (1, 'S002')", sitting(10, "exam", "S002"))),
    Case("a student who was taken out of the class", (
        "INSERT INTO class_members VALUES (1, 'S002')", "DELETE FROM class_members WHERE user_id = 'S002'",
        sitting(10, "exam", "S002")), "EV004"),
    Case("a student of a class the evaluation does not name", (
        "INSERT INTO class_members VALUES (2, 'S002')", sitting(10, "exam", "S002")), "EV004"),
    Case("a student of the second class it names", (
        "INSERT INTO class_members VALUES (2, 'S002')", "INSERT INTO evaluation_classes VALUES (10, 2)",
        sitting(10, "exam", "S002"))),
    Case("open to all: a student of no class", (*OPEN_19, sitting(19, "exam", "S002"))),
    Case("published for its classes without one", (
        change(12, "roster_only = true"), change(12, "status = 'published'")), "EV005"),
    Case("published for its classes with one", (
        change(12, "roster_only = true"), "INSERT INTO evaluation_classes VALUES (12, 1)", change(12, "status = 'published'"))),
    one("a class named twice", "INSERT INTO evaluation_classes VALUES (10, 1)", "23505 evaluation_classes_pkey"),
    one("a class with an evaluation deleted", "DELETE FROM classes WHERE class_id = 1", "23503 evaluation_classes_class_id_fkey"),
    one("a class nobody knows", "INSERT INTO evaluation_classes VALUES (12, 99)", "23503 evaluation_classes_class_id_fkey"),
    one("E4 names a class for an evaluation", "INSERT INTO evaluation_classes VALUES (12, 1)", "42501", "e4_role"),
]
CANCEL_12 = change(12, "status = 'cancelled'")
STATUS = [
    one("draft stays draft", change(12, "status = 'draft'")),
    one("draft to cancelled", CANCEL_12),
    one("published stays published", change(13, "status = 'published'")),
    one("published to cancelled", change(13, "status = 'cancelled'")),
    Case("cancelled to draft", (CANCEL_12, change(12, "status = 'draft'")), "EV005"),
    Case("cancelled to published", (CANCEL_12, change(12, "status = 'published'")), "EV005"),
    one("made cancelled", evaluation(20, status="'cancelled'"), "EV005"),
    one("a status nobody knows", change(12, "status = 'open'"), "EV005"),
    one("cancelled under a sitting", change(10, "status = 'cancelled'"), "EV005"),
    Case("cancelled under a sitting that ended", (END_S1, change(10, "status = 'cancelled'")), "EV005"),
    Case("published without a language", (
        evaluation(20), "INSERT INTO evaluation_problems VALUES (20, 4, 1, 100)", change(20, "status = 'published'")), "EV005"),
    one("moved to another day", change(13, "opens_at = opens_at + interval '1 day', closes_at = closes_at + interval '1 day'")),
    one("moved under a sitting", change(10, "opens_at = opens_at - interval '1 minute'"), "EV005"),
    one("moved to a window over 6 h",
        change(13, "opens_at = opens_at + interval '1 day', closes_at = closes_at + interval '1 day 4 hours 1 second'"), "EV005"),
    Case("a sitting in a cancelled evaluation", (*OPEN_19, change(19, "status = 'cancelled'"), sitting(19, "exam", "S002")), "EV004"),
    Case("a cancelled exam frees its problem for the bank", (
        change(13, "status = 'cancelled'"), "UPDATE problems SET visibility = 'bank' WHERE problem_id = 2")),
    Case("a cancelled exam frees its problem for a practice evaluation", (
        change(13, "status = 'cancelled'"), "INSERT INTO evaluation_problems VALUES (15, 2, 1, 50)")),
    Case("a cancelled practice evaluation frees its problem for an exam", (
        change(11, "status = 'cancelled'"), "INSERT INTO evaluation_problems VALUES (12, 3, 2, 50)")),
]
DOWN = [
    one("an outage has both ends", change(10, "down_from = now() - interval '1 hour', down_to = now()"), role="e2_role"),
    one("an outage without its end", change(10, "down_from = now()"), "23514 lab_sessions_down_ck"),
    one("an outage without its start", change(10, "down_to = now()"), "23514 lab_sessions_down_ck"),
    one("an outage of no length", change(10, "down_from = now(), down_to = now()"), "23514 lab_sessions_down_ck"),
    one("the server writes that it was gone, without an actor", event("server_down", actor="NULL")),
    one("the sweep releases the cases, without an actor", event("cases_released", actor="NULL")),
    one("a teacher gives the time back", event("give_time_back", request=ONE_ID), role="e2_role"),
    one("nobody gives the time back", event("give_time_back", actor="NULL"), "23514 evaluation_events_actor_ck"),
    Case("a teacher moves and cancels", (event("reschedule"), event("cancel"))),
    *(one(f"{kind} concerns the whole evaluation", event(kind, ":s1"), "23514 evaluation_events_scope_ck")
      for kind in ("reschedule", "cancel", "server_down", "give_time_back")),
]
CASES_OUT = [
    Case("a released exam's problem goes to the bank", (*OVER_18, change(18, "cases_released_at = now()"), TO_BANK_4)),
    Case("and into a practice evaluation", (
        *OVER_18, change(18, "cases_released_at = now()"), "INSERT INTO evaluation_problems VALUES (15, 4, 1, 50)")),
    Case("a problem that two exams share waits for both", (
        *OVER_18, evaluation(20), "INSERT INTO evaluation_problems VALUES (20, 4, 1, 100)", change(18, "cases_released_at = now()"),
        TO_BANK_4), "EV003"),
    Case("released again", (*OVER_18, change(18, "cases_released_at = now()"),
                            change(18, "cases_released_at = now() + interval '1 second'")), "EV005"),
    Case("a release taken back", (*OVER_18, change(18, "cases_released_at = now()"), change(18, "cases_released_at = NULL")), "EV005"),
    Case("a later end once the cases are out", (
        *OVER_18, change(18, "cases_released_at = now()"), change(18, "closes_at = now() + interval '1 hour'")), "EV005"),
    Case("released while the window is open", (*OPEN_19, change(19, "cases_released_at = now()")), "EV005"),
    Case("released with the window closed by it", (*OPEN_19, change(19, RELEASE))),
    one("released while a student writes", change(10, RELEASE), "EV005"),
    Case("released once the student ended", (END_S1, change(10, RELEASE))),
    Case("released once the time ran out, before the sweep came", (EXPIRE_S1, change(10, RELEASE))),
    Case("then no later deadline opens that sitting again", (
        EXPIRE_S1, change(10, RELEASE), "UPDATE sittings SET deadline = now() + interval '1 hour' WHERE sitting_id = :s1"), "EV004"),
    Case("without a release a later deadline does", (
        EXPIRE_S1, "UPDATE sittings SET deadline = now() + interval '1 hour' WHERE sitting_id = :s1")),
    Case("a later deadline that has passed too", (
        EXPIRE_S1, "UPDATE sittings SET deadline = now() - interval '1 minute' WHERE sitting_id = :s1"), "EV004"),
    one("made with its cases out", evaluation(20, cases_released_at="now()"), "EV005"),
    one("a draft's kind changed", change(12, "kind = 'practice', duration_s = 600"), "EV005"),
]
LANGUAGES = [
    one("the evaluation's second language", job(language="'py'")),
    one("a language it does not have", job(language="'cpp'"), "23503 jobs_evaluation_language_fk"),
    one("a Run in a language it does not have", job(type_code="'code_run'", language="'java'"), "23503 jobs_evaluation_language_fk"),
    one("any language outside a sitting", bank(language="'java'")),
    one("a rejudge in another language", job(language="'py'", rejudge_of=":j1"), "EV006"),
]
CASES = [*P1, *CLASSES, *STATUS, *DOWN, *CASES_OUT, *LANGUAGES]


class Rows(NamedTuple):
    url: str
    ids: dict[str, str]  # :s1, :j1 and :j2 of P-1's setup


@pytest.fixture(scope="module")
def rows(admin_url: str, template: str) -> Iterator[Rows]:
    """P-1's fixtures and setup, committed once: S001 sits exam 10 and has a Submit in it (:j1), S002 one in the bank (:j2)."""
    name = f"t_{secrets.token_hex(6)}"
    url = make_conninfo(admin_url, dbname=name)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))
        try:
            with psycopg.connect(url) as conn:
                conn.execute(FIXTURES)
                conn.commit()
                ids = {":s1": _id(conn, sitting(10, "exam", "S001") + " RETURNING sitting_id", {})}
                conn.execute(WRITER)
                ids[":j1"] = _id(conn, job(), ids)
                ids[":j2"] = _id(conn, bank(), ids)
                conn.execute(_with(event("join", ":s1", "'S001'"), ids))
            yield Rows(url, ids)
        finally:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _with(statement: str, ids: dict[str, str]) -> bytes:
    for token, value in ids.items():
        statement = statement.replace(token, value)
    return statement.encode()


def _id(conn: psycopg.Connection[Any], statement: str, ids: dict[str, str]) -> str:
    row = conn.execute(_with(statement, ids)).fetchone()
    assert row is not None
    return str(row[0])


@pytest.fixture
def conn(rows: Rows) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(rows.url) as one_case:
        yield one_case
        one_case.rollback()


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_a_row_is_taken_or_refused(conn: psycopg.Connection[Any], rows: Rows, case: Case):
    conn.execute(WRITER)
    if case.role != "owner":
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(case.role)))
    for statement in case.does[:-1]:
        conn.execute(_with(statement, rows.ids))
    if case.expect == "ok":
        conn.execute(_with(case.does[-1], rows.ids))
        return
    with pytest.raises(psycopg.Error) as refused:
        conn.execute(_with(case.does[-1], rows.ids))
    error = refused.value
    states, _, constraint = case.expect.partition(" ") if " or " not in case.expect else (case.expect, "", "")
    assert error.sqlstate in states.split(" or "), f"expected {case.expect}: {error}"
    if constraint:
        assert error.diag.constraint_name == constraint, f"expected {case.expect}: {error}"


def test_every_open_case_of_p1_is_here():
    """P-1's 119 cases without the eight that E2-7 took; 6 and 7 are the next test."""
    taken = {21, 22, 30, 31, 32, 33, 34, 113}
    numbers = [int(case.name.split()[0]) for case in P1]
    assert sorted([*numbers, 6, 7]) == sorted(set(range(1, 120)) - taken) and len(numbers) + 2 == 111


def test_the_database_sets_the_deadline(conn: psycopg.Connection[Any], rows: Rows):
    """P-1's cases 6 and 7: an exam's is its end, a practice sitting's its start plus the duration, whatever the row says."""
    assert conn.execute("SELECT s.deadline = l.closes_at FROM sittings s JOIN lab_sessions l USING (lab_session_id) "
                        "WHERE s.sitting_id = %s", (int(rows.ids[":s1"]),)).fetchone() == (True,)
    conn.execute(sitting(11, "practice", "S002", deadline="now() + interval '1 year'").encode())
    assert conn.execute("SELECT extract(epoch FROM deadline - started_at)::integer FROM sittings "
                        "WHERE user_id = 'S002'").fetchone() == (3600,)


def test_the_database_notes_when_an_evaluation_was_published_or_moved(conn: psycopg.Connection[Any]):
    """served_until (difference 3): from here on the server was up. An outage is counted from it, so an old value would turn
    the days between the publishing and a move into one; any other change leaves it alone."""
    served = "SELECT served_until FROM lab_sessions WHERE lab_session_id = 12"
    fresh = "SELECT clock_timestamp() - served_until < interval '1 minute' FROM lab_sessions WHERE lab_session_id = 12"
    assert conn.execute(served).fetchone() == (None,)
    conn.execute(change(12, "status = 'published'").encode())
    assert conn.execute(fresh).fetchone() == (True,)
    conn.execute(change(12, "served_until = now() - interval '2 days'").encode())
    conn.execute(change(12, "title = 'Another'").encode())
    assert conn.execute(fresh).fetchone() == (False,)
    conn.execute(change(12, "opens_at = opens_at + interval '1 minute'").encode())
    assert conn.execute(fresh).fetchone() == (True,)


def test_a_student_who_writes_beside_shown_cases_breaks_an_invariant(conn: psycopg.Connection[Any], rows: Rows):
    """db/invariants.sql's ninth check. EV004 and EV005 keep such a row out, so the test turns the triggers off; a
    sitting whose time ran out may stay open beside the cases until the sweep comes."""
    invariants = invariant_queries()["invariants"]
    assert conn.execute(invariants).fetchall() == []
    conn.execute("SET LOCAL session_replication_role = replica")
    conn.execute(change(10, "cases_released_at = now()").encode())
    assert conn.execute(invariants).fetchall() == [("open_sitting_cases_out", rows.ids[":s1"], "10")]
    conn.execute(_with(EXPIRE_S1, rows.ids))
    assert conn.execute(invariants).fetchall() == []


def test_a_change_of_the_problems_holds_up_no_submit(rows: Rows):
    """Difference 7: a Submit's row names the evaluation, whose row its foreign key then locks FOR KEY SHARE. EV001 and
    every control lock it FOR NO KEY UPDATE, which lets that through; with FOR UPDATE each would wait for the other."""
    with psycopg.connect(rows.url) as teacher, psycopg.connect(rows.url) as student:
        teacher.execute("INSERT INTO evaluation_problems VALUES (12, 2, 2, 50)")
        student.execute("SET LOCAL lock_timeout = '2s'")
        student.execute("SELECT 1 FROM lab_sessions WHERE lab_session_id = 12 FOR KEY SHARE")
        student.execute("SET LOCAL lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):  # and yet a join waits for the change to end
            student.execute("SELECT 1 FROM lab_sessions WHERE lab_session_id = 12 FOR SHARE")
        teacher.rollback()
        student.rollback()
