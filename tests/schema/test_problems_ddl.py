"""E2-7's part of the DDL draft (PRODUCT_SPEC section 16, D-191): problems' memory_limit_mib, difficulty and
visibility, and problem_tags, written by E1. Cases 21, 22, 30 to 34 and 113 of docs/drafts/p1_ddl_cases.sql, on the
seeded orch_test (problem 12 stands in for the draft's problems 1 and 3), with the edges of each CHECK."""
from typing import Any

import pytest
from psycopg import sql

from app.e2_scheduling.service import ACTIVE_JOBS

NEW_PROBLEM = "INSERT INTO problems (created_by, title, time_limit_ms) VALUES ('FAC001', 'P', 1000) RETURNING problem_id"


def test_a_new_problem_gets_256_mib_medium_and_private(owner_tx):
    """The defaults of section 16: a problem is private until it is published to the bank."""
    (problem_id,) = owner_tx.one(NEW_PROBLEM)
    assert owner_tx.one("SELECT memory_limit_mib, difficulty, visibility FROM problems WHERE problem_id = %s",
                        (problem_id,)) == (256, "medium", "private")


def test_the_seed_keeps_problem_12_private_easy_with_two_tags(owner_tx):
    assert owner_tx.one("SELECT memory_limit_mib, difficulty, visibility FROM problems WHERE problem_id = 12") == (
        256, "easy", "private")
    assert owner_tx.all("SELECT tag FROM problem_tags WHERE problem_id = 12 ORDER BY tag") == [("arrays",), ("math",)]


def test_the_seed_maxima_of_code_eval_and_code_run_are_300_s(owner_tx):
    """Section 12 (D-166): a Python Submit of problem 12 derives 48 s and a Python playground Run of 5 inputs 90 s."""
    assert owner_tx.all("SELECT type_code, max_time_limit_s FROM workload_types "
                        "WHERE type_code IN ('code_eval', 'code_run') ORDER BY 1") == [("code_eval", 300),
                                                                                       ("code_run", 300)]


@pytest.mark.parametrize(("memory", "sqlstate"), [(64, "23514"), (127, "23514"), (128, None), (2048, None),
                                                  (2049, "23514")])
def test_memory_limit_is_128_to_2048_mib(owner_tx, memory, sqlstate):
    """Case 30 and its edges: 128 so that a JVM starts."""
    update = "UPDATE problems SET memory_limit_mib = %s WHERE problem_id = 12"
    if sqlstate is None:
        owner_tx.run(update, (memory,))
    else:
        with owner_tx.refused(sqlstate, "problems_memory_limit_mib_check"):
            owner_tx.run(update, (memory,))


@pytest.mark.parametrize(("column", "value", "constraint"), [
    ("difficulty", "expert", "problems_difficulty_check"),   # case 31
    ("visibility", "public", "problems_visibility_check"),   # case 32
])
def test_difficulty_and_visibility_take_only_their_values(owner_tx, column, value, constraint):
    with owner_tx.refused("23514", constraint):
        owner_tx.run(sql.SQL("UPDATE problems SET {} = %s WHERE problem_id = 12").format(sql.Identifier(column)),
                     (value,))


@pytest.mark.parametrize(("tag", "sqlstate"), [
    ("Dynamic Programming", "23514"),  # case 33
    ("dp", None), ("two-pointers", None), ("x" * 24, None), ("x" * 25, "23514"), ("", "23514"), ("DP", "23514"),
])
def test_a_tag_is_1_to_24_lower_case_letters_digits_or_hyphens(owner_tx, tag, sqlstate):
    insert = "INSERT INTO problem_tags VALUES (12, %s)"
    if sqlstate is None:
        owner_tx.run(insert, (tag,))
    else:
        with owner_tx.refused(sqlstate, "problem_tags_tag_check"):
            owner_tx.run(insert, (tag,))


