"""The REST core's reads (plan 10.2, PRODUCT_SPEC sections 6, 7 and 17; slice E4-3): jobs, a job's detail, the Run
result (D-150, D-214, D-215), problem statement and samples, resources, the queue, and the admin routes."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from app.common.clock import FakeClock
from app.common.db import tx
from app.common.errors import ApiError
from app.common.types import AdmissionState, QueueEntry, Vector
from app.e4_monitoring import api
from tests.e4.support import (STORED_VECTOR, bearer, give_name, make_account, make_bank, session_for, store_attempt, store_job, until,
                              write_tree)
from tests.helpers import advance, link_folder, logged, make_job, make_problem

RESULT = {"compiled": True, "compile_output": "", "memory_limit_mib": 512,
          "runs": [{"k": 1, "sample": None, "verdict": None, "exit_code": 0, "time_ms": 12, "peak_ram_mib": 9,
                    "timed_out": False, "stdout": "6\n", "stdout_truncated": False, "stderr": "",
                    "stderr_truncated": False}]}


def _user(role: str = "student") -> tuple[str, str]:
    user_id, _ = make_account(role)
    return user_id, session_for(user_id)


def test_my_jobs_come_newest_first_fifty_a_page(client):
    """Catches an unbounded list, a wrong order, a cursor that repeats or skips, and another user's job listed."""
    me, other = _user(), _user()
    mine = [store_job(me[0]) for _ in range(api.JOBS_PAGE + 5)]
    theirs = store_job(other[0])
    advance(mine[-1], "completed", STORED_VECTOR)  # only a job that ran has a verdict (C-3)
    store_attempt(mine[-1], verdict="Ran 1")
    first = client.get("/api/jobs", headers=bearer(me[1])).json()
    assert [j["job_id"] for j in first] == sorted(mine, reverse=True)[:api.JOBS_PAGE]
    assert first[0]["verdict"] == "Ran 1" and first[0]["user_id"] == me[0] and first[1]["verdict"] is None
    rest = client.get(f"/api/jobs?before={first[-1]['job_id']}", headers=bearer(me[1])).json()
    assert [j["job_id"] for j in rest] == sorted(mine, reverse=True)[api.JOBS_PAGE:]
    staff = _user("faculty")
    every = client.get("/api/jobs?owner=all", headers=bearer(staff[1])).json()
    assert every[0]["job_id"] == theirs and len(every) == api.JOBS_PAGE


def test_a_job_shows_its_history_attempts_cases_and_compile_log(client, data_dir):
    """Catches a detail without its history, a case verdict on the wrong attempt, and a compile log read whole."""
    me = _user()
    problem = make_problem(cases=3)
    job = store_job(me[0], type_code="code_eval", problem_id=problem, state="completed")
    store_attempt(job, verdict="Wrong Answer 1/3", cases=[(1, "AC", 41), (2, "WA", 40), (3, "TLE", 2000)])
    write_tree(data_dir / "runs" / str(job) / "a1", {"compile.txt": b"w" * (api.COMPILE_LOG_MAX + 100)})
    detail = client.get(f"/api/jobs/{job}", headers=bearer(me[1])).json()
    assert detail["job_id"] == job and detail["state"] == "completed" and detail["verdict"] == "Wrong Answer 1/3"
    assert [h["to"] for h in detail["history"]] == ["queued", "admitted", "allocated", "running", "completed"]
    assert detail["history"][0]["from"] is None and detail["history"][0]["actor"] == "E2"
    [attempt] = detail["attempts"]
    assert [(c["case_no"], c["verdict"], c["time_ms"]) for c in attempt["cases"]] == [
        (1, "AC", 41), (2, "WA", 40), (3, "TLE", 2000)]
    assert len(detail["compile_log"]) == api.COMPILE_LOG_MAX and detail["compile_log_truncated"] is True


def test_a_compile_log_is_not_read_before_its_attempt_started(client, data_dir):
    """Catches another database's compiler output shown (code review of E4-3): before started_at is set the attempt's
    folder may be an older database's job of the same id (D-150), as the Run result's rule says."""
    me = _user()
    problem = make_problem(cases=1)
    job = store_job(me[0], type_code="code_eval", problem_id=problem, state="running")
    store_attempt(job, started=False, ended=False)
    write_tree(data_dir / "runs" / str(job) / "a1", {"compile.txt": b"an older database's output"})
    detail = client.get(f"/api/jobs/{job}", headers=bearer(me[1])).json()
    assert detail["compile_log"] == "" and detail["compile_log_truncated"] is False


