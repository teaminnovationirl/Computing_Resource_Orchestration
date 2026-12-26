"""POST /api/jobs's body, streamed into DATA_DIR/spool, and the per-student request rate (PRODUCT_SPEC sections 4, 7,
17 and 19; slice E4-3).

read_upload() pulls the multipart body from its plain def endpoint one ASGI message at a time and feeds it to
python-multipart's parser, so the body is never held whole: a text field is kept up to FIELD_MAX_BYTES, and a file
part is written to a spool file with a server-made name as it arrives, up to its cap plus one byte (D-76, D-90). Every
text field comes before the first file part. When the first file part's headers end, before any of its bytes is
read, decide() runs the endpoint's checks on the text fields (the 403, the 404s, active_job()'s 409, the python_ml
slot) and returns the caps; a refusal stops the parse, and no further message is pulled. Spool.close() removes every
file it made: after submit() returns or raises, and after every refusal. The whole body must arrive within its
deadline, a bound on a wait like E2's lock wait (D-195), so real time.

RateLimit is section 19's per-user rate as D-226 sets it: a student's Run and Submit requests, 1 per 2 s with a
burst of 3, and 2 in flight; staff are exempt.
"""
from __future__ import annotations

import errno
import math
import re
import secrets
import threading
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Final, cast

import anyio
import anyio.from_thread
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.types import Scope

from app.common.clock import Clock, RealClock
from app.common.errors import ApiError
from app.common.logging import log

FIELD_MAX_BYTES: Final = 64           # a text field
BODY_OVERHEAD: Final = 1048576        # boundaries, part headers and text fields beside the files' caps; the whole
                                      # body's cap until the first file part, since the text fields come first
EPILOGUE_MAX: Final = 1024            # bytes a body may carry after its closing boundary
# python-multipart spends about 2 us of Python on each full "--" + boundary it meets in part data (measured: 344 ms a
# MiB of "\r\n--x\r"), so a body may hold at most its parts' delimiters and the closing one, counted with bytes.count
# before the parser sees a chunk (security review of E4-3)
DELIMITERS_SPARE: Final = 2
# A body in a great many tiny messages costs an anyio.from_thread round trip each: at most this many plus one per
# MESSAGE_BYTES received (security review of E4-3; a real client's messages hold hundreds of bytes or more)
MESSAGES_FREE: Final = 64
MESSAGE_BYTES: Final = 512
UPLOAD_S: Final = 120.0               # the whole body must arrive within this
BOUNDARY_MAX: Final = 70              # RFC 2046
TEXT_FIELDS: Final = ("workload_type", "problem_id", "sitting_id", "ml_profile", "cpu_millicores", "ram_mib",
                      "vram_mib", "time_limit_s")
SOURCE: Final = "source"
DISK_FULL_ERRNOS: Final = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})
NOT_MULTIPART: Final = "the body must be multipart/form-data with a boundary"
NOT_PARSED: Final = "the body is not valid multipart/form-data"
TOO_FRAGMENTED: Final = "the body arrives in too many pieces"
TOO_LARGE: Final = "the request is too large"
TOO_SLOW: Final = "the upload took too long"
CUT_OFF: Final = "the upload was cut off"
DISK_FULL: Final = "the server's disk is full: try again later"
SPOOL_NAME: Final = re.compile(r"[0-9a-f]{32}")
_REAL: Final = RealClock()
RATE_PER_S: Final = 0.5               # a student's Run and Submit requests: 1 per 2 s,
RATE_BURST: Final = 3                 # a burst of 3,
IN_FLIGHT: Final = 2                  # 2 at once (section 19, D-226)
RATE_KEYS_MAX: Final = 10_000
RATE_SWEEP_S: Final = 60.0            # how often the buckets that are full again are forgotten
RATE_LIMITED: Final = "too many requests: wait and try again"


def is_upload(scope: Scope) -> bool:
    """Whether an HTTP request is POST /api/jobs, the one route that takes files: the edge middleware gives its body
    the largest upload's cap (api.py), and the edge its long deadline (app/edge.py)."""
    return scope["method"] == "POST" and scope["path"] == "/api/jobs"


class Places(threading.BoundedSemaphore):
    """A number of places for work in progress, which says how many are free (C-1c's uploads_full)."""

    def __init__(self, most: int) -> None:
        super().__init__(most)
        self.most = most

    @property
    def free(self) -> int:
        """Read without the semaphore's lock: a look, not a claim. acquire() decides."""
        return self._value


