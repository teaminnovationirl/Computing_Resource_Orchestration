"""The error map and the security headers (PRODUCT_SPEC sections 17 and 19, SUMMARY's E4-2+3 notes; the owner's focus
5 of 2026-12-02): 400 {field, error} instead of 422, 403, 404, 409 with job_id, 503 with Retry-After, 413, and a
500 that never echoes the exception."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlencode

import pytest

from app.common.db import tx
from app.common.errors import ApiError, IllegalTransition
from app.common.types import SubmitRequest, SubmitResult
from app.e2_scheduling.service import insert_job
from app.e4_monitoring import api
from app.e4_monitoring.state import JobState, set_actor
from tests.e4.support import STORED_VECTOR, bearer, drive, make_account, multipart, session_for, store_job
from tests.helpers import advance, make_evaluation, sit

HEADERS = {"content-security-policy": api.CSP, "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
           "cache-control": "no-store"}  # the last on /api answers: lab PCs are shared (security review of E4-3)
MARKER = "detail-9f2c-never-echoed"  # a marker in an exception's text


@pytest.fixture
def staff(db) -> str:
    return session_for(make_account("administrator")[0])


@pytest.fixture
def student(db) -> tuple[str, str]:
    user_id, _ = make_account("student")
    return user_id, session_for(user_id)


def _submit(client, token: str):
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", b"print(1)\n")])
    return client.post("/api/jobs", content=body, headers={"Content-Type": content_type, **bearer(token)})


def _judged_again(user_id: str, state: JobState) -> tuple[int, int]:
    """A judged Submit of a sitting of user_id, and a rejudge of it in state, as rejudge() inserts one."""
    evaluation = make_evaluation()
    sitting = sit(evaluation, user_id)
    with tx("E2") as t:
        t.execute("INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) "
                  "VALUES ('code_eval', 1, 300) ON CONFLICT DO NOTHING")
        problem = t.execute("SELECT problem_id FROM evaluation_problems WHERE lab_session_id = %s", (evaluation,)).fetchone()
        assert problem is not None
        req = SubmitRequest("code_eval", STORED_VECTOR.cpu_millicores, STORED_VECTOR.ram_mib, 0, 5,
                            problem_id=problem[0], sitting_id=sitting)
        original, _ = insert_job(t, user_id, req, 1, "payloads/original", "c", evaluation)
    advance(original, "completed", STORED_VECTOR)
    with tx("E2") as t:
        set_actor(t, "E2", "judged again")
        again = t.execute(
            "INSERT INTO jobs (user_id, type_code, lab_session_id, sitting_id, problem_id, rejudge_of, cpu_millicores, "
            "ram_mib, time_limit_s, need_class, payload_path, language) SELECT user_id, type_code, lab_session_id, "
            "sitting_id, problem_id, job_id, cpu_millicores, ram_mib, time_limit_s, 3, payload_path, language FROM jobs "
            "WHERE job_id = %s RETURNING job_id", (original,)).fetchone()
    assert again is not None
    if state != "queued":
        advance(again[0], state, STORED_VECTOR)
    return original, again[0]


@pytest.mark.parametrize(("path", "field"), [
    ("/api/jobs?owner=bogus", "owner"),
    ("/api/jobs/abc", "job_id"),
    ("/api/jobs/0", "job_id"),
    ("/api/jobs/9223372036854775808", "job_id"),
    ("/api/jobs?before=-1", "before"),
    ("/api/problems/x1", "problem_id"),
], ids=["owner", "a word", "zero", "past bigint", "before", "problem"])
def test_a_bad_path_or_query_value_is_400_naming_it(client, staff, path, field):
    """Catches FastAPI's 422, and an id past bigint reaching the database as a 500."""
    reply = client.get(path, headers=bearer(staff))
    assert reply.status_code == 400 and reply.json()["field"] == field and set(reply.json()) == {"error", "field"}


@pytest.mark.parametrize(("body", "field"), [
    ({"policy": "lifo"}, "policy"), ({"policy": "fcfs", "extra": 1}, "extra"), ({}, "policy"), ([], "body"),
], ids=["a value", "an extra field", "no field", "a list"])
def test_a_bad_json_body_is_400_naming_its_field(client, staff, body, field):
    """Catches FastAPI's 422 for a JSON body."""
    reply = client.put("/api/admin/policy", json=body, headers=bearer(staff))
    assert reply.status_code == 400 and reply.json()["field"] == field


