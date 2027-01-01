"""POST /api/jobs's body (PRODUCT_SPEC sections 4, 7, 17 and 19; slice E4-3): the token, the rate and the checks
before any file byte (focus 4), the caps, the spool's names and its removal, and the per-student rate."""
from __future__ import annotations

import errno
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from app.common.clock import FakeClock
from app.common.errors import ApiError
from app.common.types import RunInput, SubmitRequest, SubmitResult, User
from app.config import Config
from app.e2_scheduling import service as e2_service
from app.e4_monitoring import api, uploads
from app.e4_monitoring.auth import Auth
from app.e4_monitoring.uploads import IN_FLIGHT, RATE_BURST, RATE_SWEEP_S, MlSlots, RateLimit, Spool
from tests.e4.support import (CHEAP_DUMMY, bearer, drive, login, make_account, multipart, session_for,
                              split_at_first_file)
from tests.helpers import make_problem

RACES = 100
SOURCE = b"print(int(input()) * 2)\n"


@pytest.fixture
def student(client) -> tuple[str, str]:
    user_id, password = make_account("student")
    return user_id, login(client, user_id, password)


@pytest.fixture
def faculty(client) -> tuple[str, str]:
    user_id, password = make_account("faculty")
    return user_id, login(client, user_id, password)


def _spool_files(data_dir: Path) -> list[str]:
    return sorted(p.name for p in (data_dir / "spool").iterdir())


def _post(app, token: str | None, fields: list[tuple[str, str]], files: list[tuple[str, str, bytes]],
          *, pieces: int = 1, chunk: int = 0, **kwargs: Any):
    """POST /api/jobs through the ASGI driver: the body split right after the first file part's headers, the rest in
    pieces of chunk bytes (one piece when chunk is 0)."""
    content_type, body = multipart(fields, files)
    head, rest = split_at_first_file(body)
    tail = [rest[i:i + chunk] for i in range(0, len(rest), chunk)] if chunk else [rest]
    headers = [("content-type", content_type), ("content-length", str(len(body)))]
    if token is not None:
        headers.append(("authorization", f"Bearer {token}"))
    return drive(app, "POST", "/api/jobs", headers=headers, chunks=[head, *tail], **kwargs)


def test_no_token_and_a_spent_rate_pull_no_byte_of_the_body(app, data_dir, student, db):
    """Catches a body read (a 1 GiB upload spooled) before the caller is known or allowed (focus 4)."""
    anonymous = _post(app, None, [("workload_type", "code_eval")], [("source", "a.py", SOURCE)])
    assert anonymous.status == 401 and anonymous.pulled == 0
    db.stubs.e2.submit_results = [SubmitResult(1042 + n, "queued", 3) for n in range(RATE_BURST)]
    for _ in range(RATE_BURST):
        assert _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)]).status == 201
    limited = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    assert limited.status == 429 and limited.pulled == 0 and limited.headers["retry-after"] == "2"
    assert _spool_files(data_dir) == []


def test_refusals_before_the_first_file_byte_pull_no_file_chunk(app, data_dir, student, db, clock):
    """Catches active_job() or the checks of section 19 run after the source is read (focus 4): each refusal pulls
    only the chunk that ends with the first file part's headers, writes nothing and never reaches submit(). The
    clock moves 2 s between requests, the student's rate (each refused request spends its token too)."""
    private = make_problem()
    cases = [
        ([("workload_type", "cpu_bound")], 403, {"error": api.STAFF_ONLY_TYPE, "field": "workload_type"}),
        ([("workload_type", "code_eval"), ("sitting_id", "5")], 404, {"error": "does not exist", "field": "sitting_id"}),
        ([("workload_type", "code_eval"), ("problem_id", str(private))], 404,
         {"error": "does not exist", "field": "problem_id"}),
    ]
    for fields, status, body in cases:
        clock.advance(2.0)
        reply = _post(app, student[1], fields, [("source", "a.py", SOURCE)], chunk=4)
        assert (reply.status, reply.json(), reply.pulled) == (status, body, 1), fields
    db.stubs.e2.active = 1042
    clock.advance(2.0)
    busy = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)], chunk=4)
    assert (busy.status, busy.json(), busy.pulled) == (409, {"error": "job 1042 is still running", "job_id": 1042}, 1)
    assert busy.headers["connection"] == "close"
    assert [name for name, _ in db.stubs.e2.calls] == ["active_job"]
    assert _spool_files(data_dir) == []


