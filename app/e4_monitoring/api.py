"""The REST API (plan 10.2, PRODUCT_SPEC sections 17 and 19; slices E4-2 and E4-3).

install(app, config, clock) puts E4's routes under /api, behind an edge middleware that adds section 19's headers to
every answer and caps every request body (JSON_BODY_MAX, POST /api/jobs the largest upload, a class list its own), with the error map: an
ApiError answers {error, field, job_id} (the last two when set) with its status, Retry-After for its retry_after_s and
WWW-Authenticate for a 401; every validation error answers 400 {field, error} instead of FastAPI's 422; Starlette's
own refusals answer a fixed text with their headers; NotFound answers 404 and IllegalTransition 409; anything else
answers 500 {"error": "internal error"}, logged with its traceback and never echoed. Endpoints are plain def, declare
access(route_class, roles), reach the engines only through app.common.ports, and read other engines' tables as E4
(SELECT only). Files are read from paths built of integers, under a cap, through no link (read_kept()).
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Annotated, Final

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.common.clock import Clock
from app.common.db import tx
from app.common.errors import ApiError, IllegalTransition, NotFound
from app.common.logging import log
from app.common.ports import engines
from app.common.types import QueueEntry, RunInput, SubmitRequest, User
from app.config import Config
from app.e4_monitoring import joblog, schemas
from app.e4_monitoring.accounts import router as accounts_router
from app.e4_monitoring.auth import ADMINISTRATORS, ANYONE, STAFF, Auth, Caller, RouteClass, access, signed_in
from app.e4_monitoring.auth import router as auth_router
from app.e4_monitoring.classes import is_class_list
from app.e4_monitoring.classes import router as classes_router
from app.e4_monitoring.classlist import LIST_MAX_BYTES
from app.e4_monitoring.hub import Hub
from app.e4_monitoring.hub import router as hub_router
from app.e4_monitoring.joblog import MAX_ID, JobFilter, JobPage, read_jobs
from app.e4_monitoring.schemas import ENDED
from app.e4_monitoring.setup import Setup
from app.e4_monitoring.setup import router as setup_router
from app.e4_monitoring.uploads import (BODY_OVERHEAD, DISK_FULL, TOO_LARGE, UPLOAD_S, Caps, MlSlots, Places, RateLimit,
                                       Spool, disk_error, is_upload, length_of, read_upload)

INTERNAL: Final = "internal error"
NOT_READ: Final = "the request could not be read"
NOT_FOUND: Final = "not found"
DOES_NOT_EXIST: Final = "does not exist"
NO_RESULT_YET: Final = "no result yet"
NO_LONGER_KEPT: Final = "no longer kept"
NO_RUN_RESULT: Final = "this job has no run result"
BEING_ADMITTED: Final = "the job is being admitted: try again"
ALREADY_ENDED: Final = "the job has already ended"
CHANGED: Final = "the job changed state: try again"
OWNER_OR_ADMINISTRATOR: Final = "only the job's owner or an administrator may cancel it"
REJUDGE_STAYS: Final = "this job judges a Submit again for the teacher: you cannot cancel it"
ALL_JOBS_STAFF_ONLY: Final = "only faculty and administrators list every job"
QUEUE_BUSY: Final = "the queue is being read: try again"
# Starlette's own refusals, by status: fixed texts, never its detail
_REFUSALS: Final = {400: NOT_READ, 404: NOT_FOUND, 405: "method not allowed", 413: TOO_LARGE}
# Section 19's headers on every answer; style-src is C-5a's to widen for the vendored CodeMirror
CSP: Final = ("default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
              "img-src 'self' data:; style-src 'self'")
SECURITY_HEADERS: Final = (("content-security-policy", CSP), ("x-content-type-options", "nosniff"),
                           ("referrer-policy", "no-referrer"))
# A query string's bytes, checked before anything parses it: the job log's longest is about 250, and each unknown name
# costs an error object on the event loop, 16,000 of them in the 64 KiB uvicorn lets through (D-342, D-344)
QUERY_MAX: Final = 1024
QUERY_TOO_LONG: Final = "the address is too long"
# Every /api answer is never stored by a browser or a proxy: lab PCs are shared (security review of E4-3; proposal)
NO_STORE: Final = ("cache-control", "no-store")
_SECURITY_RAW: Final = [(name.encode(), value.encode()) for name, value in SECURITY_HEADERS]
_SECURITY_NAMES: Final = frozenset(name.encode() for name, _ in SECURITY_HEADERS)
_NO_STORE_RAW: Final = (NO_STORE[0].encode(), NO_STORE[1].encode())
_CLOSE_RAW: Final = (b"connection", b"close")
JSON_BODY_MAX: Final = 4096          # every body but POST /api/jobs's and a class list's (proposal)
JOBS_PAGE: Final = 50
ML: Final = "python_ml"
CODE_RUN: Final = "code_run"
CODE_EVAL: Final = "code_eval"
# E2's, copied (no engine imports another) and compared with E2's in tests/e4/test_uploads.py (D-207)
BENCHMARK_TYPES: Final = ("cpu_bound", "mem_bound", "gpu_bound", "mixed")
STAFF_ONLY_TYPE: Final = "is for faculty and administrators only"
ML_SLOTS: Final = 2                  # python_ml requests reading or validating at once (proposal; D-155's cost each)
ML_BUSY: Final = "python_ml validations are busy: try again"
ML_RETRY_AFTER_S: Final = 2
# POST /api/jobs bodies being read at once, whoever sends them, so slow uploads hold at most this many of anyio's 40
# request threads (code review of E4-3; proposal); past it 503 before any byte
UPLOADS_MAX: Final = 16
UPLOADS_BUSY: Final = "the server is busy: try again"
UPLOADS_RETRY_AFTER_S: Final = 1
# A second Resume while one still asks Docker, which may take that long (D-360)
RESUME_RETRY_AFTER_S: Final = 20
RESUME_BUSY: Final = f"another Resume is still asking Docker: try again in {RESUME_RETRY_AFTER_S} s"
# Cancels waiting inside E2's lock at once (it has no timeout, and E2 answers every submit 503 once 8 calls wait for
# it): past it 503 at once (security review of E4-3; proposal)
E2_CALLS_MAX: Final = 4
# Exports built at once: each holds its whole file and rows in memory (D-326; a proposal). The place is free once the
# file is built: held while it is sent, one slow reader would block every other export
EXPORTS_MAX: Final = 1
EXPORT_BUSY: Final = "another export is being built: try again"
EXPORT_RETRY_AFTER_S: Final = 2
# A python_ml upload is refused with 507 unless DATA_DIR has its cap and this much more free (proposal)
DISK_SPARE_BYTES: Final = 1073741824
COMPILE_LOG_MAX: Final = 16384       # E1 keeps 8 KiB and its notes (judge.COMPILE_CAP_BYTES)
STATEMENT_MAX: Final = 65536
SAMPLE_MAX: Final = 65536
SAMPLES_MAX: Final = 5
QUEUE_EVERY_S: Final = 1.0           # one queue_view() a second, shared by every caller
INTEGER: Final = re.compile(r"-?[0-9]{1,18}")
_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_BINARY: Final = getattr(os, "O_BINARY", 0)
_REPARSE: Final = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_IS_BANK: Final = "SELECT visibility = 'bank' FROM problems WHERE problem_id = %s"
_JOB: Final = ("SELECT j.job_id, j.user_id, u.name, j.type_code, j.language, j.problem_id, p.title, j.lab_session_id, "
               "j.cpu_millicores, j.ram_mib, j.vram_mib, j.time_limit_s, j.need_class, j.state, j.retry_count, "
               "j.submitted_at FROM jobs j LEFT JOIN users u ON u.user_id = j.user_id "
               "LEFT JOIN problems p ON p.problem_id = j.problem_id WHERE j.job_id = %s")
_NAMES: Final = "SELECT user_id, name FROM users WHERE user_id = ANY(%s)"
_HISTORY: Final = ("SELECT from_state, to_state, actor, reason, at FROM job_state_history WHERE job_id = %s "
                   "ORDER BY event_id")
_ATTEMPTS: Final = ("SELECT attempt_id, attempt_no, started_at, ended_at, end_reason, verdict, peak_ram_mib "
                    "FROM attempts WHERE job_id = %s ORDER BY attempt_no")
_CASES: Final = ("SELECT r.attempt_id, r.case_no, r.verdict, r.time_ms FROM test_results r "
                 "JOIN attempts a USING (attempt_id) WHERE a.job_id = %s ORDER BY r.attempt_id, r.case_no")
_RUN: Final = ("SELECT j.user_id, j.type_code, j.state, a.attempt_no, a.started_at FROM jobs j LEFT JOIN LATERAL "
               "(SELECT attempt_no, started_at FROM attempts WHERE job_id = j.job_id ORDER BY attempt_no DESC LIMIT 1) a "
               "ON true WHERE j.job_id = %s")
_OWNER_STATE: Final = "SELECT user_id, state, rejudge_of FROM jobs WHERE job_id = %s"
_PROBLEM: Final = ("SELECT problem_id, title, time_limit_ms, memory_limit_mib, difficulty, visibility FROM problems "
                   "WHERE problem_id = %s")
_TAGS: Final = "SELECT tag FROM problem_tags WHERE problem_id = %s ORDER BY tag"
_RESOURCES: Final = "SELECT resource_id, kind, gpu_index, total, reserved, allocated FROM resources ORDER BY resource_id"
_COUNTS: Final = ("SELECT count(*) FILTER (WHERE state = 'queued'), count(*) FILTER (WHERE state = 'running') "
                  "FROM jobs WHERE state IN ('queued', 'running')")
WORKERS_MAX: Final = 200             # shown at most (proposal): the live ones first, then the newest lost
# The live workers and those last heard of in the hour before now (proposal) and then lost; one that finished is closed
WORKERS: Final = (
    "SELECT w.attempt_id, a.attempt_no, a.job_id, w.status, w.last_beat_at, "
    "greatest(0, round(extract(epoch FROM clock_timestamp() - w.last_beat_at), 1))::float8 "
    "FROM worker_liveness w JOIN attempts a ON a.attempt_id = w.attempt_id WHERE w.status = 'alive' "
    "OR (w.status = 'lost' AND w.last_beat_at > (SELECT clock_timestamp()) - interval '1 hour') "
    "ORDER BY w.status, w.attempt_id DESC LIMIT %s")


# --- state, install ------------------------------------------------------------------------------------------------

Waiting = tuple[QueueEntry, str | None]  # a queued job and its student's name


class QueueView:
    """E2's queue_view() with the students' names, read at most once every QUEUE_EVERY_S and shared, so callers take E2's
    lock at most once a second; while one caller refreshes, the others get the last view (503 before the first)."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: list[Waiting] | None = None
        self._at = 0.0
        self._refreshing = False

    def get(self) -> list[Waiting]:
        with self._lock:
            fresh = self._entries is not None and self._clock.monotonic() - self._at < QUEUE_EVERY_S
            if fresh or self._refreshing:
                if self._entries is None:
                    raise ApiError(503, QUEUE_BUSY, retry_after_s=1)
                return self._entries
            self._refreshing = True
        try:
            entries = _named(engines().e2.queue_view())
        except BaseException:
            with self._lock:
                self._refreshing = False
            raise
        with self._lock:
            self._entries, self._at, self._refreshing = entries, self._clock.monotonic(), False
        return entries


