"""Every route's class and roles (PRODUCT_SPEC section 19) and the role matrix (plan 10.3 as section 19 amends it:
an unknown or foreign id answers 404); the owner's focus 1 and 2 of 2026-12-02. The WebSocket route declares its access
with auth.declare() (E4-4); its checks are tests/e4/test_hub_socket.py's."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import pytest
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.routing import Mount

from app.common.db import tx
from app.common.types import SubmitResult
from app.config import Config
from app.e4_monitoring.auth import (ACCESS_MARK, ADMINISTRATORS, ANYONE, PUBLIC, STAFF, TEACHERS, Access, Caller,
                                    RouteClass, access)
from app.main import create_app
from tests.e4.support import (bearer, make_account, make_bank, multipart, session_for, store_attempt, store_job,
                              write_tree)
from tests.helpers import make_problem

ALWAYS, EVALUATION, BLOCKED = RouteClass.ALWAYS, RouteClass.EVALUATION, RouteClass.BLOCKED
ADDRESS = "10.0.0.1"  # the client address of conftest's client
DECLARED = {
    ("POST", "/api/auth/login"): (ALWAYS, PUBLIC),
    ("GET", "/api/setup"): (ALWAYS, PUBLIC),
    ("POST", "/api/setup"): (ALWAYS, PUBLIC),
    ("POST", "/api/auth/logout"): (ALWAYS, ANYONE),
    ("GET", "/api/me"): (ALWAYS, ANYONE),
    ("POST", "/api/auth/signup"): (ALWAYS, PUBLIC),
    ("POST", "/api/auth/code"): (ALWAYS, PUBLIC),
    ("PUT", "/api/me/password"): (BLOCKED, ANYONE),
    ("GET", "/api/classes"): (BLOCKED, STAFF),
    ("POST", "/api/classes"): (BLOCKED, TEACHERS),
    ("GET", "/api/classes/{class_id}"): (BLOCKED, STAFF),
    ("PUT", "/api/classes/{class_id}"): (BLOCKED, STAFF),
    ("POST", "/api/classes/{class_id}/list"): (BLOCKED, STAFF),
    ("POST", "/api/classes/{class_id}/members"): (BLOCKED, STAFF),
    ("DELETE", "/api/classes/{class_id}/members/{user_id}"): (BLOCKED, STAFF),
    ("POST", "/api/classes/{class_id}/signup"): (BLOCKED, STAFF),
    ("DELETE", "/api/classes/{class_id}/signup"): (BLOCKED, STAFF),
    ("GET", "/api/people"): (BLOCKED, ADMINISTRATORS),
    ("POST", "/api/people"): (BLOCKED, ADMINISTRATORS),
    ("GET", "/api/people/{user_id}"): (BLOCKED, STAFF),
    ("PUT", "/api/people/{user_id}"): (BLOCKED, STAFF),
    ("POST", "/api/people/{user_id}/accept"): (BLOCKED, STAFF),
    ("POST", "/api/people/{user_id}/refuse"): (BLOCKED, STAFF),
    ("POST", "/api/people/{user_id}/code"): (BLOCKED, STAFF),
    ("POST", "/api/people/{user_id}/block"): (BLOCKED, ADMINISTRATORS),
    ("POST", "/api/people/{user_id}/unblock"): (BLOCKED, ADMINISTRATORS),
    ("POST", "/api/jobs"): (BLOCKED, ANYONE),
    ("GET", "/api/jobs"): (BLOCKED, ANYONE),
    ("GET", "/api/jobs.csv"): (BLOCKED, STAFF),
    ("GET", "/api/jobs/{job_id}"): (EVALUATION, ANYONE),
    ("GET", "/api/jobs/{job_id}/run"): (EVALUATION, ANYONE),
    ("POST", "/api/jobs/{job_id}/cancel"): (BLOCKED, ANYONE),
    ("GET", "/api/problems/{problem_id}"): (EVALUATION, ANYONE),
    ("GET", "/api/resources"): (BLOCKED, ANYONE),
    ("GET", "/api/queue"): (BLOCKED, ANYONE),
    ("PUT", "/api/admin/policy"): (BLOCKED, ADMINISTRATORS),
    ("POST", "/api/admin/resume"): (BLOCKED, ADMINISTRATORS),
    ("GET", "/api/admin/status"): (BLOCKED, STAFF),
    ("GET", "/api/admin/workers"): (BLOCKED, ADMINISTRATORS),
    ("WS", "/ws/events"): (ALWAYS, ANYONE),
}


Served = APIRoute | APIWebSocketRoute


def served(app: FastAPI) -> list[tuple[str, Served]]:
    """Every route the app serves, with its full path. FastAPI 0.164 keeps an included router in app.routes as one
    lazy entry; its routes are its router's public routes under its prefix (read by duck typing, not FastAPI's private
    class). One StaticFiles mount at /, the last entry, is create_app()'s web/ (public files: no route, no data), and
    the walk passes over it; any other entry (another mount, a nested router) fails here."""
    routes: list[tuple[str, Served]] = []
    for n, entry in enumerate(app.routes, 1):
        if isinstance(entry, APIRoute | APIWebSocketRoute):
            routes.append((entry.path, entry))
            continue
        if isinstance(entry, Mount) and isinstance(entry.app, StaticFiles):
            assert entry.path == "" and n == len(app.routes), f"{entry!r} is not the one static mount, at / and last"
            continue
        router, context = getattr(entry, "original_router", None), getattr(entry, "include_context", None)
        assert isinstance(router, APIRouter) and context is not None, f"{entry!r} is not an API route or router"
        for route in router.routes:
            assert isinstance(route, APIRoute | APIWebSocketRoute), f"{route!r} under {context.prefix} is not an API route"
            routes.append((context.prefix + route.path, route))
    return routes


def declared(app: FastAPI) -> dict[tuple[str, str], tuple[RouteClass, frozenset[str]]]:
    """Each route's class and roles, from its one Access dependency, or for a WebSocket route (method WS) its
    dependencies and the Access auth.declare() marked it with; AssertionError for a route that does not declare
    exactly one."""
    found: dict[tuple[str, str], tuple[RouteClass, frozenset[str]]] = {}
    for path, route in served(app):
        marks = [d.call for d in route.dependant.dependencies if isinstance(d.call, Access)]
        if isinstance(route, APIWebSocketRoute):
            methods = {"WS"}
            marks += [mark for mark in [getattr(route.endpoint, ACCESS_MARK, None)] if isinstance(mark, Access)]
        else:
            methods = route.methods or set()
        assert len(marks) == 1, f"{sorted(methods)} {path} declares {len(marks)} access dependencies"
        for method in methods:
            found[(method, path)] = (marks[0].route_class, marks[0].roles)
    return found


def test_every_route_declares_its_class_and_roles(app):
    """Catches a route added without access(), or with another class or roles than section 17 gives it."""
    assert declared(app) == DECLARED


@pytest.fixture
def web(tmp_path: Path) -> Path:
    """A web folder as the review page slice adds one, with files at two API paths, which must never be served."""
    folder = tmp_path / "web"
    write_tree(folder, {"index.html": b"<p>page</p>", "api/me": b"shadow", "api/queue": b"shadow"})
    return folder


def test_create_apps_app_serves_the_declared_routes_with_one_static_mount_last(db, config: Config, clock, web: Path):
    """C-1's app as main() builds it: the walk over create_app()'s routes finds exactly the declared ones and passes
    over its one StaticFiles mount at /, which comes last, so every API path matches first. Catches a mount placed
    before the API (it would answer /api/me from web/ and refuse every POST with 405), a second mount, and FastAPI's
    docs routes left on. No lifespan runs: no token, so every route answers before it reaches an engine."""
    made = create_app(config, clock=clock, web=web)
    assert declared(made) == DECLARED
    mounts = [entry for entry in made.routes if isinstance(entry, Mount)]
    assert len(mounts) == 1 and made.routes[-1] is mounts[0] and isinstance(mounts[0].app, StaticFiles)
    client = TestClient(made, raise_server_exceptions=False, client=(ADDRESS, 50000))
    page = client.get("/")
    assert (page.status_code, page.text) == (200, "<p>page</p>")
    for method, path in DECLARED:
        if method != "WS":
            reply = client.request(method, re.sub(r"\{[a-z_]+\}", "1", path))
            assert reply.headers["content-type"] == "application/json", (method, path, reply.status_code)
            open_to_all = (method, path) == ("GET", "/api/setup")  # the login page asks it before anybody has a token
            assert reply.status_code in ((200,) if open_to_all else (400, 401)), (method, path, reply.status_code)  # no body: 400


def test_the_walk_fails_on_a_route_without_access(app):
    """Catches a walk that would let an undeclared route through: one without access() makes it fail."""

    @app.get("/api/undeclared")
    def undeclared() -> dict[str, str]:
        return {}

    with pytest.raises(AssertionError, match="/api/undeclared declares 0"):
        declared(app)


def test_the_walk_fails_on_a_websocket_route_without_its_access(app):
    """Catches a WebSocket route added without auth.declare(), which a walk of dependencies alone would pass: its
    caller comes in its first message, so no dependency declares it."""

    @app.websocket("/ws/undeclared")
    async def undeclared(websocket: WebSocket) -> None:
        await websocket.close()

    with pytest.raises(AssertionError, match="/ws/undeclared declares 0"):
        declared(app)


def test_the_walk_fails_on_a_route_with_two(app):
    """Catches a route that adds a second access() and so two answers to who may call it."""

    @app.get("/api/twice")
    def twice(a: Annotated[Caller, access(BLOCKED, ANYONE)],
              b: Annotated[Caller, access(BLOCKED, STAFF)]) -> dict[str, str]:
        return {}

    with pytest.raises(AssertionError, match="/api/twice declares 2"):
        declared(app)


@pytest.fixture
def world(client: TestClient, db, data_dir):
    """A student who owns a queued job, another student who owns one (each with a started attempt and its
    result.json, so /run answers as its roles allow), faculty, an administrator, a bank problem and a private one;
    tokens made as login makes them."""
    student, other = make_account("student"), make_account("student")
    faculty, admin = make_account("faculty"), make_account("administrator")
    tokens = {name: session_for(user[0]) for name, user in
              (("student", student), ("faculty", faculty), ("administrator", admin), ("other", other))}
    bank, private = make_problem(), make_problem()
    make_bank(bank)
    own, foreign = store_job(student[0]), store_job(other[0])
    for job in (own, foreign):
        store_attempt(job, verdict="Exited 0")
        write_tree(data_dir / "runs" / str(job) / "a1", {"result.json": b'{"compiled": null, "runs": []}'})
    with tx("E4") as t:
        row = t.execute("INSERT INTO classes (faculty_id, name) VALUES (%s, '5A') RETURNING class_id", (faculty[0],)).fetchone()
        assert row is not None
    return {"tokens": tokens, "own": own, "foreign": foreign, "bank": bank, "private": private, "student": student, "other": other,
            "class": row[0]}


CALLERS = ("student", "faculty", "administrator", None)


def _call(client: TestClient, method: str, path: str, token: str | None, db, **kwargs):
    headers = {} if token is None else bearer(token)
    headers.update(kwargs.pop("headers", {}))
    return client.request(method, path, headers=headers, **kwargs)


def test_the_role_matrix(client, db, world):
    """Catches a role that reaches what section 19 and plan 10.3 refuse it, or is refused what they allow, on every
    route, with the stubs answering for the engines."""
    db.stubs.e2.submit_results = [SubmitResult(1042 + n, "queued", 3) for n in range(3)]
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", b"print(1)\n")])
    own, foreign, bank, private = world["own"], world["foreign"], world["bank"], world["private"]
    other, a_class = world["other"][0], f"/api/classes/{world['class']}"
    student = {"json": {"user_id": "01FE24BCS034", "name": "Asha Rao"}}
    matrix = [
        ("GET", "/api/classes", {}, (403, 200, 200, 401)),
        ("POST", "/api/classes", {"json": {"name": "5B"}}, (403, 201, 403, 401)),
        ("GET", a_class, {}, (403, 200, 200, 401)),
        ("PUT", a_class, {"json": {"name": "5C"}}, (403, 200, 200, 401)),
        ("POST", f"{a_class}/list", {"content": b"01FE24BCS035,Ravi K"}, (403, 200, 200, 401)),
        ("POST", f"{a_class}/members", student, (403, 200, 200, 401)),
        ("DELETE", f"{a_class}/members/01FE24BCS034", {}, (403, 204, 404, 401)),  # 404: the teacher took the student out
        ("GET", "/api/people", {}, (403, 403, 200, 401)),
        ("POST", "/api/people", {"json": {"user_id": "FAC010", "name": "Dr. Ten", "role": "faculty"}}, (403, 403, 201, 401)),
        # 01FE24BCS035 came with the list. Accept and Refuse: 409, it does not wait. Each action's own rules: test_people.py
        ("GET", "/api/people/01FE24BCS035", {}, (403, 200, 200, 401)),
        ("PUT", "/api/people/01FE24BCS035", {"json": {"name": "Ravi"}}, (403, 200, 200, 401)),
        ("POST", "/api/people/01FE24BCS035/accept", {"json": {"name": "Ravi"}}, (403, 409, 409, 401)),
        ("POST", "/api/people/01FE24BCS035/refuse", {}, (403, 409, 409, 401)),
        ("POST", "/api/people/01FE24BCS035/code", {}, (403, 201, 201, 401)),
        ("POST", "/api/people/01FE24BCS035/block", {}, (403, 403, 200, 401)),
        ("POST", "/api/people/01FE24BCS035/unblock", {}, (403, 403, 200, 401)),
        ("POST", f"{a_class}/signup", {}, (403, 200, 200, 401)),
        ("DELETE", f"{a_class}/signup", {}, (403, 204, 204, 401)),
        ("POST", "/api/jobs", {"content": body, "headers": {"Content-Type": content_type}}, (201, 201, 201, 401)),
        ("GET", "/api/jobs", {}, (200, 200, 200, 401)),
        ("GET", "/api/jobs?owner=all", {}, (403, 200, 200, 401)),
        ("GET", "/api/jobs?state=running", {}, (200, 200, 200, 401)),
        ("GET", f"/api/jobs?user_id={other}", {}, (200, 200, 200, 401)),
        ("GET", f"/api/jobs?owner=all&user_id={other}", {}, (403, 200, 200, 401)),
        ("GET", "/api/jobs.csv", {}, (403, 200, 200, 401)),
        ("GET", f"/api/jobs.csv?user_id={world['student'][0]}", {}, (403, 200, 200, 401)),
        ("GET", f"/api/jobs/{own}", {}, (200, 200, 200, 401)),
        ("GET", f"/api/jobs/{foreign}", {}, (404, 200, 200, 401)),
        ("GET", f"/api/jobs/{own}/run", {}, (200, 200, 200, 401)),
        ("GET", f"/api/jobs/{foreign}/run", {}, (404, 200, 200, 401)),
        ("GET", f"/api/problems/{bank}", {}, (200, 200, 200, 401)),
        ("GET", f"/api/problems/{private}", {}, (404, 200, 200, 401)),
        ("GET", "/api/resources", {}, (200, 200, 200, 401)),
        ("GET", "/api/queue", {}, (200, 200, 200, 401)),
        ("PUT", "/api/admin/policy", {"json": {"policy": "need"}}, (403, 403, 200, 401)),
        ("POST", "/api/admin/resume", {}, (403, 403, 200, 401)),
        ("GET", "/api/admin/status", {}, (403, 200, 200, 401)),
        ("GET", "/api/admin/workers", {}, (403, 403, 200, 401)),
        ("POST", f"/api/jobs/{foreign}/cancel", {}, (404, 403, 202, 401)),
        ("POST", f"/api/jobs/{own}/cancel", {}, (202, 403, 202, 401)),
        ("GET", "/api/me", {}, (200, 200, 200, 401)),
        ("PUT", "/api/me/password", {"json": {"old_password": "not this one", "password": "a new password"}}, (400, 400, 400, 401)),
        ("POST", "/api/auth/logout", {}, (204, 204, 204, 401)),
    ]
    seen = {(method, path.split("?")[0]) for method, path, _, _ in matrix}
    covered = {(m, p) for (m, p) in DECLARED if any(_matches(p, path) and m == method for method, path in seen)}
    # The public routes take no token; the WebSocket route's roles are test_hub_socket's (each role's hello, 4401 without a token)
    public = {route for route, (_, roles) in DECLARED.items() if roles == PUBLIC}
    assert covered == set(DECLARED) - public - {("WS", "/ws/events")}, "a route has no row in the matrix"
    for method, path, kwargs, expected in matrix:
        got = tuple(_call(client, method, path, None if who is None else world["tokens"][who], db, **dict(kwargs))
                    .status_code for who in CALLERS)
        assert got == expected, f"{method} {path}: {got}"


def test_another_users_jobs_are_an_empty_list_unless_staff_ask_for_all(client, world):
    """C-3's rows of the matrix, by what they hold: a user_id filter alone shows nobody another user's jobs."""
    other, tokens = world["other"][0], world["tokens"]
    for who in ("student", "faculty", "administrator"):
        assert client.get(f"/api/jobs?user_id={other}", headers=bearer(tokens[who])).json() == []
    for who in ("faculty", "administrator"):
        every = client.get(f"/api/jobs?owner=all&user_id={other}", headers=bearer(tokens[who])).json()
        assert [job["job_id"] for job in every] == [world["foreign"]]


def _matches(template: str, path: str) -> bool:
    parts, given = template.split("/"), path.split("/")
    return len(parts) == len(given) and all(p == g or p.startswith("{") for p, g in zip(parts, given, strict=True))


def test_a_foreign_id_answers_as_an_unknown_one_and_shows_nothing(client, db, world):
    """Catches a student reaching another student's job, result or cancel by id (ids are sequential), and an answer
    that tells a foreign id from an unknown one (focus 2)."""
    token = world["tokens"]["student"]
    foreign, unknown = world["foreign"], 9_000_000
    for template in ("/api/jobs/{}", "/api/jobs/{}/run"):
        theirs = client.get(template.format(foreign), headers=bearer(token))
        nobodys = client.get(template.format(unknown), headers=bearer(token))
        assert theirs.status_code == nobodys.status_code == 404
        assert theirs.json() == nobodys.json() == {"error": "not found"}
    theirs = client.post(f"/api/jobs/{foreign}/cancel", headers=bearer(token))
    nobodys = client.post(f"/api/jobs/{unknown}/cancel", headers=bearer(token))
    assert theirs.status_code == nobodys.status_code == 404 and theirs.json() == nobodys.json()
    assert not [c for c in db.stubs.e2.calls if c[0] == "cancel_queued"]
    private = client.get(f"/api/problems/{world['private']}", headers=bearer(token))
    assert private.json() == client.get("/api/problems/9000000", headers=bearer(token)).json()