@dataclass(frozen=True)
class Caps:
    """What one request may upload, decided from its text fields before the first file byte: the source's cap and
    its text when over it (E2's), the inputs it may carry (0 but for code_run) with their cap and text, and the
    whole body's cap."""
    source_bytes: int
    source_text: str
    inputs: int
    input_bytes: int
    input_text: str
    no_inputs_text: str
    body_bytes: int


@dataclass
class Upload:
    """The parsed request: the text fields, the spooled source and its file name as the user gave it (only its
    extension is ever used, by E2), and the spooled inputs, input_1 first."""
    fields: dict[str, str] = field(default_factory=dict)
    source: Path | None = None
    source_name: str = ""
    inputs: list[Path] = field(default_factory=list)


class Spool:
    """The spool files of one request, each in DATA_DIR/spool under secrets.token_hex(16), never the user's name."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.made: list[Path] = []

    def open(self) -> tuple[Path, BinaryIO]:
        path = self.folder / secrets.token_hex(16)
        try:
            file = open(path, "xb")  # a new file only
        except OSError as exc:
            raise disk_error(exc) from exc
        self.made.append(path)
        return path, file

    def close(self) -> None:
        """Removes every file made here that is still there: submit() moved the accepted ones. Never raises."""
        for path in self.made:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.exception("spool_cleanup_failed", engine="E4", path=path.name)
        self.made.clear()


def disk_error(exc: OSError) -> Exception:
    """507 for a full disk (section 17), else the error itself (a 500)."""
    if exc.errno in DISK_FULL_ERRNOS:
        return ApiError(507, DISK_FULL)
    return exc


class _Parse:
    """python-multipart's callbacks for one body."""

    def __init__(self, spool: Spool, upload: Upload, input_names: tuple[str, ...],
                 decide: Callable[[dict[str, str]], Caps], declared: int | None) -> None:
        self.spool = spool
        self.upload = upload
        self.input_names = input_names
        self.sample_names = tuple(f"sample_{k}" for k in range(1, len(input_names) + 1))
        self.decide = decide
        self.declared = declared
        self.caps: Caps | None = None
        self.ended = False
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._disposition = b""
        self._name = ""
        self._text = bytearray()
        self._file: BinaryIO | None = None
        self._cap = 0
        self._over_text = ""
        self._written = 0
        self._seen: set[str] = set()

    def callbacks(self) -> dict[str, Callable[..., None]]:
        return {"on_part_begin": self.part_begin, "on_header_field": self.header_field,
                "on_header_value": self.header_value, "on_header_end": self.header_end,
                "on_headers_finished": self.headers_finished, "on_part_data": self.part_data,
                "on_part_end": self.part_end, "on_end": self.end}

    def part_begin(self) -> None:
        self._disposition = b""
        self._name = ""
        self._text.clear()

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name += data[start:end]

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def header_end(self) -> None:
        if bytes(self._header_name).lower() == b"content-disposition":
            self._disposition = bytes(self._header_value)
        self._header_name.clear()
        self._header_value.clear()

    def headers_finished(self) -> None:
        kind, options = parse_options_header(self._disposition)
        name = options.get(b"name", b"").decode("latin-1")
        if kind != b"form-data" or not name:
            raise ApiError(400, "a part of the body has no name")
        if name not in TEXT_FIELDS and name not in self.sample_names and name != SOURCE \
                and name not in self.input_names:
            raise ApiError(400, "the body has a part this request does not take")
        if name in self._seen:
            raise ApiError(400, "is sent twice", name)
        self._seen.add(name)
        self._name = name
        if name != SOURCE and name not in self.input_names:
            if self.caps is not None:
                raise ApiError(400, "must come before the file parts", name)
            return
        if self.caps is None:
            self.caps = self.decide(dict(self.upload.fields))  # the checks before any file byte
            if self.declared is not None and self.declared > self.caps.body_bytes:
                raise ApiError(413, TOO_LARGE)
        if name == SOURCE:
            self._cap, self._over_text = self.caps.source_bytes, self.caps.source_text
            self.upload.source_name = options.get(b"filename", b"").decode("utf-8", "replace")
        else:
            k = self.input_names.index(name) + 1
            if k > self.caps.inputs:
                raise ApiError(400, self.caps.no_inputs_text, name)
            if k != len(self.upload.inputs) + 1:
                raise ApiError(400, f"must follow input_{k - 1}", name)
            self._cap, self._over_text = self.caps.input_bytes, self.caps.input_text
        path, self._file = self.spool.open()
        self._written = 0
        if name == SOURCE:
            self.upload.source = path
        else:
            self.upload.inputs.append(path)

    def part_data(self, data: bytes, start: int, end: int) -> None:
        if self._file is None:  # a text field
            if len(self._text) + end - start > FIELD_MAX_BYTES:
                raise ApiError(400, f"must be at most {FIELD_MAX_BYTES} bytes", self._name)
            self._text += data[start:end]
            return
        room = self._cap + 1 - self._written
        piece = data[start:min(end, start + room)]
        try:
            self._file.write(piece)
        except OSError as exc:
            raise disk_error(exc) from exc
        self._written += len(piece)
        if self._written > self._cap:
            raise ApiError(400, self._over_text, self._name)

    def part_end(self) -> None:
        if self._file is not None:
            file, self._file = self._file, None
            try:
                file.close()
            except OSError as exc:
                raise disk_error(exc) from exc
            return
        try:
            self.upload.fields[self._name] = bytes(self._text).decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(400, "must be UTF-8 text", self._name) from None

    def end(self) -> None:
        self.ended = True

    def close_file(self) -> None:
        if self._file is not None:
            file, self._file = self._file, None
            try:
                file.close()
            except OSError:
                log.exception("spool_close_failed", engine="E4")