def test_one_caller_refreshes_the_queue_while_the_others_get_the_last_view(db):
    """Catches the shared view's race (code review of E4-3): ten callers at once on a stale view (a Barrier, 100
    times) make exactly one queue_view() call, and the other nine answer at once with the last view."""
    gate = threading.Event()
    calls: list[int] = []

    def blocking() -> list[QueueEntry]:
        calls.append(1)
        gate.wait(10)
        return []

    db.stubs.e2.queue_view = blocking  # the instance's attribute stands in for the stub's method
    with ThreadPoolExecutor(max_workers=10) as pool:
        for _ in range(100):
            clock = FakeClock(0.0)
            view = api.QueueView(clock)
            gate.set()
            view.get()  # a first view
            gate.clear()
            calls.clear()
            clock.advance(api.QUEUE_EVERY_S)
            barrier = threading.Barrier(10)

            def get(view: api.QueueView = view, barrier: threading.Barrier = barrier) -> list[api.Waiting]:
                barrier.wait(10)
                return view.get()

            futures = [pool.submit(get) for _ in range(10)]
            until(lambda futures=futures: sum(f.done() for f in futures) == 9)
            assert len(calls) == 1
            gate.set()
            assert [f.result(10) for f in futures] == [[]] * 10 and len(calls) == 1


def test_a_compile_log_behind_a_link_is_not_read(client, data_dir, tmp_path):
    """Catches a run folder replaced by a link (a junction on Windows) whose target the API would serve."""
    me = _user()
    problem = make_problem(cases=1)
    job = store_job(me[0], type_code="code_eval", problem_id=problem, state="completed")
    store_attempt(job, verdict="Compilation Error")
    elsewhere = tmp_path / "elsewhere"
    write_tree(elsewhere / "a1", {"compile.txt": b"a secret of another folder"})
    link_folder(data_dir / "runs" / str(job), elsewhere)
    detail = client.get(f"/api/jobs/{job}", headers=bearer(me[1])).json()
    assert detail["compile_log"] == "" and detail["compile_log_truncated"] is False


def test_the_run_result_is_served_only_once_its_attempt_has_started(client, data_dir):
    """Catches a result served before started_at (the folder may be an older database's, D-150), a Submit's
    'result', and a result read through a link."""
    me = _user()
    run = store_job(me[0], type_code="code_run", state="running")
    store_attempt(run, started=False, ended=False)
    folder = data_dir / "runs" / str(run) / "a1"
    write_tree(folder, {"result.json": json.dumps(RESULT).encode()})
    early = client.get(f"/api/jobs/{run}/run", headers=bearer(me[1]))
    assert early.status_code == 404 and early.json() == {"error": api.NO_RESULT_YET}
    submit = store_job(me[0], type_code="code_eval", problem_id=make_problem(cases=1))
    assert client.get(f"/api/jobs/{submit}/run", headers=bearer(me[1])).json() == {"error": api.NO_RUN_RESULT}
    ended = store_job(me[0], type_code="code_run", state="completed")
    store_attempt(ended, verdict="Ran 1")
    write_tree(data_dir / "runs" / str(ended) / "a1", {"result.json": json.dumps(RESULT).encode()})
    served = client.get(f"/api/jobs/{ended}/run", headers=bearer(me[1]))
    assert served.status_code == 200 and served.json() == RESULT
    assert served.headers["content-type"].startswith("application/json")


def test_a_result_no_longer_kept_is_404_and_never_a_500(client, data_dir, tmp_path):
    """Catches a 500 for a result the bound of D-215 removed, and a running Run's missing result called gone."""
    me = _user()
    gone = store_job(me[0], type_code="code_run", state="completed")
    store_attempt(gone, verdict="Ran 1")
    reply = client.get(f"/api/jobs/{gone}/run", headers=bearer(me[1]))
    assert reply.status_code == 404 and reply.json() == {"error": api.NO_LONGER_KEPT}
    running = store_job(me[0], type_code="code_run", state="running")
    store_attempt(running, ended=False)
    assert client.get(f"/api/jobs/{running}/run", headers=bearer(me[1])).json() == {"error": api.NO_RESULT_YET}
    linked = store_job(me[0], type_code="code_run", state="completed")
    store_attempt(linked, verdict="Ran 1")
    write_tree(tmp_path / "other" / "a1", {"result.json": json.dumps(RESULT).encode()})
    link_folder(data_dir / "runs" / str(linked), tmp_path / "other")
    assert client.get(f"/api/jobs/{linked}/run", headers=bearer(me[1])).json() == {"error": api.NO_LONGER_KEPT}


