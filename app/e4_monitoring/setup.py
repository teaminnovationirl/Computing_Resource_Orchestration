"""The first administrator of a new server (slice E4-10, docs/plans/E4-10.md sections 2 and 3; D-377).

While no administrator can log in, each start makes a setup code, which app/main.py shows in the server's window and
nowhere else: whoever sits at the server claims it on /setup.html. The code lives in this object alone, is good for one
administrator, and is gone with the process. Neither it nor the password is ever logged. The administrators' advisory lock
(accounts.ADMINISTRATORS_KEY) lets one setup, or one end of an administrator's access, decide at a time.
"""
from __future__ import annotations

import secrets
from functools import partial
from typing import Annotated, Final, cast

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from app.common.db import Tx, retrying, tx
from app.common.errors import ApiError
from app.common.logging import log
from app.e4_monitoring.accounts import PERSONAL_CODE, By, hold_administrators, new_code, record, typed_code
from app.e4_monitoring.auth import (PUBLIC, TOKEN_BYTES, Auth, Caller, Login, RouteClass, access, auth_of, logged_in,
                                    new_password, start_session, token_hash, typed_id)
from app.e4_monitoring.classlist import typed_name

DONE: Final = "this server is set up already: log in, or ask its administrator for an account"
WRONG_CODE: Final = "the setup code is wrong: it is in the server's window, and new at each start"
ID_TAKEN: Final = "somebody has this ID already: choose another one"
ANY_ID: Final = "the setup code"  # what a wrong code is counted by, with its address: no user ID, which its sender chooses

_ADMINISTRATOR: Final = "SELECT 1 FROM users WHERE role = 'administrator' AND status = 'active' LIMIT 1"
_MAKE: Final = ("INSERT INTO users (user_id, role, name, status, password_hash) VALUES (%s, 'administrator', %s, 'active', %s) "
                "ON CONFLICT DO NOTHING")


def _has_administrator(t: Tx) -> bool:
    return t.execute(_ADMINISTRATOR).fetchone() is not None


def no_administrator() -> bool:
    """Whether nobody can log in as an administrator."""
    with tx("E4") as t:
        return not _has_administrator(t)


class Setup:
    """The setup of one run of the server: its code, None once there is an administrator."""

    def __init__(self, code: str | None) -> None:
        self._code = code

    @property
    def needed(self) -> bool:
        """Whether this server still waits for its first administrator, from memory: every visitor of the login page asks.
        One made by scripts/add_users.py meanwhile is seen at the next set_up()."""
        return self._code is not None

    def set_up(self, auth: Auth, code: str, user_id: str, name: str, password: str, address: str) -> Login:
        """The first administrator, active and logged in. ApiError: 400 for a field that cannot be; 401 for a wrong code,
        which counts for its address, whatever the ID; 409 when there is an administrator, or somebody has this ID; 429
        while the throttle refuses, or without a place for the hash."""
        expected = self._code
        if expected is None:
            raise ApiError(409, DONE)
        typed, given = typed_id(user_id), typed_code(code, PERSONAL_CODE, "code")
        named, secret = typed_name(name), new_password(password, typed)
        with auth.trial(auth.codes, ANY_ID, address) as seen:
            seen.outcome = secrets.compare_digest(given, expected)
        if not seen.outcome:
            auth.report(seen, None, address, "setup_failed")
            raise ApiError(401, WRONG_CODE)
        hashed, token = auth.hash(secret, address), secrets.token_urlsafe(TOKEN_BYTES)
        first = retrying(partial(_make, typed, named, hashed, token_hash(token), auth.ttl_s, address))
        self._code = None
        if not first:
            raise ApiError(409, DONE)
        log.info("setup_done", engine="E4", user_id=typed, address=address)
        return Login(token, "administrator", typed)


def _make(user_id: str, name: str, hashed: str, token: str, ttl_s: float, address: str) -> bool:
    """False, and nothing written, when there is an administrator already."""
    with tx("E4") as t:
        hold_administrators(t)
        if _has_administrator(t):
            return False
        if t.execute(_MAKE, (user_id, name, hashed)).rowcount == 0:
            raise ApiError(409, ID_TAKEN, "user_id")
        record(t, "created", [user_id], By(user_id, address))
        if not start_session(t, token, user_id, ttl_s, hashed):
            raise RuntimeError("the administrator made a moment ago is not active")
        return True


def new_setup() -> tuple[Setup, str | None]:
    """The setup of a server that starts now, and the line for its window: None when it has an administrator."""
    if not no_administrator():
        return Setup(None), None
    code = new_code(PERSONAL_CODE)
    shown = "-".join(code[n:n + 4] for n in range(0, len(code), 4))
    return Setup(code), f"This server has no administrator yet. Open /setup.html on it and type this code: {shown}"


# --- routes ---------------------------------------------------------------------------------------------------------

class SetupBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str
    user_id: str
    name: str
    password: str


router = APIRouter()


def setup_of(request: Request) -> Setup:
    """The process's Setup, which api.install() keeps on the app and app/main.py replaces at the start."""
    return cast(Setup, request.app.state.setup)


@router.get("/setup")
def setup_needed(request: Request, caller: Annotated[Caller, access(RouteClass.ALWAYS, PUBLIC)]) -> dict[str, bool]:
    return {"needed": setup_of(request).needed}


@router.post("/setup", status_code=201)
def set_up(body: SetupBody, request: Request,
           caller: Annotated[Caller, access(RouteClass.ALWAYS, PUBLIC)]) -> dict[str, str]:
    return logged_in(setup_of(request).set_up(auth_of(request), body.code, body.user_id, body.name, body.password,
                                              caller.address))