async def _receive_within(receive: Callable[[], Any], seconds: float) -> MutableMapping[str, Any]:
    with anyio.fail_after(seconds):
        return await receive()


def length_of(digits: str) -> int:
    """A Content-Length's digits as a number, however many there are: int() raises past 4,300, and 5,000 zeros are as good
    as one. Of more than 20 others the first 20 will do: they are past every cap."""
    return int(digits.lstrip("0")[:20] or "0")


def read_upload(request: Request, spool: Spool, *, input_names: tuple[str, ...], body_cap: int, upload_s: float,
                decide: Callable[[dict[str, str]], Caps]) -> Upload:
    """The request's multipart body: text fields kept, file parts spooled (see the module's docstring). ApiError:
    400 for a body that is not multipart/form-data, a part that is unknown, repeated, misplaced, too long or not
    text, a file over its cap (E2's text), a body cut off, more delimiters than its parts can hold, or too many
    messages for its size; 413 when Content-Length or the bytes received pass body_cap, BODY_OVERHEAD before the
    first file part, the caps decide() returned, or EPILOGUE_MAX after the closing boundary; 408 past upload_s; 507
    for a full disk; and what decide() raises. Every byte is looked at once by bytes.count and once by the parser:
    linear, with the parser's slow path (a full delimiter in part data) bounded by the delimiter count. The spool
    files stay for the caller's Spool.close()."""
    kind, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary", b"")
    if kind != b"multipart/form-data" or not 1 <= len(boundary) <= BOUNDARY_MAX:
        raise ApiError(400, NOT_MULTIPART)
    length = request.headers.get("content-length")
    if length is not None and not (length.isascii() and length.isdigit()):
        raise ApiError(400, NOT_PARSED)
    declared = None if length is None else length_of(length)
    if declared is not None and declared > body_cap:
        raise ApiError(413, TOO_LARGE)
    upload = Upload()
    parse = _Parse(spool, upload, input_names, decide, declared)
    parser = MultipartParser(boundary, cast(Any, parse.callbacks()))
    deadline = _REAL.monotonic() + upload_s
    delimiter = b"--" + boundary
    delimiters_max = len(TEXT_FIELDS) + 2 * len(input_names) + 1 + DELIMITERS_SPARE  # every part, closing, spare
    delimiters = messages = received = 0
    tail = b""
    ended_at: int | None = None
    try:
        while True:
            remaining = deadline - _REAL.monotonic()
            if remaining <= 0:
                raise ApiError(408, TOO_SLOW)
            try:
                message = anyio.from_thread.run(_receive_within, request.receive, remaining)
            except TimeoutError:
                raise ApiError(408, TOO_SLOW) from None
            except StarletteHTTPException as refused:  # the edge middleware's count passed its cap
                if refused.status_code == 413:
                    raise ApiError(413, TOO_LARGE) from None  # so the caller closes the connection (code review)
                raise
            if message["type"] != "http.request":
                raise ApiError(400, CUT_OFF)  # the client went away
            chunk: bytes = message.get("body", b"")
            received += len(chunk)
            messages += 1
            if messages > MESSAGES_FREE + received // MESSAGE_BYTES:
                raise ApiError(400, TOO_FRAGMENTED)
            cap = BODY_OVERHEAD if parse.caps is None else min(body_cap, parse.caps.body_bytes)
            if received > cap or (ended_at is not None and received - ended_at > EPILOGUE_MAX):
                raise ApiError(413, TOO_LARGE)
            window = tail + chunk  # a delimiter split between two messages is counted once
            delimiters += window.count(delimiter)
            tail = window[-(len(delimiter) - 1):] if len(delimiter) > 1 else b""
            if delimiters > delimiters_max:
                raise ApiError(400, NOT_PARSED)
            parser.write(chunk)
            if parse.ended and ended_at is None:
                ended_at = received
            if not message.get("more_body", False):
                break
        parser.finalize()
    except MultipartParseError:
        raise ApiError(400, NOT_PARSED) from None
    finally:
        parse.close_file()
    if not parse.ended:
        raise ApiError(400, CUT_OFF)
    if parse.caps is None:
        parse.caps = decide(dict(upload.fields))  # no file part: the checks still run
    return upload