def test_a_bank_problem_shows_its_statement_samples_limits_and_tags(client, data_dir, db):
    """Catches a private problem shown to a student, a statement or a sample read whole, and samples beyond five."""
    me = _user()
    problem = make_problem(cases=2)
    make_bank(problem, tags=("arrays", "math"))
    write_tree(data_dir / "problems" / str(problem), {
        "statement.md": b"# Sum\n" + b"s" * api.STATEMENT_MAX,
        "samples/1.in": b"2\n1 2\n", "samples/1.out": b"3\n",
        "samples/2.in": b"x" * (api.SAMPLE_MAX + 5), "samples/2.out": b"y\n",
        "samples/3.in": b"only the input\n",
        "samples/6.in": b"1\n", "samples/6.out": b"1\n"})
    shown = client.get(f"/api/problems/{problem}", headers=bearer(me[1])).json()
    assert shown["problem_id"] == problem and shown["time_limit_ms"] == 1000 and shown["memory_limit_mib"] == 256
    assert shown["tags"] == ["arrays", "math"] and shown["difficulty"] == "medium"
    assert len(shown["statement"]) == api.STATEMENT_MAX and shown["statement_truncated"] is True
    assert [s["n"] for s in shown["samples"]] == [1, 2]
    assert shown["samples"][0] == {"n": 1, "input": "2\n1 2\n", "input_truncated": False, "output": "3\n",
                                   "output_truncated": False}
    assert len(shown["samples"][1]["input"]) == api.SAMPLE_MAX and shown["samples"][1]["input_truncated"] is True


def test_a_private_problem_is_404_for_a_student_and_shown_to_staff(client):
    """Catches section 19's privacy rule: a private problem is not served outside its sitting (none exist before
    E2-8), answered as an unknown id is."""
    problem = make_problem()
    student, staff = _user(), _user("faculty")
    hidden = client.get(f"/api/problems/{problem}", headers=bearer(student[1]))
    unknown = client.get("/api/problems/9000000", headers=bearer(student[1]))
    assert hidden.status_code == unknown.status_code == 404 and hidden.json() == unknown.json()
    shown = client.get(f"/api/problems/{problem}", headers=bearer(staff[1])).json()
    assert shown["statement"] == "" and shown["samples"] == [] and shown["tags"] == []


def test_resources_show_free_capacity(client):
    """Catches free computed without the reserve or the allocations."""
    make_job("allocated")  # loads S0 and allocates the default vector on it
    rows = client.get("/api/resources", headers=bearer(_user()[1])).json()
    assert [r["kind"] for r in rows] == ["cpu", "ram", "gpu", "gpu"]
    assert all(r["free"] == r["total"] - r["reserved"] - r["allocated"] for r in rows)
    assert rows[0]["allocated"] == 1000


def test_the_queue_hides_other_users_from_a_student_and_is_read_once_a_second(client, db, clock):
    """Catches another student's user_id shown, and E2's lock taken by every caller of GET /api/queue."""
    me, staff = _user(), _user("faculty")
    at = datetime.fromtimestamp(clock.time() - 10, UTC)
    db.stubs.e2.queue = [QueueEntry(7, "stu_other", 1, at, Vector(100, 64)), QueueEntry(8, me[0], 3, at,
                                                                                      Vector(200, 128, 0))]
    mine = client.get("/api/queue", headers=bearer(me[1])).json()
    assert [(e["position"], e["job_id"], e["user_id"]) for e in mine] == [(1, 7, None), (2, 8, me[0])]
    assert mine[0]["wait_s"] == 10.0 and mine[1]["ram_mib"] == 128
    for _ in range(4):
        client.get("/api/queue", headers=bearer(staff[1]))
    assert [c[0] for c in db.stubs.e2.calls].count("queue_view") == 1
    clock.advance(api.QUEUE_EVERY_S)
    every = client.get("/api/queue", headers=bearer(staff[1])).json()
    assert [e["user_id"] for e in every] == ["stu_other", me[0]]
    assert [c[0] for c in db.stubs.e2.calls].count("queue_view") == 2