def _named(queue: list[QueueEntry]) -> list[Waiting]:
    if not queue:
        return []
    with tx("E4") as t:
        names: dict[str, str | None] = dict(t.execute(_NAMES, (list({entry.user_id for entry in queue}),)).fetchall())
    return [(entry, names.get(entry.user_id)) for entry in queue]


@dataclass
class E4State:
    """E4's per-process API state: logins, the students' request rate, the python_ml slots, the uploads being read,
    the exports being built, the queue view, the upload bounds (tests change upload_s) and the hub."""
    config: Config
    clock: Clock
    auth: Auth
    rate: RateLimit
    ml_slots: MlSlots
    uploads: Places
    queue: QueueView
    body_cap: int
    cancel_rate: RateLimit
    e2_calls: threading.BoundedSemaphore
    exports: threading.BoundedSemaphore
    hub: Hub
    upload_s: float = UPLOAD_S
    # How many requests ended in an internal error, and the last one's method and route; changed on the event loop only,
    # where the watchdog's callback reads it (C-1c)
    failed_requests: tuple[int, str] = (0, "")
    resuming: threading.Lock = field(default_factory=threading.Lock)  # held by the one resume that asks Docker (D-360)


def caps_for(workload_type: str, config: Config) -> Caps:
    """What a request of workload_type may upload: section 2's source cap (python_ml's archive cap, D-85), Run's
    inputs (section 7) and the body they make with BODY_OVERHEAD; the texts are E2's for a file over its cap."""
    source = config.python_ml_upload_max_bytes if workload_type == ML else config.source_max_bytes
    inputs = config.run_max_inputs if workload_type == CODE_RUN else 0
    return Caps(source, f"must be 1 to {source} bytes", inputs, config.stdin_max_bytes,
                f"must be at most {config.stdin_max_bytes} bytes", f"must be empty for {workload_type}",
                source + inputs * config.stdin_max_bytes + BODY_OVERHEAD)