def test_python_ml_past_its_slots_is_503_before_any_file_byte(app, data_dir, student):
    """Catches unbounded python_ml validations (each about 1.1 s of CPU and 100 MiB, D-155) and a wait for a slot."""
    state = api.state_of(app)
    holders = [f"other_{n}" for n in range(api.ML_SLOTS)]
    assert all(state.ml_slots.take(holder) for holder in holders)
    try:
        reply = _post(app, student[1], [("workload_type", "python_ml")], [("source", "a.py", SOURCE)], chunk=4)
    finally:
        for holder in holders:
            state.ml_slots.release(holder)
    assert (reply.status, reply.pulled) == (503, 1) and reply.headers["retry-after"] == "2"
    assert _spool_files(data_dir) == []


def test_python_ml_slots_are_released_after_every_request(app, data_dir, student, db, clock):
    """Catches a slot kept after a submit or after a refusal made once it was taken: two such requests and no student
    could submit python_ml again until a restart (code review of E4-3)."""
    state = api.state_of(app)
    db.stubs.e2.submit_results = [SubmitResult(1042 + n, "queued", 3) for n in range(3)]
    for _ in range(3):
        clock.advance(2.0)
        assert _post(app, student[1], [("workload_type", "python_ml")], [("source", "a.py", SOURCE)]).status == 201
    clock.advance(2.0)
    late = _post(app, student[1], [("workload_type", "python_ml")],
                 [("source", "a.py", SOURCE), ("ml_profile", "", b"cpu")])  # refused after its slot was taken
    assert late.status == 400 and late.json()["field"] == "ml_profile"
    assert state.ml_slots.free == api.ML_SLOTS
    assert _spool_files(data_dir) == []


def test_a_student_holds_at_most_one_python_ml_slot():
    """Catches one student's two trickling uploads taking every slot (code review of E4-3)."""
    slots = MlSlots(2)
    assert slots.take("stu_a") and not slots.take("stu_a") and slots.take("stu_b") and not slots.take("stu_c")
    slots.release("stu_a")
    slots.release("stu_a")  # a second release frees nothing
    assert slots.free == 1 and slots.take("stu_c") and slots.free == 0


def test_the_python_ml_slots_admit_exactly_two_of_ten_at_once():
    """Catches the slots' race: ten requests at once, two each from five students (a Barrier, 100 times), take
    exactly ML_SLOTS slots, never two for one student."""
    with ThreadPoolExecutor(max_workers=10) as pool:
        for _ in range(RACES):
            slots = MlSlots(api.ML_SLOTS)
            barrier = threading.Barrier(10)

            def take(user_id: str, slots: MlSlots = slots, barrier: threading.Barrier = barrier) -> str | None:
                barrier.wait(10)
                return user_id if slots.take(user_id) else None

            taken = [f.result(30) for f in [pool.submit(take, f"stu_{n % 5}") for n in range(10)]]
            winners = [user_id for user_id in taken if user_id is not None]
            assert len(winners) == api.ML_SLOTS and len(set(winners)) == api.ML_SLOTS


class _Fed(uploads.MultipartParser):
    """python-multipart's parser, counting the bytes it is given: its slow path is the expensive operation."""
    fed = [0]

    def write(self, data: bytes) -> int:
        _Fed.fed[0] += len(data)
        return super().write(data)


def test_a_body_of_delimiters_is_refused_before_the_parser_sees_it(app, data_dir, student, monkeypatch):
    """Catches python-multipart's slow path fed at will (security review of E4-3: 344 ms of CPU a MiB of
    "\\r\\n--x\\r" with the boundary x): more delimiters than a request's parts can hold are refused, counted by
    bytes.count before the parser is given the chunk."""
    _Fed.fed[0] = 0
    monkeypatch.setattr(uploads, "MultipartParser", _Fed)
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", b"\r\n--x\r" * 10_000)],
                                   boundary="x")
    head, rest = split_at_first_file(body)
    pieces = [head] + [rest[i:i + 4096] for i in range(0, len(rest), 4096)]
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")], chunks=pieces)
    assert reply.status == 400 and reply.json() == {"error": uploads.NOT_PARSED}
    assert _Fed.fed[0] == len(head) and reply.pulled == 2
    assert _spool_files(data_dir) == []