def test_the_queue_has_names_for_whoever_sees_the_user_id(client, db, clock):
    """Catches another student's name shown to a student, and a read of the names for every caller: a name that changes
    shows once the shared view is a second old."""
    me, other, staff = _user(), _user(), _user("faculty")
    give_name(me[0], "Asha K. Rao")
    give_name(other[0], "Ravi Patil")
    at = datetime.fromtimestamp(clock.time() - 10, UTC)
    db.stubs.e2.queue = [QueueEntry(n, user, 3, at, Vector(100, 64))
                         for n, user in enumerate((other[0], me[0], "stu_gone", other[0]), 7)]

    def names(token: str) -> list[tuple[int, str | None]]:
        return [(entry["job_id"], entry["name"]) for entry in client.get("/api/queue", headers=bearer(token)).json()]

    assert names(me[1]) == [(7, None), (8, "Asha K. Rao"), (9, None), (10, None)]
    assert names(staff[1]) == [(7, "Ravi Patil"), (8, "Asha K. Rao"), (9, None), (10, "Ravi Patil")]
    give_name(other[0], "Ravi S. Patil")
    assert names(staff[1])[0] == (7, "Ravi Patil")
    clock.advance(api.QUEUE_EVERY_S)
    assert names(staff[1])[0] == (7, "Ravi S. Patil")


def test_the_admin_routes(client, db):
    """Catches a policy change that skips E2, and a status without E2's admission state (D-196) or the counts."""
    admin, faculty, student = _user("administrator"), _user("faculty"), _user()
    reply = client.put("/api/admin/policy", json={"policy": "need"}, headers=bearer(admin[1]))
    assert reply.status_code == 200 and reply.json() == {"policy": "need"}
    assert ("set_policy", ("need",)) in db.stubs.e2.calls
    store_job(student[0])
    store_job(student[0])
    make_job("running")
    db.stubs.e2.admission = AdmissionState(True, "sandbox failing", "need", None, 0.5, 1.25)
    status = client.get("/api/admin/status", headers=bearer(faculty[1])).json()
    assert status == {"paused": True, "reason": "sandbox failing", "policy": "need", "in_doubt": None,
                      "lock_held_s": 0.5, "last_cycle_s": 1.25, "queued": 2, "running": 1, "watchdog_s": None,
                      "alerts": client.app.state.hub.alerts.snapshot()}


PAUSED = AdmissionState(True, "sandbox failing", "fcfs", None, None, 0.3)
RESUMING = ("check_sandboxes", "resume_admission")


def _resuming(db) -> list[str]:
    """What was asked of E1 and E2 to resume."""
    return [name for engine in (db.stubs.e1, db.stubs.e2) for name, _ in engine.calls if name in RESUMING]


def test_a_resume_asks_whether_programs_can_start_and_the_log_names_who_resumed(client, db, json_log: Path):
    """Amendment 1 (D-360). Catches a resume that E2 never hears of, and one that leaves no trace of who did it."""
    user_id, token = _user("administrator")
    db.stubs.e2.admission = PAUSED
    reply = client.post("/api/admin/resume", headers=bearer(token))
    assert (reply.status_code, reply.json()) == (200, {"paused": False})
    assert _resuming(db) == ["check_sandboxes", "resume_admission"]
    [line] = logged(json_log, "resumed_by")
    assert (line["user_id"], line["reason"]) == (user_id, "sandbox failing")


def test_a_resume_while_no_program_can_start_is_refused_with_the_runners_words(client, db, json_log: Path):
    """Catches a resume with Docker still off: each of the next three jobs would be cancelled (D-06) before the breaker
    pauses again."""
    user_id, token = _user("administrator")
    db.stubs.e2.admission = PAUSED
    db.stubs.e1.sandbox_error = ApiError(409, "Docker does not answer: start Docker Desktop")
    reply = client.post("/api/admin/resume", headers=bearer(token))
    assert (reply.status_code, reply.json()) == (409, {"error": "Docker does not answer: start Docker Desktop"})
    assert _resuming(db) == ["check_sandboxes"]
    [line] = logged(json_log, "resume_refused")
    assert (line["level"], line["user_id"], line["error"]) == ("WARNING", user_id,
                                                               "Docker does not answer: start Docker Desktop")
    assert logged(json_log, "resumed_by") == []


@pytest.mark.parametrize("sandbox_error", [None, ApiError(409, "Docker does not answer")])
def test_a_resume_when_nothing_is_paused_changes_nothing(client, db, json_log: Path, sandbox_error: ApiError | None):
    """Catches a click that came late asking Docker, waking the queue or writing a line for nothing."""
    db.stubs.e1.sandbox_error = sandbox_error
    reply = client.post("/api/admin/resume", headers=bearer(_user("administrator")[1]))
    assert (reply.status_code, reply.json()) == (200, {"paused": False})
    assert _resuming(db) == [] and db.stubs.hub.events == []
    assert logged(json_log, "resumed_by") == []