def result_max(config: Config) -> int:
    """result.json's largest size: every captured byte escaped by json.dumps to at most 6, for the compile output and
    two streams of each input, and room for the keys."""
    return 6 * (COMPILE_LOG_MAX + 2 * config.run_max_inputs * config.output_cap_bytes) + 65536


def install(app: FastAPI, config: Config, clock: Clock, *, auth: Auth | None = None) -> None:
    """E4's routes, error map and edge middleware on app, and WS /ws/events; auth is the process's Auth, made here
    unless a test passes one. C-1 builds the FastAPI without its docs routes, so app.routes holds only declared routes,
    and its lifespan starts the hub on uvicorn's loop (app.state.hub.start(loop), then await stop())."""
    body_cap = max(caps_for(kind, config).body_bytes for kind in (ML, CODE_RUN, CODE_EVAL))
    state = E4State(config, clock, auth if auth is not None else Auth(config, clock), RateLimit(clock),
                    MlSlots(ML_SLOTS), Places(UPLOADS_MAX), QueueView(clock), body_cap,
                    RateLimit(clock), threading.BoundedSemaphore(E2_CALLS_MAX),
                    threading.BoundedSemaphore(EXPORTS_MAX), Hub(clock))
    app.state.e4 = state
    app.state.auth = state.auth
    app.state.hub = state.hub
    app.state.setup = Setup(None)  # app/main.py's start gives one with a code while there is no administrator
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(StarletteHTTPException, _refused)
    app.add_exception_handler(NotFound, _not_found)
    app.add_exception_handler(IllegalTransition, _changed)
    app.add_exception_handler(Exception, _failed)
    app.add_middleware(EdgeMiddleware, upload_cap=body_cap)
    app.include_router(auth_router, prefix="/api")
    app.include_router(accounts_router, prefix="/api")
    app.include_router(classes_router, prefix="/api")
    app.include_router(setup_router, prefix="/api")
    app.include_router(router, prefix="/api")
    app.include_router(hub_router)


def state_of(where: FastAPI | Request) -> E4State:
    target = where.app if isinstance(where, Request) else where
    return target.state.e4