def test_text_fields_then_an_endless_tail_are_cut_at_the_overhead(app, data_dir, student):
    """Catches a body with no file part read up to the largest upload's cap, 1 GiB (security review of E4-3): before
    the first file part only BODY_OVERHEAD may arrive. The filler comes before the first boundary, where the parser
    skips it, so only that cap can stop it."""
    content_type, body = multipart([("workload_type", "code_run")], [])
    filler = b"\r\n" * 65536
    pieces = [filler] * 40 + [body]  # 5 MiB of filler, where the cap before a file part is 1 MiB
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")], chunks=pieces)
    assert (reply.status, reply.headers.get("connection")) == (413, "close")
    assert reply.pulled <= uploads.BODY_OVERHEAD // len(filler) + 2


@pytest.mark.parametrize(("extra", "status"), [(500, 201), (4096, 413)], ids=["a short epilogue", "a long one"])
def test_after_the_closing_boundary_at_most_1_kib_more(app, data_dir, student, db, extra, status):
    """Catches bytes read on after a body's end (security review of E4-3): at most EPILOGUE_MAX more."""
    db.stubs.e2.submit_results = [SubmitResult(1042, "queued", 3)]
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")],
                  chunks=[body, b"e" * extra])
    assert reply.status == status
    assert _spool_files(data_dir) == []


def test_a_body_in_tiny_messages_is_refused(app, data_dir, student):
    """Catches a body sent a byte at a time, each message an anyio.from_thread round trip (security review of E4-3):
    at most MESSAGES_FREE plus one a MESSAGE_BYTES received."""
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    pieces = [body[i:i + 1] for i in range(len(body))]
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")], chunks=pieces)
    assert reply.status == 400 and reply.json() == {"error": uploads.TOO_FRAGMENTED}
    assert reply.pulled == uploads.MESSAGES_FREE + 1
    assert _spool_files(data_dir) == []


def test_python_ml_without_room_for_its_archive_is_507_before_any_file_byte(app, data_dir, student, monkeypatch):
    """Catches a 1 GiB archive written until the disk is full, perhaps the database's (security review of E4-3): a
    python_ml upload needs its cap and DISK_SPARE_BYTES free first."""
    state = api.state_of(app)
    monkeypatch.setattr(api.shutil, "disk_usage", lambda _path: SimpleNamespace(free=api.DISK_SPARE_BYTES))
    reply = _post(app, student[1], [("workload_type", "python_ml")], [("source", "a.py", SOURCE)], chunk=4)
    assert (reply.status, reply.json(), reply.pulled) == (507, {"error": uploads.DISK_FULL}, 1)
    assert state.ml_slots.free == api.ML_SLOTS and _spool_files(data_dir) == []


def test_past_uploads_max_bodies_being_read_a_post_is_503_before_any_byte(app, data_dir, student, db):
    """Catches slow uploads holding every request thread (code review of E4-3): past UPLOADS_MAX bodies being read
    at once, a POST answers 503 with Retry-After before it reads a byte."""
    state = api.state_of(app)
    assert state.uploads.free == api.UPLOADS_MAX
    held = [state.uploads.acquire(blocking=False) for _ in range(api.UPLOADS_MAX)]
    assert all(held) and state.uploads.free == 0
    try:
        busy = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    finally:
        for _ in held:
            state.uploads.release()
    assert (busy.status, busy.pulled, busy.headers["retry-after"]) == (503, 0, "1")
    db.stubs.e2.submit_results = [SubmitResult(1042, "queued", 3)]
    assert _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)]).status == 201
    assert _spool_files(data_dir) == [] and state.uploads.free == api.UPLOADS_MAX


class _Counting:
    """A spool file that counts the bytes written to it."""

    def __init__(self, file: Any, written: list[int]) -> None:
        self._file, self._written = file, written

    def write(self, data: bytes) -> int:
        self._written[0] += len(data)
        return self._file.write(data)

    def close(self) -> None:
        self._file.close()