def test_one_resume_at_a_time_asks_docker(client, db, monkeypatch: pytest.MonkeyPatch):
    """Catches a click repeated while Docker hangs: each would hold a request thread and a docker process for up to 20 s.
    After an error the next one asks again."""
    token = _user("administrator")[1]
    db.stubs.e2.admission = PAUSED
    entered, release = threading.Event(), threading.Event()

    def hanging() -> None:
        entered.set()
        assert release.wait(30)
        raise ApiError(409, "Docker does not answer")

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(db.stubs.e1, "check_sandboxes", hanging)
        first = pool.submit(client.post, "/api/admin/resume", headers=bearer(token))
        assert entered.wait(10)
        try:
            again = client.post("/api/admin/resume", headers=bearer(token))
        finally:
            release.set()
        assert (again.status_code, again.json()) == (503, {"error": "another Resume is still asking Docker: try again in 20 s"})
        assert again.headers["retry-after"] == "20"
        assert first.result(30).status_code == 409
    assert client.post("/api/admin/resume", headers=bearer(token)).status_code == 200


def _worker(status: str, silent_s: float) -> tuple[int, int]:
    """(attempt_id, job_id) of a worker of status, last heard of silent_s ago."""
    job = make_job("running")
    attempt = store_attempt(job, ended=False)
    with tx("E4") as t:
        t.execute("INSERT INTO worker_liveness VALUES (%s, clock_timestamp() - make_interval(secs => %s), %s)",
                  (attempt, silent_s, status))
    return attempt, job


def test_the_workers_shown_are_the_live_ones_and_those_lost_in_the_last_hour(client, config):
    """Catches a finished worker listed, a lost one shown for ever or not at all, and a live one hidden because it has
    been silent for long (the sweep has not run)."""
    lost, quiet = _worker("lost", 3500), _worker("alive", 4000)
    _worker("lost", 3700)
    _worker("closed", 1)
    alive = _worker("alive", 1.5)
    reply = client.get("/api/admin/workers", headers=bearer(_user("administrator")[1])).json()
    assert list(reply) == ["lost_after_s", "workers"] and reply["lost_after_s"] == config.lost_after_s
    shown = reply["workers"]
    assert [(w["attempt_id"], w["job_id"], w["status"]) for w in shown] == [
        (*alive, "alive"), (*quiet, "alive"), (*lost, "lost")]
    assert list(shown[0]) == ["attempt_id", "attempt_no", "job_id", "status", "last_beat_at", "silent_s"]
    assert shown[0]["attempt_no"] == 1 and datetime.fromisoformat(shown[0]["last_beat_at"]).tzinfo is not None
    assert 1.5 <= shown[0]["silent_s"] < 60 and 3500 <= shown[2]["silent_s"] < 3560


def test_a_beat_ahead_of_the_clock_is_no_negative_silence(client):
    """The database's clock may be stepped back (section 20)."""
    _worker("alive", -5)
    [shown] = client.get("/api/admin/workers", headers=bearer(_user("administrator")[1])).json()["workers"]
    assert shown["silent_s"] == 0


def test_at_most_200_workers_are_shown_and_the_live_ones_first(client, db):
    """Catches an unbounded list, and lost workers that push a live one out of it."""
    alive = _worker("alive", 1)
    job = make_job("completed")
    with psycopg.connect(db.owner_url, autocommit=True) as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("WITH a AS (INSERT INTO attempts (job_id, attempt_no, started_at, ended_at, end_reason) "
                     "SELECT %s + n, 1, clock_timestamp(), clock_timestamp(), 'worker_lost' "
                     "FROM generate_series(1, %s) n RETURNING attempt_id) "
                     "INSERT INTO worker_liveness SELECT attempt_id, clock_timestamp(), 'lost' FROM a",
                     (job, api.WORKERS_MAX))
    shown = client.get("/api/admin/workers", headers=bearer(_user("administrator")[1])).json()["workers"]
    assert len(shown) == api.WORKERS_MAX == 200
    assert shown[0]["attempt_id"] == alive[0] and {w["status"] for w in shown[1:]} == {"lost"}


def test_the_workers_can_be_read_through_their_two_indexes(db):
    """D-337: every open console repeats this read, and each job ever run leaves a row in worker_liveness. Catches a
    condition that one of the partial indexes cannot serve."""
    with psycopg.connect(db.owner_url) as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        plan = str(conn.execute("EXPLAIN (FORMAT JSON) " + api.WORKERS, (api.WORKERS_MAX,)).fetchall())
        conn.rollback()
    assert "liveness_alive_idx" in plan and "liveness_lost_idx" in plan