# --- the edge: headers and body caps ------------------------------------------------------------------------------

class EdgeMiddleware:
    """Pure ASGI, so no body is buffered: section 19's headers on every answer it carries, and every request body
    capped: Content-Length over the cap answers 413 before the app runs; a body without one is counted as it is
    pulled, and passing the cap raises Starlette's 413. Either way the rest of the body is never read, so the answer
    closes the connection. POST /api/jobs gets the largest upload's cap; its own caps are read_upload()'s. A class list
    gets LIST_MAX_BYTES. A query string over QUERY_MAX answers 400 the same way, whoever sends it."""

    def __init__(self, app: ASGIApp, upload_cap: int) -> None:
        self.app = app
        self.upload_cap = upload_cap

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cap = self.upload_cap if is_upload(scope) else LIST_MAX_BYTES if is_class_list(scope) else JSON_BODY_MAX
        no_store = scope["path"].startswith("/api/")
        seen = 0
        # Set once the counted body passes the cap: whatever the app answers then closes the connection, or uvicorn's
        # h11 protocol keeps reading the rest, each byte cancelling the keep-alive timer it arms only once
        cut = False

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                kept = [(k, v) for k, v in message.get("headers", []) if k.lower() not in _SECURITY_NAMES
                        and not (no_store and k.lower() == _NO_STORE_RAW[0])
                        and not (cut and k.lower() == _CLOSE_RAW[0])]
                added = [*_SECURITY_RAW, _NO_STORE_RAW] if no_store else _SECURITY_RAW
                message = {**message, "headers": [*kept, *added, *([_CLOSE_RAW] if cut else [])]}
            await send(message)

        declared = _content_length(scope)
        refused = (ApiError(400, QUERY_TOO_LONG) if no_store and len(scope.get("query_string", b"")) > QUERY_MAX
                   else ApiError(413, TOO_LARGE) if declared is not None and declared > cap else None)
        if refused is not None:
            response = error_response(refused)
            response.headers["Connection"] = "close"
            await response(scope, receive, secured)
            return

        async def counted() -> Message:
            nonlocal seen, cut
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > cap:
                    cut = True
                    raise StarletteHTTPException(413)
            return message

        await self.app(scope, counted, secured)


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            return length_of(value.decode("ascii")) if value.isdigit() else None
    return None


# --- the error map -----------------------------------------------------------------------------------------------

def error_response(error: ApiError) -> JSONResponse:
    body: dict[str, object] = {"error": error.error}
    if error.field is not None:
        body["field"] = error.field
    if error.job_id is not None:
        body["job_id"] = error.job_id
    headers: dict[str, str] = {}
    if error.retry_after_s is not None:
        headers["Retry-After"] = str(error.retry_after_s)
    if error.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=error.status, headers=headers)


async def _api_error(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ApiError):  # registered for ApiError only
        raise exc
    return error_response(exc)


async def _invalid(_request: Request, exc: Exception) -> JSONResponse:
    """FastAPI's 422 as 400 {field, error}: the first error, field the last named part of its location (plan 10.2).
    Pydantic's message is shown, never the value it judged."""
    errors = exc.errors() if isinstance(exc, RequestValidationError) else []
    first = errors[0] if errors else {}
    names = [part for part in first.get("loc", ())[1:] if isinstance(part, str)]  # the first says where: query, body
    field = names[-1] if names else "body"
    return error_response(ApiError(400, str(first.get("msg", "is not valid")), field))


async def _refused(_request: Request, exc: Exception) -> JSONResponse:
    """Starlette's own refusals with a fixed text; their headers (a 405's Allow, which RFC 9110 requires) kept."""
    status = exc.status_code if isinstance(exc, StarletteHTTPException) else 400
    response = error_response(ApiError(status, _REFUSALS.get(status, "request refused")))
    if isinstance(exc, StarletteHTTPException) and exc.headers:
        response.headers.update(exc.headers)
    return response


async def _not_found(_request: Request, _exc: Exception) -> JSONResponse:
    return error_response(ApiError(404, NOT_FOUND))


async def _changed(_request: Request, _exc: Exception) -> JSONResponse:
    return error_response(ApiError(409, CHANGED))


def _route_of(request: Request) -> str:
    """The declared path of the request's route, never the path as it was sent. FastAPI 0.164 keeps an included router's
    routes without their prefix, and install() gives every router of the API the one prefix /api."""
    path: str = getattr(request.scope.get("route"), "path", "")
    if not path:
        return "a page"
    return path if path.startswith("/api/") or not request.url.path.startswith("/api/") else f"/api{path}"


async def _failed(request: Request, exc: Exception) -> JSONResponse:
    """Anything an endpoint raised that no handler maps: logged with its traceback, answered without its text. It runs
    outside the edge middleware (Starlette's outermost layer), so it adds the security headers itself."""
    try:
        raise exc
    except Exception:  # noqa: BLE001 (re-raised only to log its traceback; the answer never echoes it)
        log.exception("api_failed", engine="E4", method=request.method, path=request.url.path)
    state = state_of(request)
    state.failed_requests = (state.failed_requests[0] + 1, f"{request.method} {_route_of(request)}")
    response = error_response(ApiError(500, INTERNAL))
    response.headers.update(dict((*SECURITY_HEADERS, NO_STORE)))
    return response