@pytest.mark.parametrize(("name", "cap", "text"), [
    ("source", 65536, "must be 1 to 65536 bytes"),
    ("input_1", 1048576, "must be at most 1048576 bytes"),
])
def test_a_file_over_its_cap_writes_at_most_cap_plus_one_byte(app, data_dir, student, monkeypatch, name, cap, text):
    """Catches an upload read to its end, or written whole, before it is refused (focus 4)."""
    written = [0]
    real_open = Spool.open

    def counting(spool: Spool):
        path, file = real_open(spool)
        return path, _Counting(file, written)

    monkeypatch.setattr(Spool, "open", counting)
    files = [("source", "a.py", b"x" * (cap + 50_000))] if name == "source" else \
        [("source", "a.py", SOURCE), ("input_1", "1.in", b"7" * (cap + 50_000))]
    reply = _post(app, student[1], [("workload_type", "code_run")], files, chunk=4096)
    assert reply.status == 400 and reply.json() == {"error": text, "field": name}
    source_bytes = 0 if name == "source" else len(SOURCE)
    assert written[0] == source_bytes + cap + 1
    assert reply.pulled <= 1 + (source_bytes + cap + 1) // 4096 + 3
    assert _spool_files(data_dir) == []


def test_spool_files_get_server_names_and_are_gone_after_submit_returns(app, data_dir, student, db):
    """Catches the user's file name used on disk (D-76) and spool files left after an accepted submit."""
    db.stubs.e2.submit_results = [SubmitResult(1042, "queued", 3)]
    reply = _post(app, student[1], [("workload_type", "code_run"), ("sample_2", "1")],
                  [("source", "../../evil.py", SOURCE), ("input_1", "a.in", b"3\n"), ("input_2", "b.in", b"4\n")])
    assert reply.status == 201 and reply.json() == {"job_id": 1042, "state": "queued", "need_class": 3}
    [(_, (user, req, source))] = [c for c in db.stubs.e2.calls if c[0] == "submit"]
    assert user == User(student[0], "student") and req.source_name == "../../evil.py"
    assert req.workload_type == "code_run" and req.sitting_id is None
    assert [i.sample for i in req.inputs] == [None, 1]
    for path in [source, *(i.path for i in req.inputs)]:
        assert re.fullmatch(r"[0-9a-f]{32}", path.name) and path.parent == data_dir / "spool"
    assert _spool_files(data_dir) == []


@pytest.mark.parametrize(("raised", "status"), [
    (ApiError(400, "must be UTF-8 text", "source"), 400),
    (ApiError(409, "job 7 is still running", job_id=7), 409),
    (ApiError(503, "the server is busy: try again", retry_after_s=2), 503),
    (ValueError("a caller bug"), 500),
    (RuntimeError("the database is down"), 500),
], ids=["400", "409", "503", "ValueError", "RuntimeError"])
def test_spool_files_are_gone_after_submit_raises(app, data_dir, student, db, raised, status):
    """Catches a spool file kept after submit() refuses or fails (focus 4)."""
    db.stubs.e2.submit_results = [raised]
    reply = _post(app, student[1], [("workload_type", "code_run")],
                  [("source", "a.py", SOURCE), ("input_1", "a.in", b"3\n")])
    assert reply.status == status
    assert _spool_files(data_dir) == []


def test_the_real_e2_moves_the_spooled_run_into_its_payload(client, app, seeded_e2, data_dir):
    """Catches a spool file passed open (os.replace fails on Windows), inputs out of order, and a spool left after
    the real submit() moved what it accepted."""
    user_id, password = make_account("student")
    token = login(client, user_id, password)
    reply = _post(app, token, [("workload_type", "code_run"), ("sample_1", "")],
                  [("source", "prog.py", SOURCE), ("input_1", "1.in", b"3\n"), ("input_2", "2.in", b"4\n")])
    assert reply.status == 201, reply.body
    [payload] = [p for p in (data_dir / "payloads").iterdir()]
    assert (payload / "prog.py").read_bytes() == SOURCE
    assert [(payload / "inputs" / f"{k}.in").read_bytes() for k in (1, 2)] == [b"3\n", b"4\n"]
    assert _spool_files(data_dir) == []