def test_unreadable_json_is_400(client, staff):
    reply = client.put("/api/admin/policy", content=b"{not json", headers={"Content-Type": "application/json",
                                                                         **bearer(staff)})
    assert reply.status_code == 400 and reply.json()["field"] == "body"


def test_an_unknown_route_and_method_answer_with_fixed_texts(client):
    """Catches Starlette's detail passed through, and a 405 without the Allow header RFC 9110 requires (code review
    of E4-2)."""
    assert client.get("/api/nothing").json() == {"error": "not found"}
    reply = client.delete("/api/me")
    assert reply.status_code == 405 and reply.json() == {"error": "method not allowed"}
    assert reply.headers["Allow"] == "GET"


@pytest.mark.parametrize(("raised", "status", "body", "retry_after"), [
    (ApiError(400, "must be UTF-8 text", "source"), 400, {"error": "must be UTF-8 text", "field": "source"}, None),
    (ApiError(403, "is for faculty and administrators only", "workload_type"), 403,
     {"error": "is for faculty and administrators only", "field": "workload_type"}, None),
    (ApiError(409, "job 5 is still running", job_id=5), 409, {"error": "job 5 is still running", "job_id": 5}, None),
    (ApiError(503, "the server is busy: try again", retry_after_s=2), 503, {"error": "the server is busy: try again"},
     "2"),
], ids=["400", "403", "409", "503"])
def test_e2s_refusals_keep_their_status_body_and_retry_after(client, db, student, raised, status, body, retry_after):
    """Catches E2's 409 without its job_id, a 503 without Retry-After, or any ApiError mapped to another status."""
    db.stubs.e2.submit_results = [raised]
    reply = _submit(client, student[1])
    assert (reply.status_code, reply.json(), reply.headers.get("Retry-After")) == (status, body, retry_after)


def test_a_server_error_is_500_logged_with_its_traceback_and_never_echoed(client, db, student, json_log: Path):
    """Catches exception text (a path, SQL, a password in a DSN) sent to the client."""
    db.stubs.e2.submit_results = [RuntimeError(f"the database said {MARKER}")]
    reply = _submit(client, student[1])
    assert reply.status_code == 500 and reply.json() == {"error": "internal error"}
    assert MARKER not in reply.text and all(MARKER not in value for value in reply.headers.values())
    assert all(reply.headers[name] == value for name, value in HEADERS.items())
    lines = [json.loads(line) for line in json_log.read_text(encoding="utf-8").splitlines()]
    [failed] = [line for line in lines if line["event"] == "api_failed"]
    assert failed["level"] == "ERROR" and MARKER in failed["traceback"] and failed["path"] == "/api/jobs"


def test_internal_errors_are_counted_with_the_last_route(client, db, student):
    """Catches pages that get internal errors while no one learns of it but the log (C-1c's requests_failing). The route
    is the declared one, never the path as the browser sent it; a refusal is none."""
    state = api.state_of(client.app)
    assert state.failed_requests == (0, "")
    db.stubs.e2.submit_results = [RuntimeError("test: a bug"), ApiError(400, "must be UTF-8 text", "source")]
    assert _submit(client, student[1]).status_code == 500
    assert state.failed_requests == (1, "POST /api/jobs")
    assert _submit(client, student[1]).status_code == 400
    job = store_job(student[0])
    db.stubs.e2.cancel_result = RuntimeError("test: a bug")
    assert client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1])).status_code == 500
    assert state.failed_requests == (2, "POST /api/jobs/{job_id}/cancel")


def test_cancel_answers_409_with_the_job_id(client, db, student):
    """Catches the cancel refusals without their job_id: a job being admitted (D-122), an ended one, and E1's 409
    for a running job until X-1 (D-212)."""
    job = store_job(student[0])
    db.stubs.e2.cancel_result = IllegalTransition("job is being admitted, try again")
    admitted = client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1]))
    assert admitted.status_code == 409 and admitted.json() == {"error": api.BEING_ADMITTED, "job_id": job}
    db.stubs.e2.cancel_result = False
    db.stubs.e1.cancel_error = ApiError(409, "cancel of a running job comes with X-1", job_id=job)
    running = client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1]))
    assert running.status_code == 409 and running.json() == {"error": "cancel of a running job comes with X-1",
                                                             "job_id": job}
    ended = store_job(student[0], state="completed")
    done = client.post(f"/api/jobs/{ended}/cancel", headers=bearer(student[1]))
    assert done.status_code == 409 and done.json() == {"error": api.ALREADY_ENDED, "job_id": ended}
    assert [c[1][0] for c in db.stubs.e1.calls if c[0] == "cancel"] == [job]