# --- files ----------------------------------------------------------------------------------------------------------

def read_kept(data_dir: Path, parts: Sequence[str], cap: int) -> tuple[bytes, bool] | None:
    """The file at data_dir/parts: at most cap bytes and whether it held more (at most cap + 1 are read). None when it
    is missing, or when it or a folder above it, below data_dir, is a link (a junction on Windows) or not what it
    should be: a program's output is never read through a link (section 19). parts are built of integers and fixed
    names; on POSIX the last open also refuses a link (O_NOFOLLOW) and never blocks on a FIFO (O_NONBLOCK). Any other
    OSError is raised."""
    path = data_dir
    for n, part in enumerate(parts):
        path = path / part
        try:
            found = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(found.st_mode) or getattr(found, "st_file_attributes", 0) & _REPARSE:
            return None
        if not (stat.S_ISREG(found.st_mode) if n == len(parts) - 1 else stat.S_ISDIR(found.st_mode)):
            return None
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY)
    except (FileNotFoundError, NotADirectoryError):
        return None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return None
        data = file.read(cap + 1)
    return data[:cap], len(data) > cap


def _text(kept: tuple[bytes, bool] | None) -> tuple[str, bool]:
    if kept is None:
        return "", False
    return kept[0].decode("utf-8", "replace"), kept[1]


# --- POST /api/jobs ---------------------------------------------------------------------------------------------------

router = APIRouter()


class _Slot:
    """One request's python_ml slot, held from the first file byte to the end of submit()."""

    def __init__(self, slots: MlSlots, user_id: str) -> None:
        self._slots = slots
        self._user_id = user_id
        self.held = False

    def take(self) -> bool:
        self.held = self._slots.take(self._user_id)
        return self.held

    def release(self) -> None:
        if self.held:
            self._slots.release(self._user_id)
            self.held = False


def parse_int(text: str | None, field: str) -> int | None:
    """A form integer, strictly: None when absent or empty; E2's 400 text for anything but an optional minus and 1
    to 18 digits (so no value reaches the database past bigint)."""
    if text is None or text == "":
        return None
    if not INTEGER.fullmatch(text):
        raise ApiError(400, "must be an integer", field)
    return int(text)


def _decide(state: E4State, user: User, slot: _Slot, fields: dict[str, str]) -> Caps:
    """The checks before the first file byte (section 19, D-207, D-208), in this order: the type is given; a student's
    benchmark type 403; a sitting 404 (E2 has them since E2-8, E4-8 serves them); a student's problem that is not
    in the bank 404, as an unknown one (E2's 400 texts would tell); the active job's 409; a python_ml slot, else
    503. Returns the type's caps."""
    workload_type = fields.get("workload_type") or ""
    if not workload_type:
        raise ApiError(400, "is required", "workload_type")
    student = user.role not in STAFF
    if student and workload_type in BENCHMARK_TYPES:
        raise ApiError(403, STAFF_ONLY_TYPE, "workload_type")
    if fields.get("sitting_id"):
        raise ApiError(404, DOES_NOT_EXIST, "sitting_id")
    problem_id = parse_int(fields.get("problem_id"), "problem_id")
    if problem_id is not None and student and not _in_bank(problem_id):
        raise ApiError(404, DOES_NOT_EXIST, "problem_id")
    active = engines().e2.active_job(user, workload_type)
    if active is not None:
        raise ApiError(409, f"job {active} is still running", job_id=active)  # E2's text
    caps = caps_for(workload_type, state.config)
    if workload_type == ML:
        if shutil.disk_usage(state.config.data_dir).free < caps.source_bytes + DISK_SPARE_BYTES:
            raise ApiError(507, DISK_FULL)  # before a byte of an archive of up to 1 GiB is written
        if not slot.take():
            raise ApiError(503, ML_BUSY, retry_after_s=ML_RETRY_AFTER_S)
    return caps


def _in_bank(problem_id: int) -> bool:
    with tx("E4") as t:
        row = t.execute(_IS_BANK, (problem_id,)).fetchone()
    return row is not None and bool(row[0])


def _submit_request(fields: dict[str, str], source_name: str, inputs: Sequence[Path], run_max_inputs: int
                    ) -> SubmitRequest:
    """SubmitRequest from the text fields: integers parsed strictly, absent or empty ones None (E2 then takes the
    profile, D-165); input_k with sample_k in k order. Never a sitting_id: until E4-8 _decide() refuses one."""
    for k in range(len(inputs) + 1, run_max_inputs + 1):
        if fields.get(f"sample_{k}"):
            raise ApiError(400, f"has no input_{k}", f"sample_{k}")
    runs = tuple(RunInput(path, parse_int(fields.get(f"sample_{k}"), f"sample_{k}"))
                 for k, path in enumerate(inputs, 1))
    return SubmitRequest(fields["workload_type"], parse_int(fields.get("cpu_millicores"), "cpu_millicores"),
                         parse_int(fields.get("ram_mib"), "ram_mib"), parse_int(fields.get("vram_mib"), "vram_mib"),
                         parse_int(fields.get("time_limit_s"), "time_limit_s"),
                         parse_int(fields.get("problem_id"), "problem_id"), source_name=source_name, inputs=runs,
                         ml_profile=fields.get("ml_profile") or None)