def test_a_tag_twice_is_refused(owner_tx):
    """Case 34."""
    with owner_tx.refused("23505", "problem_tags_pkey"):
        owner_tx.run("INSERT INTO problem_tags VALUES (12, 'dp'), (12, 'dp')")


def test_tags_go_with_their_problem(owner_tx):
    """E1 owns both tables, so the cascade writes no other engine's rows (section 16)."""
    (problem_id,) = owner_tx.one(NEW_PROBLEM)
    owner_tx.run("INSERT INTO problem_tags VALUES (%s, 'dp'), (%s, 'math')", (problem_id, problem_id))
    owner_tx.run("DELETE FROM problems WHERE problem_id = %s", (problem_id,))
    assert owner_tx.one("SELECT count(*) FROM problem_tags WHERE problem_id = %s", (problem_id,)) == (0,)


def test_e1_writes_tags_and_visibility_and_no_other_engine_does(app_tx):
    """Cases 21, 22 and 113. Problem 12 is the demo's exam's, so EV003 keeps it out of the bank (E2-8); case 22 is of a
    problem of no exam."""
    app_tx.role("e1_role")
    app_tx.run("INSERT INTO problem_tags VALUES (12, 'dp')")                        # case 21
    with app_tx.refused("EV003"):
        app_tx.run("UPDATE problems SET visibility = 'bank' WHERE problem_id = 12")
    (free,) = app_tx.one("INSERT INTO problems (created_by, title, time_limit_ms) VALUES ('FAC001', 'P', 1000) "
                         "RETURNING problem_id")
    app_tx.run("UPDATE problems SET visibility = 'bank' WHERE problem_id = %s", (free,))    # case 22
    app_tx.run("UPDATE problem_tags SET tag = 'sorting' WHERE problem_id = 12 AND tag = 'dp'")
    app_tx.run("DELETE FROM problem_tags WHERE problem_id = 12 AND tag = 'sorting'")
    for role in ("e2_role", "e3_role", "e4_role"):
        with app_tx.refused("42501"):                                               # case 113 and the others
            app_tx.role(role)
            app_tx.run("INSERT INTO problem_tags VALUES (12, 'dp')")
        with app_tx.refused("42501"):
            app_tx.role(role)
            app_tx.run("UPDATE problems SET visibility = 'bank' WHERE problem_id = 12")
    for role in ("e1_role", "e2_role", "e3_role", "e4_role"):
        app_tx.role(role)
        assert app_tx.one("SELECT count(*) FROM problem_tags WHERE problem_id = 12") == (2,)  # reads are open


def index_names(node: Any) -> set[str]:
    """Every "Index Name" in an EXPLAIN (FORMAT JSON) plan."""
    if isinstance(node, dict):
        found = {node["Index Name"]} if "Index Name" in node else set()
        return found.union(*(index_names(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(index_names(value) for value in node))
    return set()


def test_the_active_jobs_query_is_one_scan_of_jobs_active_user_idx(owner_tx):
    """Section 21's cost of a submit: one indexed query for the per-student limits (section 15). Planned with
    SET LOCAL enable_seqscan = off after ANALYZE jobs, in one transaction (the owner's Must 3): on a table this small
    the plan would otherwise depend on when autovacuum last analyzed it. Catches E2's state list drifting from the
    partial index's predicate, which leaves the index unusable, and the index renamed or dropped."""
    for _ in range(100):  # a student's history: ended jobs, which the partial index leaves out
        owner_tx.move(owner_tx.new_job(type_code="code_run"), "cancelled", actor="E2")
    owner_tx.new_job(type_code="code_run")
    owner_tx.run("ANALYZE jobs")
    owner_tx.run("SET LOCAL enable_seqscan = off")
    (plan,) = owner_tx.one("EXPLAIN (FORMAT JSON) " + ACTIVE_JOBS, ("01FE24BCS901", ["code_eval", "code_run"]))
    assert index_names(plan) == {"jobs_active_user_idx"}