def test_cancel_takes_e2s_lock_only_for_a_job_e2_can_cancel(client, db, student):
    """Catches cancels that wait inside E2's lock for jobs it cannot cancel (security review of E4-3: 8 such waits
    make every submit 503): an ended job answers 409 and a running one goes to E1, neither through E2."""
    ended = store_job(student[0], state="completed")
    running = store_job(student[0], state="running")
    done = client.post(f"/api/jobs/{ended}/cancel", headers=bearer(student[1]))
    assert done.status_code == 409 and done.json() == {"error": api.ALREADY_ENDED, "job_id": ended}
    moving = client.post(f"/api/jobs/{running}/cancel", headers=bearer(student[1]))
    assert moving.status_code == 202 and moving.json() == {"job_id": running, "state": "cancelling"}
    assert not [c for c in db.stubs.e2.calls if c[0] == "cancel_queued"]
    assert [c[1][0] for c in db.stubs.e1.calls if c[0] == "cancel"] == [running]


def test_cancels_are_rate_limited_and_bounded_inside_e2s_lock(app, client, db, student):
    """Catches unbounded cancels (security review of E4-3): a student's at the rate of their POSTs, and at most
    E2_CALLS_MAX inside E2's lock at once, else 503 with Retry-After."""
    job = store_job(student[0])
    state = api.state_of(app)
    held = [state.e2_calls.acquire(blocking=False) for _ in range(api.E2_CALLS_MAX)]
    try:
        busy = client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1]))
    finally:
        for _ in held:
            state.e2_calls.release()
    assert busy.status_code == 503 and busy.headers["Retry-After"] == "1"
    assert not [c for c in db.stubs.e2.calls if c[0] == "cancel_queued"]
    statuses = [client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1])).status_code for _ in range(3)]
    assert statuses == [202, 202, 429]  # the burst of 3, the 503 included


def test_a_queued_cancel_is_202(client, db, student):
    job = store_job(student[0])
    reply = client.post(f"/api/jobs/{job}/cancel", headers=bearer(student[1]))
    assert reply.status_code == 202 and reply.json() == {"job_id": job, "state": "cancelled"}
    assert db.stubs.e2.calls[-1] == ("cancel_queued", (job, student[0]))


@pytest.mark.parametrize("state", ["queued", "running"])
def test_a_rejudge_is_not_its_students_to_cancel(client, db, staff, student, state):
    """Catches a student who keeps the marks that wrong cases gave: a rejudge is the teacher's job, though the student is
    its user, so only an administrator may cancel it here (the security review of E2-8's step 7)."""
    original, again = _judged_again(student[0], state)
    refused = client.post(f"/api/jobs/{again}/cancel", headers=bearer(student[1]))
    assert refused.status_code == 403 and refused.json() == {"error": api.REJUDGE_STAYS}
    assert not [c for c in db.stubs.e2.calls + db.stubs.e1.calls if c[0] in ("cancel_queued", "cancel")]
    assert client.post(f"/api/jobs/{original}/cancel", headers=bearer(student[1])).json()["error"] == api.ALREADY_ENDED
    assert client.post(f"/api/jobs/{again}/cancel", headers=bearer(staff)).status_code == 202


def test_a_json_body_over_4_kib_is_413_before_it_is_parsed(app, staff):
    """Catches a JSON body read whole into memory whatever its size (Starlette has no cap of its own), the login's
    among them, a chunked one without Content-Length too (code and security reviews of E4-2)."""
    big = json.dumps({"policy": "fcfs", "pad": "x" * api.JSON_BODY_MAX}).encode()
    for headers in ([("content-length", str(len(big)))], []):  # declared, then streamed without a length
        reply = drive(app, "PUT", "/api/admin/policy", headers=[("content-type", "application/json"),
                                                               ("authorization", f"Bearer {staff}"), *headers],
                      chunks=[big[:3000], big[3000:]])
        assert reply.status == 413 and reply.json() == {"error": "the request is too large"}
        assert all(reply.headers[name] == value for name, value in HEADERS.items())
    login = json.dumps({"user_id": "stu_x01", "password": "p" * 1048576}).encode()
    pieces = [login[i:i + 65536] for i in range(0, len(login), 65536)]
    reply = drive(app, "POST", "/api/auth/login", headers=[("content-type", "application/json")], chunks=pieces)
    assert reply.status == 413 and reply.pulled <= 2