@router.post("/jobs", status_code=201)
def submit_job(request: Request, caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]) -> Response:
    """POST /api/jobs (section 17): the token (the dependency), a student's rate, one of UPLOADS_MAX upload permits,
    the text fields, the checks before any file byte, the spooled files, then e2.submit(); every spool file removed
    whatever happens. A refusal made while the body was still being read closes the connection, so its rest is never
    read. A full disk under E2's payload writes answers 507, as under the spool's."""
    user = signed_in(caller)
    state = state_of(request)
    spool = Spool(state.config.data_dir / "spool")
    slot = _Slot(state.ml_slots, user.user_id)
    entered = permitted = read = submitted = False
    try:
        if user.role not in STAFF:
            state.rate.enter(user.user_id)
            entered = True
        permitted = state.uploads.acquire(blocking=False)
        if not permitted:
            raise ApiError(503, UPLOADS_BUSY, retry_after_s=UPLOADS_RETRY_AFTER_S)
        names = tuple(f"input_{k}" for k in range(1, state.config.run_max_inputs + 1))
        upload = read_upload(request, spool, input_names=names, body_cap=state.body_cap, upload_s=state.upload_s,
                             decide=partial(_decide, state, user, slot))
        read = True
        if upload.source is None:
            raise ApiError(400, "is required", "source")
        req = _submit_request(upload.fields, upload.source_name, upload.inputs, state.config.run_max_inputs)
        submitted = True
        try:
            result = engines().e2.submit(user, req, upload.source)
        except OSError as exc:  # E2 removed its payload folder and logged it; a full disk is a 507 (code review)
            mapped = disk_error(exc)
            if mapped is exc:
                raise
            raise mapped from exc
        return JSONResponse({"job_id": result.job_id, "state": result.state, "need_class": result.need_class},
                            status_code=201)
    except ApiError as refusal:
        if refusal.status == 408:
            log.warning("upload_too_slow", engine="E4", user_id=user.user_id, address=caller.address)
        elif not submitted or refusal.status == 507:  # E2 logs its own refusals
            emit = log.debug if refusal.status == 429 else log.info
            emit("upload_refused", engine="E4", user_id=user.user_id, status=refusal.status, field=refusal.field)
        response = error_response(refusal)
        if not read:
            response.headers["Connection"] = "close"
        return response
    finally:
        spool.close()
        slot.release()
        if permitted:
            state.uploads.release()
        if entered:
            state.rate.leave(user.user_id)


# --- reads ------------------------------------------------------------------------------------------------------------

def _may_see(user: User, owner: str) -> bool:
    """Section 19: a student reaches only their own jobs; faculty and administrators see all."""
    return user.role in STAFF or user.user_id == owner


def _given_once(request: Request) -> None:
    """ApiError(400) naming a query parameter given twice: the last would win and the other be dropped in silence."""
    seen: set[str] = set()
    for name, _ in request.query_params.multi_items():
        if name in seen:
            raise ApiError(400, "is given twice", name)
        seen.add(name)


JobId = Annotated[int, PathParam(ge=1, le=MAX_ID)]
ProblemId = Annotated[int, PathParam(ge=1, le=MAX_ID)]


@router.get("/jobs")
def list_jobs(request: Request, caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)],
              want: Annotated[JobPage, Query()]) -> list[dict[str, object]]:
    """The caller's jobs, or every job for staff, that match the filters given (joblog.py), newest first, JOBS_PAGE a
    page before the job_id given."""
    user = signed_in(caller)
    _given_once(request)
    if want.owner == "all" and user.role not in STAFF:
        raise ApiError(403, ALL_JOBS_STAFF_ONLY, "owner")
    with tx("E4") as t:
        rows = read_jobs(t, user, want.owner == "all", want, want.before, JOBS_PAGE)
    return [schemas.job_summary(row) for row in rows]


