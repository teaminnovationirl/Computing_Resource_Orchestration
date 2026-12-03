"""The exam-start burst end to end (the owner's Must 1 of 2026-12-02, D-226; slice E4-2).

300 students behind one gateway log in within 10 s, each client retrying a 429 after its Retry-After as the login
page does (C-5a). The app runs as under uvicorn: one event loop and anyio's 40 request threads, the real throttle,
bcrypt slots and database. Each check holds its slot HOLD_S, bcrypt's time at cost 12 on this laptop (0.36 s
measured on 2026-12-02), without spending the CPU, so the test measures the queueing and the retries, not the
laptop's cores (CLAUDE.md, machine limits).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.common.clock import RealClock
from app.e4_monitoring.api import install
from app.e4_monitoring.auth import BUSY, Auth
from tests.e4.support import CHEAP_DUMMY, Checks, call, make_accounts

STUDENTS = 300
ARRIVALS_S = 10.0
DONE_S = 60.0
HOLD_S = 0.4
ADDRESS = "10.0.0.1"


@dataclass
class Client:
    """One student's page: its answers, the busy ones with their Retry-After, and when it got in."""
    status: int = 0
    refusals: list[tuple[str, str | None]] = field(default_factory=list)
    done_s: float = 0.0


async def _burst(app: FastAPI, accounts: list[tuple[str, str]]) -> list[Client]:
    start = time.monotonic()

    async def page(n: int, user_id: str, password: str) -> Client:
        seen = Client()
        await asyncio.sleep(ARRIVALS_S * n / len(accounts))
        body = json.dumps({"user_id": user_id, "password": password}).encode()
        while True:
            reply = await call(app, "POST", "/api/auth/login", headers=[("content-type", "application/json")],
                               chunks=[body], client=(ADDRESS, 40000 + n))
            if reply.status != 429:
                seen.status, seen.done_s = reply.status, time.monotonic() - start
                return seen
            retry_after = reply.headers.get("retry-after")
            seen.refusals.append((reply.json()["error"], retry_after))
            await asyncio.sleep(int(retry_after or "1"))

    return list(await asyncio.gather(*(page(n, *account) for n, account in enumerate(accounts))))


@pytest.mark.slow
def test_300_logins_from_one_address_within_10_s_all_succeed_within_60_s(db, config, json_log: Path):
    """Catches correct logins refused by the throttle behind one gateway (D-226), a busy 429 without its
    Retry-After, a busy wait that never clears, and a success counted as a failure (it would alert)."""
    checks = Checks(hold_s=HOLD_S)
    clock = RealClock()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install(app, config, clock, auth=Auth(config, clock, dummy_hash=CHEAP_DUMMY, check=checks))
    accounts = make_accounts(STUDENTS)
    clients = asyncio.run(_burst(app, accounts))
    refusals = [refusal for client in clients for refusal in client.refusals]
    slowest = max(client.done_s for client in clients)
    print(f"\nlogin burst: {STUDENTS} students, {len(refusals)} busy 429s, at most "
          f"{max(len(c.refusals) for c in clients)} for one student, the last in at {slowest:.1f} s, "
          f"{checks.most} checks at once")
    assert [client.status for client in clients] == [200] * STUDENTS
    assert set(refusals) <= {(BUSY, "1")}, set(refusals)
    assert slowest <= DONE_S
    assert checks.calls == STUDENTS
    assert [e for e in db.stubs.hub.events if e.get("type") == "alert"] == []
    assert "login_failures" not in json_log.read_text(encoding="utf-8")