@pytest.mark.parametrize("how", ["disconnect", "deadline"])
def test_a_body_cut_off_or_too_slow_leaves_no_spool_file(app, data_dir, student, db, how, json_log):
    """Catches a spool file left by a client that went away, a request thread held for ever by a slow one, and a slow
    one nobody sees (a WARNING names the student, code review of E4-3)."""
    if how == "deadline":
        api.state_of(app).upload_s = 0.2
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", SOURCE * 100)])
    head, rest = split_at_first_file(body)
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")],
                  chunks=[head, rest[:100]], end="hang" if how == "deadline" else "disconnect")
    assert reply.status == (408 if how == "deadline" else 400)
    assert _spool_files(data_dir) == []
    assert not [c for c in db.stubs.e2.calls if c[0] == "submit"]
    slow = [json.loads(line) for line in json_log.read_text(encoding="utf-8").splitlines() if "upload_too_slow" in line]
    assert [(s["level"], s["user_id"]) for s in slow] == ([("WARNING", student[0])] if how == "deadline" else [])


def test_a_full_disk_under_e2s_payload_writes_is_507(app, data_dir, student, db):
    """Catches ENOSPC from submit()'s own writes (its payload folder) answered as a 500 (code review of E4-3), while
    any other OSError stays a 500."""
    db.stubs.e2.submit_results = [OSError(errno.ENOSPC, "No space left on device"), OSError(errno.EACCES, "denied")]
    full = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    assert full.status == 507 and full.json() == {"error": uploads.DISK_FULL}
    other = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    assert other.status == 500
    assert _spool_files(data_dir) == []


def test_a_chunked_body_past_every_cap_is_413_and_closes_the_connection(db, data_dir, clock, checks):
    """Catches the edge middleware's 413 escaping submit_job's handler (code review of E4-3): without Connection:
    close, uvicorn read and threw away the rest of an endless body. Small caps keep the body about 1 MiB."""
    small = Config(data_dir=data_dir, source_max_bytes=1000, stdin_max_bytes=1000, python_ml_upload_max_bytes=1000)
    made = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    api.install(made, small, clock, auth=Auth(small, clock, dummy_hash=CHEAP_DUMMY, check=checks))
    token = session_for(make_account()[0])
    content_type, body = multipart([("workload_type", "code_run")], [])
    tail = b"x" * (api.state_of(made).body_cap + 4 * 65536)  # an epilogue: before the checks only the caps stop it
    pieces = [body] + [tail[i:i + 65536] for i in range(0, len(tail), 65536)]
    reply = drive(made, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                      ("authorization", f"Bearer {token}")], chunks=pieces)
    assert (reply.status, reply.json(), reply.headers.get("connection")) == (413, {"error": uploads.TOO_LARGE},
                                                                               "close")
    assert reply.pulled < len(pieces) and _spool_files(data_dir) == []


def test_a_full_disk_is_507_and_leaves_no_spool_file(app, data_dir, student, monkeypatch):
    """Catches ENOSPC answered as a 500 with its text, or a half-written spool file kept."""
    real_open = Spool.open

    class Full:
        def write(self, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self) -> None:
            pass

    def full(spool: Spool):
        path, file = real_open(spool)
        file.close()
        return path, Full()

    monkeypatch.setattr(Spool, "open", full)
    reply = _post(app, student[1], [("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    assert reply.status == 507 and reply.json() == {"error": uploads.DISK_FULL}
    assert _spool_files(data_dir) == []


def test_content_length_over_the_types_body_is_413_before_any_file_byte(app, student):
    """Catches a large declared body read before it is refused: over every type's cap at once, over its own type's
    cap at the first file part."""
    content_type, body = multipart([("workload_type", "code_eval")], [("source", "a.py", SOURCE)])
    head, rest = split_at_first_file(body)
    huge = api.state_of(app).body_cap + 1
    for declared, pulled in ((huge, 0), (65536 + uploads.BODY_OVERHEAD + 1, 1)):
        reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                         ("content-length", str(declared)),
                                                         ("authorization", f"Bearer {student[1]}")],
                      chunks=[head, rest])
        assert (reply.status, reply.pulled) == (413, pulled)


@pytest.mark.parametrize(("digits", "status"), [("0" * 5000 + "{}", 201), ("9" * 5000, 413)],
                         ids=["5,000 zeros before it", "5,000 nines"])
def test_a_content_length_of_any_number_of_digits_is_read(app, data_dir, student, db, digits, status):
    """Catches int() on a client's digits, which raises past 4,300 of them: a 500 for a valid upload (C-1a's review 2,
    finding 1)."""
    db.stubs.e2.submit_results = [SubmitResult(1042, "queued", 3)]
    content_type, body = multipart([("workload_type", "code_run")], [("source", "a.py", SOURCE)])
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("content-length", digits.format(len(body))),
                                                     ("authorization", f"Bearer {student[1]}")], chunks=[body])
    assert reply.status == status, reply.body
    assert _spool_files(data_dir) == []