@router.get("/jobs.csv")
def export_jobs(request: Request, caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)],
                want: Annotated[JobFilter, Query()]) -> Response:
    """Every job that the filters match, as a CSV file (D-326): one export at a time, the next 503 with Retry-After
    before it reads anything; more than EXPORT_MAX jobs is a 400 (D-323). Each is logged: who, which filters, how
    many."""
    user = signed_in(caller)
    _given_once(request)
    exports = state_of(request).exports
    if not exports.acquire(blocking=False):
        raise ApiError(503, EXPORT_BUSY, retry_after_s=EXPORT_RETRY_AFTER_S)
    try:
        made = joblog.export(user, want, joblog.server_zone())
    finally:
        exports.release()
    log.info("jobs_exported", engine="E4", user_id=user.user_id, rows=made.rows,
             filters=want.model_dump(mode="json", exclude_none=True))
    return Response(made.data, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="jobs.csv"'})


@router.get("/jobs/{job_id}")
def get_job(job_id: JobId, request: Request,
            caller: Annotated[Caller, access(RouteClass.EVALUATION, ANYONE)]) -> dict[str, object]:
    """A job with its history, attempts, case verdicts and its latest attempt's compile log (plan 10.2); 404 for an
    unknown id and another student's alike."""
    user = signed_in(caller)
    with tx("E4") as t:
        row = t.execute(_JOB, (job_id,)).fetchone()
        if row is None or not _may_see(user, row[1]):
            raise ApiError(404, NOT_FOUND)
        history = t.execute(_HISTORY, (job_id,)).fetchall()
        attempts = t.execute(_ATTEMPTS, (job_id,)).fetchall()
        cases = t.execute(_CASES, (job_id,)).fetchall()
    compile_log, cut = "", False
    if attempts and attempts[-1][2] is not None:  # started: before that the folder may be an older database's (D-150)
        compile_log, cut = _text(read_kept(state_of(request).config.data_dir,
                                           ("runs", str(job_id), f"a{attempts[-1][1]}", "compile.txt"),
                                           COMPILE_LOG_MAX))
    return schemas.job_detail(row, history, attempts, cases, compile_log, cut)


@router.get("/jobs/{job_id}/run")
def get_run(job_id: JobId, request: Request,
            caller: Annotated[Caller, access(RouteClass.EVALUATION, ANYONE)]) -> Response:
    """result.json of section 7 (D-214) of the job's latest attempt, as E1 wrote it, once that attempt has started
    (D-150: before that the folder may be an older database's). 404 for an unknown or another student's job, a
    Submit, an attempt not started, and a result the bound of D-215 removed ("no longer kept", never a 500)."""
    user = signed_in(caller)
    with tx("E4") as t:
        row = t.execute(_RUN, (job_id,)).fetchone()
    if row is None or not _may_see(user, row[0]):
        raise ApiError(404, NOT_FOUND)
    _, type_code, job_state, attempt_no, started_at = row
    if type_code == CODE_EVAL:
        raise ApiError(404, NO_RUN_RESULT)
    if attempt_no is None or started_at is None:
        raise ApiError(404, NO_RESULT_YET)
    config = state_of(request).config
    kept = read_kept(config.data_dir, ("runs", str(job_id), f"a{attempt_no}", "result.json"), result_max(config))
    if kept is None:
        raise ApiError(404, NO_LONGER_KEPT if job_state in ENDED else NO_RESULT_YET)
    data, cut = kept
    if cut:
        log.error("result_too_large", engine="E4", job_id=job_id, attempt_no=attempt_no)
        raise ApiError(500, INTERNAL)
    return Response(content=data, media_type="application/json")


@router.post("/jobs/{job_id}/cancel", status_code=202)
def cancel_job(job_id: JobId, request: Request,
               caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]) -> dict[str, object]:
    """Cancel (plan 10.2, FR-10), its owner or an administrator only, another student's job 404 as an unknown one;
    a student's cancels at the rate of their POSTs. An ended job 409 at once; a queued or admitted one through
    e2.cancel_queued() (D-122: one being admitted 409, try again), with at most E2_CALLS_MAX such calls inside E2's
    lock at once, else 503; an allocated, running or released one, or one that moved on meanwhile, through
    e1.cancel(), which answers 409 with job_id until X-1 (D-212). E2's lock is never taken for a job E2 cannot
    cancel (security review of E4-3). A rejudge has the student as its user but is the teacher's, who stops it with
    e2.cancel_rejudge(): 403 for the student, who would else keep the marks that wrong cases gave."""
    user = signed_in(caller)
    state = state_of(request)
    with tx("E4") as t:
        row = t.execute(_OWNER_STATE, (job_id,)).fetchone()
    if row is None or not _may_see(user, row[0]):
        raise ApiError(404, NOT_FOUND)
    if row[0] != user.user_id and user.role != "administrator":
        raise ApiError(403, OWNER_OR_ADMINISTRATOR)
    if row[2] is not None and user.role != "administrator":
        raise ApiError(403, REJUDGE_STAYS)
    limited = user.role not in STAFF
    if limited:
        state.cancel_rate.enter(user.user_id)
    try:
        current = row[1]
        if current in ("queued", "admitted"):
            if not state.e2_calls.acquire(blocking=False):
                raise ApiError(503, UPLOADS_BUSY, retry_after_s=UPLOADS_RETRY_AFTER_S)
            try:
                cancelled = engines().e2.cancel_queued(job_id, user.user_id)
            except IllegalTransition:
                raise ApiError(409, BEING_ADMITTED, job_id=job_id) from None
            except NotFound:
                raise ApiError(404, NOT_FOUND) from None
            finally:
                state.e2_calls.release()
            if cancelled:
                return {"job_id": job_id, "state": "cancelled"}
            with tx("E4") as t:
                now = t.execute(_OWNER_STATE, (job_id,)).fetchone()
            if now is None:
                raise ApiError(404, NOT_FOUND)
            current = now[1]
        if current in ENDED:
            raise ApiError(409, ALREADY_ENDED, job_id=job_id)
        engines().e1.cancel(job_id, user.user_id)
        return {"job_id": job_id, "state": "cancelling"}
    finally:
        if limited:
            state.cancel_rate.leave(user.user_id)