class MlSlots:
    """The python_ml slots (D-155's cost each): at most slots requests read and validate an archive at once, and a
    user holds at most one, so one student's trickling uploads cannot take them all (code review of E4-3). take() never
    waits."""

    def __init__(self, slots: int) -> None:
        self._lock = threading.Lock()
        self._free = slots
        self._holders: set[str] = set()

    def take(self, user_id: str) -> bool:
        with self._lock:
            if self._free == 0 or user_id in self._holders:
                return False
            self._free -= 1
            self._holders.add(user_id)
            return True

    def release(self, user_id: str) -> None:
        with self._lock:
            if user_id in self._holders:
                self._holders.remove(user_id)
                self._free += 1

    @property
    def free(self) -> int:
        with self._lock:
            return self._free


@dataclass
class _Bucket:
    tokens: float
    at: float
    in_flight: int = 0


class RateLimit:
    """Section 19's per-user rate (D-226: students only): a token bucket of RATE_BURST refilled at RATE_PER_S, and at
    most IN_FLIGHT requests at once. In memory: a bucket that is full again with nothing in flight is forgotten at
    the next sweep (at most once every RATE_SWEEP_S, linear) or when the map is full."""

    def __init__(self, clock: Clock, keys_max: int = RATE_KEYS_MAX) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, _Bucket] = {}
        self._keys_max = keys_max
        self._swept_at = clock.monotonic()

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def enter(self, user_id: str) -> None:
        """Counts one request in flight, or raises ApiError 429 with retry_after_s."""
        with self._lock:
            now = self._clock.monotonic()
            if now - self._swept_at >= RATE_SWEEP_S or len(self._buckets) >= self._keys_max:
                self._forget(now)
                self._swept_at = now
            bucket = self._buckets.get(user_id)
            if bucket is None:
                bucket = self._buckets[user_id] = _Bucket(float(RATE_BURST), now)
            bucket.tokens = min(float(RATE_BURST), bucket.tokens + (now - bucket.at) * RATE_PER_S)
            bucket.at = now
            if bucket.in_flight >= IN_FLIGHT:
                raise ApiError(429, RATE_LIMITED, retry_after_s=math.ceil(1 / RATE_PER_S))
            if bucket.tokens < 1:
                raise ApiError(429, RATE_LIMITED, retry_after_s=max(1, math.ceil((1 - bucket.tokens) / RATE_PER_S)))
            bucket.tokens -= 1
            bucket.in_flight += 1

    def leave(self, user_id: str) -> None:
        with self._lock:
            bucket = self._buckets.get(user_id)
            if bucket is not None:
                bucket.in_flight = max(0, bucket.in_flight - 1)

    def _forget(self, now: float) -> None:
        """Drops the buckets that are full again with nothing in flight: linear, at most once every RATE_SWEEP_S, and
        whenever the map is full."""
        for user_id in [u for u, b in self._buckets.items()
                        if b.in_flight == 0 and b.tokens + (now - b.at) * RATE_PER_S >= RATE_BURST]:
            del self._buckets[user_id]