@pytest.mark.parametrize(("fields", "files", "field", "error"), [
    ([("workload_type", "code_run")], [("source", "a.py", SOURCE), ("input_2", "2.in", b"1")], "input_2",
     "must follow input_1"),
    ([("workload_type", "code_eval")], [("source", "a.py", SOURCE), ("input_1", "1.in", b"1")],
     "input_1", "must be empty for code_eval"),
    ([("workload_type", "code_run"), ("sample_1", "2")], [("source", "a.py", SOURCE)], "sample_1", "has no input_1"),
    ([("workload_type", "code_run"), ("sample_1", "x")], [("source", "a.py", SOURCE), ("input_1", "1.in", b"1")],
     "sample_1", "must be an integer"),
    ([("workload_type", "code_eval"), ("problem_id", "1e3")], [("source", "a.py", SOURCE)], "problem_id",
     "must be an integer"),
    ([("workload_type", "code_run"), ("ram_mib", " 64")], [("source", "a.py", SOURCE)], "ram_mib",
     "must be an integer"),
    ([("workload_type", "code_run"), ("ml_profile", "g" * 65)], [("source", "a.py", SOURCE)], "ml_profile",
     "must be at most 64 bytes"),
    ([("workload_type", "code_run"), ("workload_type", "code_eval")], [("source", "a.py", SOURCE)], "workload_type",
     "is sent twice"),
    ([("workload_type", "code_run")], [], "source", "is required"),
    ([], [("source", "a.py", SOURCE)], "workload_type", "is required"),
], ids=["an input gap", "inputs for a Submit", "a sample without input", "a sample not a number",
        "a problem_id not a number", "a padded number", "a long field", "a field twice", "no source", "no type"])
def test_a_malformed_request_is_400_naming_its_field(app, data_dir, student, db, fields, files, field, error):
    """Catches a malformed part reaching submit(), failing as a 500, or leaving a spool file."""
    reply = _post(app, student[1], fields, files)
    assert reply.status == 400 and reply.json() == {"error": error, "field": field}, reply.body
    assert not [c for c in db.stubs.e2.calls if c[0] == "submit"]
    assert _spool_files(data_dir) == []


def test_a_text_field_after_a_file_part_or_an_unknown_part_is_400(app, student, clock):
    """Catches fields read after the checks that needed them, and parts nobody reads (lab_session_id among them:
    until E2-8 a student naming an exam session got class 1, D-86's gap; a request names its student's own sitting
    now). The clock moves 2 s between requests, the student's rate."""
    late = _post(app, student[1], [("workload_type", "code_run")],
                 [("source", "a.py", SOURCE)] + [("problem_id", "", b"12")])
    assert late.status == 400 and late.json() == {"error": "must come before the file parts", "field": "problem_id"}
    for name in ("lab_session_id", "inputs", "x" * 40):
        clock.advance(2.0)
        reply = _post(app, student[1], [("workload_type", "code_run"), (name, "7")], [("source", "a.py", SOURCE)])
        assert reply.status == 400 and reply.json() == {"error": "the body has a part this request does not take"}