@router.get("/problems/{problem_id}")
def get_problem(problem_id: ProblemId, request: Request,
                caller: Annotated[Caller, access(RouteClass.EVALUATION, ANYONE)]) -> dict[str, object]:
    """A problem's statement, samples, limits, tags and difficulty (section 6): a bank problem for anyone, a private
    one for staff (inside its sitting from E4-8); 404 otherwise, as an unknown id. statement.md and each sample are
    cut at their caps, with a flag."""
    user = signed_in(caller)
    with tx("E4") as t:
        row = t.execute(_PROBLEM, (problem_id,)).fetchone()
        if row is None or (row[5] != "bank" and user.role not in STAFF):
            raise ApiError(404, NOT_FOUND)
        tags = [tag for (tag,) in t.execute(_TAGS, (problem_id,)).fetchall()]
    data_dir = state_of(request).config.data_dir
    folder = ("problems", str(problem_id))
    statement, statement_cut = _text(read_kept(data_dir, (*folder, "statement.md"), STATEMENT_MAX))
    samples: list[dict[str, object]] = []
    for n in range(1, SAMPLES_MAX + 1):
        given = read_kept(data_dir, (*folder, "samples", f"{n}.in"), SAMPLE_MAX)
        wanted = read_kept(data_dir, (*folder, "samples", f"{n}.out"), SAMPLE_MAX)
        if given is None or wanted is None:
            continue
        (text_in, cut_in), (text_out, cut_out) = _text(given), _text(wanted)
        samples.append({"n": n, "input": text_in, "input_truncated": cut_in, "output": text_out,
                        "output_truncated": cut_out})
    return {"problem_id": row[0], "title": row[1], "time_limit_ms": row[2], "memory_limit_mib": row[3],
            "difficulty": row[4], "tags": tags, "statement": statement, "statement_truncated": statement_cut,
            "samples": samples}


@router.get("/resources")
def get_resources(caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]) -> list[dict[str, object]]:
    signed_in(caller)
    with tx("E4") as t:
        rows = t.execute(_RESOURCES).fetchall()
    return [schemas.resource(row) for row in rows]


@router.get("/queue")
def get_queue(request: Request, caller: Annotated[Caller, access(RouteClass.BLOCKED, ANYONE)]
              ) -> list[dict[str, object]]:
    """The queue in the order the next cycles try it (D-126), from the shared view; another user's user_id and name
    hidden from a student."""
    user = signed_in(caller)
    state = state_of(request)
    entries = state.queue.get()
    now = state.clock.time()
    staff = user.role in STAFF
    return [schemas.queue_entry(entry, name, n, now, staff or entry.user_id == user.user_id)
            for n, (entry, name) in enumerate(entries, 1)]


@router.put("/admin/policy")
def put_policy(body: schemas.PolicyBody,
               caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, str]:
    user = signed_in(caller)
    engines().e2.set_policy(body.policy)
    log.info("policy_set", engine="E4", user_id=user.user_id, policy=body.policy)
    return {"policy": body.policy}


@router.post("/admin/resume")
def post_resume(request: Request,
                caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, bool]:
    """Ends a pause of admission (D-360), once E1 says that programs can start: 409 in the runner's words until then, and
    admission stays paused. E1 is asked before E2 and outside its lock, since Docker may hang; one request at a time asks,
    any other gets 503. When nothing is paused, nothing is asked or changed."""
    user, state = signed_in(caller), state_of(request)
    if not state.resuming.acquire(blocking=False):
        raise ApiError(503, RESUME_BUSY, retry_after_s=RESUME_RETRY_AFTER_S)
    try:
        admission = engines().e2.admission_state()
        if admission.paused:
            try:
                engines().e1.check_sandboxes()
            except ApiError as refused:
                log.warning("resume_refused", engine="E4", user_id=user.user_id, reason=admission.reason,
                            error=refused.error)
                raise
            engines().e2.resume_admission()
            log.info("resumed_by", engine="E4", user_id=user.user_id, reason=admission.reason)
    finally:
        state.resuming.release()
    return {"paused": False}


@router.get("/admin/status")
def get_status(request: Request, caller: Annotated[Caller, access(RouteClass.BLOCKED, STAFF)]) -> dict[str, object]:
    """E2's admission state (D-196: paused and its reason, the breaker's pause among them, D-216; the policy; the job
    in doubt; the ages of E2's lock and of the last cycle), the counts of queued and running jobs, the watchdog's age
    and the whole list of alerts, which a page whose live line was taken gets here only (C-1c)."""
    signed_in(caller)
    admission = engines().e2.admission_state()
    with tx("E4") as t:
        row = t.execute(_COUNTS).fetchone()
    queued, running = (0, 0) if row is None else (row[0], row[1])
    hub = state_of(request).hub
    return schemas.status(admission, queued, running, hub.watchdog_age(), hub.alerts.snapshot())


@router.get("/admin/workers")
def get_workers(request: Request,
                caller: Annotated[Caller, access(RouteClass.BLOCKED, ADMINISTRATORS)]) -> dict[str, object]:
    """The heartbeats (FR-12) for the administrator's console: the workers alive and those lost in the last hour, each
    with its silence, and the silence after which a worker is lost."""
    signed_in(caller)
    with tx("E4") as t:
        rows = t.execute(WORKERS, (WORKERS_MAX,)).fetchall()
    return {"lost_after_s": state_of(request).config.lost_after_s, "workers": [schemas.worker(row) for row in rows]}