def test_a_long_query_string_is_400_before_anything_reads_it(app, staff):
    """The hostile input budget (security pass of C-3): each of the 16,000 unknown names that fit in 64 KiB cost an
    error object on the event loop, some of it before the login is checked. Counted: the parameters the server parses
    and the requests that reach the app past the cap (none), and one at the cap."""
    names = "&".join(f"a{n:05d}" for n in range(9000))
    for token in (None, staff):
        reply = drive(app, "GET", f"/api/jobs?{names}", headers=list(bearer(token).items()) if token else [])
        assert (reply.status, reply.json()) == (400, {"error": "the address is too long"})
        assert all(reply.headers[name] == value for name, value in HEADERS.items())
    reached: list[int] = []

    async def inner(scope, _receive, _send) -> None:
        reached.append(len(scope["query_string"]))

    async def nothing(*_args) -> None:
        return None

    edge = api.EdgeMiddleware(inner, 1 << 20)
    for length in (api.QUERY_MAX, api.QUERY_MAX + 1, 65535):
        asyncio.run(edge({"type": "http", "method": "GET", "path": "/api/jobs", "headers": [],
                          "query_string": b"a" * length}, nothing, nothing))  # type: ignore[arg-type]
    assert reached == [api.QUERY_MAX]


def test_the_longest_query_the_pages_send_is_well_under_the_cap(app, staff):
    """Catches a cap that refuses a real filter."""
    query = urlencode({"owner": "all", "user_id": "x" * 32, "language": "java", "problem_id": 2**63 - 1,
                       "state": "completed", "since": "2026-12-10T18:30:00.000Z", "until": "2026-12-12T18:30:00.000Z",
                       "before": 2**63 - 1})
    assert len(query) < api.QUERY_MAX // 3
    assert drive(app, "GET", f"/api/jobs?{query}", headers=list(bearer(staff).items())).status == 200


def test_a_chunked_1_mib_login_is_413_within_the_cap_and_closes_the_connection(app, checks):
    """Catches a chunked login body pulled past JSON_BODY_MAX, a password checked from one, and a 413 that leaves the
    connection open once the body was cut (security review of E4-2, finding 4): 1 MiB in 1 KiB messages without
    Content-Length, so at most the cap and one message are pulled. Left open, uvicorn's h11 protocol reads the rest,
    and each byte that arrives cancels its keep-alive timer, which it arms only when the answer ends."""
    login = json.dumps({"user_id": "stu_x01", "password": "p" * 1048576}).encode()
    pieces = [login[i:i + 1024] for i in range(0, len(login), 1024)]
    reply = drive(app, "POST", "/api/auth/login", headers=[("content-type", "application/json")], chunks=pieces)
    assert (reply.status, reply.json()) == (413, {"error": "the request is too large"})
    assert reply.pulled <= api.JSON_BODY_MAX // 1024 + 1 and checks.calls == 0
    assert all(reply.headers[name] == value for name, value in HEADERS.items())
    assert reply.headers.get("connection") == "close"


def test_every_answer_carries_the_security_headers(client, db, student):
    """Catches a header set on some answers only (section 19): a success, a 401, a 404, a 405, a 400, a 429."""
    db.stubs.e2.submit_results = [SubmitResult(1042 + n, "queued", 3) for n in range(3)]
    replies = [client.get("/api/me", headers=bearer(student[1])), client.get("/api/me"), client.get("/api/x"),
               client.delete("/api/me"), client.get("/api/jobs/abc", headers=bearer(student[1])),
               _submit(client, student[1])]
    replies += [_submit(client, student[1]) for _ in range(3)]  # past the burst: 429
    assert {r.status_code for r in replies} >= {200, 201, 400, 401, 404, 405, 429}
    for reply in replies:
        assert all(reply.headers.get(name) == value for name, value in HEADERS.items()), reply.status_code