@pytest.mark.parametrize(("content_type", "body"), [
    ("application/json", b"{}"),
    ("multipart/form-data", b"--x\r\n"),
    ("multipart/form-data; boundary=" + "b" * 71, b"--x\r\n"),
    ("multipart/form-data; boundary=zz", b"not multipart at all"),
], ids=["json", "no boundary", "boundary too long", "no closing boundary"])
def test_a_body_that_is_not_multipart_is_400(app, student, content_type, body):
    """Catches a malformed body failing as a 500."""
    reply = drive(app, "POST", "/api/jobs", headers=[("content-type", content_type),
                                                     ("authorization", f"Bearer {student[1]}")], chunks=[body])
    assert reply.status == 400


def test_staff_are_not_rate_limited(client, faculty, db):
    """Catches the students' rate applied to staff (D-226: X-4+6's benchmark load comes from staff accounts)."""
    db.stubs.e2.submit_results = [SubmitResult(1042 + n, "queued", 3) for n in range(RATE_BURST + 3)]
    content_type, body = multipart([("workload_type", "cpu_bound"), ("cpu_millicores", "100"), ("ram_mib", "64"),
                                    ("time_limit_s", "5")], [("source", "a.py", SOURCE)])
    for _ in range(RATE_BURST + 3):
        reply = client.post("/api/jobs", content=body, headers={"Content-Type": content_type, **bearer(faculty[1])})
        assert reply.status_code == 201, reply.text


def test_the_rate_is_one_per_two_seconds_with_a_burst_of_three():
    """Catches a bucket that never refills, or refills too fast."""
    clock = FakeClock(0.0)
    rate = RateLimit(clock)
    for _ in range(RATE_BURST):
        rate.enter("stu_a")
        rate.leave("stu_a")
    with pytest.raises(ApiError) as refused:
        rate.enter("stu_a")
    assert refused.value.status == 429 and refused.value.retry_after_s == 2
    clock.advance(2.0)
    rate.enter("stu_a")
    rate.enter("stu_b")  # another student's own bucket


def test_a_full_bucket_with_nothing_in_flight_is_forgotten():
    """Catches a per-student entry kept for ever (D-157: every per-user structure is empty again)."""
    clock = FakeClock(0.0)
    rate = RateLimit(clock)
    for user_id in ("stu_a", "stu_b"):
        rate.enter(user_id)
        rate.leave(user_id)
    clock.advance(RATE_SWEEP_S)
    rate.enter("stu_c")
    assert len(rate) == 1


def test_ten_posts_of_one_student_at_once_give_exactly_two_in_flight():
    """Catches the in-flight count's race: ten requests at once (a Barrier, 100 times) must admit exactly two."""
    with ThreadPoolExecutor(max_workers=10) as pool:
        for _ in range(RACES):
            rate = RateLimit(FakeClock(0.0))  # a burst of 3 to spend: only the in-flight limit binds
            barrier = threading.Barrier(10)

            def post(rate: RateLimit = rate, barrier: threading.Barrier = barrier) -> int:
                barrier.wait(10)
                try:
                    rate.enter("stu_a")
                except ApiError as refused:
                    return refused.status
                return 200

            outcomes = sorted(f.result(30) for f in [pool.submit(post) for _ in range(10)])
            assert outcomes == [200] * IN_FLIGHT + [429] * (10 - IN_FLIGHT)


def test_e4s_copies_match_e2(seeded_e2, data_dir):
    """Catches E4's copies of E2's rules drifting apart: the benchmark types and the texts of a file over its cap."""
    assert api.BENCHMARK_TYPES == e2_service.BENCHMARK_TYPES
    caps = api.caps_for("code_run", seeded_e2.config)
    big = data_dir / "spool" / ("a" * 32)
    big.write_bytes(b"x" * (caps.source_bytes + 1))
    with pytest.raises(ApiError) as source:
        seeded_e2.service.submit(User("01FE24BCS901", "student"),
                                 SubmitRequest("code_run", source_name="a.py"), big)
    assert (source.value.field, source.value.error) == ("source", caps.source_text)
    big.write_bytes(SOURCE)
    one = data_dir / "spool" / ("b" * 32)
    one.write_bytes(b"1" * (caps.input_bytes + 1))
    with pytest.raises(ApiError) as entry:
        seeded_e2.service.submit(User("01FE24BCS901", "student"),
                                 SubmitRequest("code_run", source_name="a.py", inputs=(RunInput(one),)), big)
    assert (entry.value.field, entry.value.error) == ("input_1", caps.input_text)
