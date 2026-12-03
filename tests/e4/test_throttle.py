"""The login throttle (PRODUCT_SPEC section 19 as the owner's answers of D-226 set it; slice E4-2)."""
from __future__ import annotations

import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.common.clock import FakeClock
from app.common.errors import ApiError
from app.e4_monitoring.auth import (ADDRESS_FAILURES, ADDRESS_WINDOW_S, BUSY, CHECKS_AT_ONCE, DELAY_MAX_S,
                                    DELAYED_KEEP_S, FAILURES_PER_KEY, FIRST_DELAY_S, KEY_QUIET_S, LOGIN_FAILED,
                                    THROTTLED, WAITERS_MAX, Attempt, Auth, Throttle, address_key)
from tests.e4.support import CHEAP_DUMMY, Checks, make_account, make_accounts

A, B = "10.0.0.1", "10.0.0.2"
RACES = 100


def _attempt(throttle: Throttle, user_id: str, address: str = A) -> Attempt:
    admitted = throttle.admit(user_id, address)
    assert isinstance(admitted, Attempt), f"{user_id} at {address} refused for {admitted} s"
    return admitted


def _fail(throttle: Throttle, user_id: str, address: str = A) -> int | None:
    """One failed attempt; the address's failures when an alert is due, else None."""
    return throttle.finish(_attempt(throttle, user_id, address), False).alert


def _succeed(throttle: Throttle, user_id: str, address: str = A) -> None:
    throttle.finish(_attempt(throttle, user_id, address), True)


@pytest.fixture
def fake() -> FakeClock:
    return FakeClock(5000.0)


@pytest.fixture
def throttle(fake: FakeClock) -> Throttle:
    return Throttle(fake)


def test_five_failures_then_a_delay_that_doubles_and_a_success_resets_it(throttle: Throttle, fake: FakeClock):
    """Catches a guessing burst at one account that is never stopped, a delay that does not grow, and a success
    that leaves the account delayed."""
    for _ in range(FAILURES_PER_KEY):
        _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) == pytest.approx(FIRST_DELAY_S)
    assert throttle.admit("stu_a", A) == pytest.approx(FIRST_DELAY_S)
    fake.advance(FIRST_DELAY_S - 1)
    assert throttle.refusal("stu_a", A) == pytest.approx(1)
    fake.advance(1)
    _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) == pytest.approx(2 * FIRST_DELAY_S)
    fake.advance(2 * FIRST_DELAY_S)
    _succeed(throttle, "stu_a")
    for _ in range(FAILURES_PER_KEY - 1):
        _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) is None
    _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) == pytest.approx(FIRST_DELAY_S)


def test_the_delay_doubles_up_to_five_minutes(throttle: Throttle, fake: FakeClock):
    """Catches a delay that grows past DELAY_MAX_S: behind one gateway a classmate can start an account's delay, so
    each wait stays short (security review of E4-2)."""
    for _ in range(FAILURES_PER_KEY):
        _fail(throttle, "stu_a")
    waits = []
    for _ in range(5):
        wait = throttle.refusal("stu_a", A)
        assert wait is not None
        waits.append(round(wait))
        fake.advance(wait)
        _fail(throttle, "stu_a")
    assert waits == [60, 120, 240, 300, 300] and DELAY_MAX_S == 300


def test_an_ipv6_address_is_keyed_by_its_64(throttle: Throttle):
    """Catches a throttle a host escapes by taking another address of its /64 (security review of E4-2), and an
    IPv4-mapped address keyed apart from its IPv4 one."""
    for _ in range(FAILURES_PER_KEY):
        _fail(throttle, "stu_a", "2001:db8:1:2::1")
    assert throttle.refusal("stu_a", "2001:db8:1:2:ffff::9") is not None
    assert throttle.refusal("stu_a", "2001:db8:1:3::1") is None
    for _ in range(FAILURES_PER_KEY):
        _fail(throttle, "stu_b", "::ffff:10.0.0.9")
    assert throttle.refusal("stu_b", "10.0.0.9") is not None
    assert address_key("not an address") == "not an address"


def test_a_delay_binds_only_that_account_at_that_address(throttle: Throttle):
    """Catches a key on user_id alone, which lets anyone lock a student out, or on the address alone."""
    for _ in range(FAILURES_PER_KEY):
        _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", B) is None
    assert throttle.refusal("stu_b", A) is None


def test_one_students_failures_never_make_the_lab_wait(throttle: Throttle, fake: FakeClock):
    """Catches the old per-address rule (D-226): after a spray of 25 failures from the lab's gateway, 300 fresh
    accounts still log in from it; only an account that failed from it waits, and only until the window clears."""
    sprayed = [f"stu_s{n}" for n in range(ADDRESS_FAILURES + 5)]
    alerts = [_fail(throttle, user_id) for user_id in sprayed]
    assert [n for n, alert in enumerate(alerts) if alert is not None] == [ADDRESS_FAILURES]
    for n in range(300):
        assert throttle.refusal(f"stu_l{n}", A) is None
        _succeed(throttle, f"stu_l{n}")
    wait = throttle.refusal(sprayed[0], A)
    assert wait is not None and 0 < wait <= ADDRESS_WINDOW_S
    assert throttle.refusal(sprayed[0], B) is None  # the address's rule, not the account's
    fake.advance(ADDRESS_WINDOW_S)
    assert throttle.refusal(sprayed[0], A) is None


def test_the_alert_comes_at_most_once_an_address_a_minute(throttle: Throttle, fake: FakeClock):
    """Catches an alert per failure (a spray would flood the staff page) and an alert that never comes back."""
    alerts = [_fail(throttle, f"stu_s{n}") for n in range(ADDRESS_FAILURES + 31)]
    assert sum(alert is not None for alert in alerts) == 1
    assert alerts[ADDRESS_FAILURES] == ADDRESS_FAILURES + 1
    fake.advance(ADDRESS_WINDOW_S)
    again = [_fail(throttle, f"stu_t{n}") for n in range(ADDRESS_FAILURES + 1)]
    assert [n for n, alert in enumerate(again) if alert is not None] == [ADDRESS_FAILURES]
    assert [_fail(throttle, f"stu_u{n}", B) for n in range(ADDRESS_FAILURES)] == [None] * ADDRESS_FAILURES


def test_attempts_in_progress_count_with_the_failures(throttle: Throttle):
    """Catches a check that counts only finished failures, so that a concurrent burst passes every limit."""
    for _ in range(FAILURES_PER_KEY - 1):
        _fail(throttle, "stu_a")
    running = _attempt(throttle, "stu_a")
    assert throttle.admit("stu_a", A) == pytest.approx(1)
    throttle.finish(running, None)
    _attempt(throttle, "stu_a")
    lab = "10.0.0.3"
    for n in range(ADDRESS_FAILURES - 1):
        _fail(throttle, f"stu_s{n}", lab)
    _fail(throttle, "stu_x", B)  # a failure from elsewhere
    first = _attempt(throttle, "stu_s0", lab)  # failed before: in progress, it fills the address's 20th place
    assert throttle.admit("stu_s1", lab) == pytest.approx(1)
    assert isinstance(throttle.admit("stu_new", lab), Attempt)  # a fresh account is never held by the address
    throttle.finish(first, None)
    _attempt(throttle, "stu_s1", lab)


def test_an_attempt_without_a_verdict_counts_nothing(throttle: Throttle):
    """Catches a server error counted as the student's failure."""
    for _ in range(3 * FAILURES_PER_KEY):
        throttle.finish(_attempt(throttle, "stu_a"), None)
    assert throttle.refusal("stu_a", A) is None


def test_a_quiet_key_is_forgotten_and_a_delayed_one_keeps_its_doubling_for_an_hour(throttle: Throttle,
                                                                                   fake: FakeClock):
    """Catches failures remembered for ever, and a doubling reset by a short pause."""
    for _ in range(FAILURES_PER_KEY - 1):
        _fail(throttle, "stu_a")
    fake.advance(KEY_QUIET_S)
    for _ in range(FAILURES_PER_KEY - 1):
        _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) is None
    _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) == pytest.approx(FIRST_DELAY_S)
    fake.advance(FIRST_DELAY_S + DELAYED_KEEP_S - 1)
    _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) == pytest.approx(2 * FIRST_DELAY_S)
    fake.advance(2 * FIRST_DELAY_S + DELAYED_KEEP_S)
    for _ in range(FAILURES_PER_KEY - 1):
        _fail(throttle, "stu_a")
    assert throttle.refusal("stu_a", A) is None


def test_the_keys_are_bounded_and_the_oldest_goes_first(fake: FakeClock):
    """Catches a throttle that grows with every user_id a spray invents."""
    small = Throttle(fake, keys_max=3)
    for _ in range(FAILURES_PER_KEY):
        _fail(small, "stu_old")
    assert small.refusal("stu_old", A) is not None
    for n in range(3):
        _fail(small, f"stu_n{n}", B)
    assert small.refusal("stu_old", A) is None


# --- through Auth, on the database -----------------------------------------------------------------------------------

def _outcome(auth: Auth, user_id: str, password: str, address: str = A) -> tuple[int, str]:
    try:
        auth.login(user_id, password, address)
    except ApiError as refused:
        return refused.status, refused.error
    return 200, ""


def test_a_concurrent_guessing_burst_at_one_account_runs_exactly_five_checks(db, config, fake: FakeClock):
    """Catches the race of a check made before the failures are counted: 20 guesses at once would all run
    (a Barrier lets them start together, 100 times)."""
    with ThreadPoolExecutor(max_workers=20) as pool:
        for _ in range(RACES):
            checks = Checks()  # waiters_max: the per-account limit is tested here, not the waiter cap
            auth = Auth(config, fake, dummy_hash=CHEAP_DUMMY, check=checks, slot_wait_s=30, waiters_max=20)
            user_id, _ = make_account()
            barrier = threading.Barrier(20)

            def guess(user_id: str = user_id, auth: Auth = auth, barrier: threading.Barrier = barrier
                      ) -> tuple[int, str]:
                barrier.wait(10)
                return _outcome(auth, user_id, "wrong")

            outcomes = sorted(f.result(30) for f in [pool.submit(guess) for _ in range(20)])
            assert checks.calls == FAILURES_PER_KEY
            assert outcomes == sorted([(401, LOGIN_FAILED)] * 5 + [(429, THROTTLED)] * 15)


def test_never_more_than_four_checks_run_at_once(db, config, fake: FakeClock):
    """Catches a semaphore that does not bound bcrypt: 12 logins at once, 100 times, never 5 checks together."""
    checks = Checks(hold_s=0.005)
    auth = Auth(config, fake, dummy_hash=CHEAP_DUMMY, check=checks, slot_wait_s=30)
    accounts = make_accounts(12)
    with ThreadPoolExecutor(max_workers=12) as pool:
        for _ in range(RACES):
            barrier = threading.Barrier(12)

            def log_in(account: tuple[str, str], barrier: threading.Barrier = barrier) -> tuple[int, str]:
                barrier.wait(10)
                return _outcome(auth, *account)

            assert [f.result(30) for f in [pool.submit(log_in, a) for a in accounts]] == [(200, "")] * 12
    assert checks.most == CHECKS_AT_ONCE


def test_a_login_that_finds_no_slot_in_time_is_429_busy_and_counts_nothing(db, config, fake: FakeClock):
    """Catches a login that waits for ever behind a busy bcrypt (40 such requests stop every endpoint), and busy
    answers counted as failures: FAILURES_PER_KEY of them would delay the account (code review of E4-2)."""
    checks = Checks()
    checks.gate = threading.Event()
    auth = Auth(config, fake, dummy_hash=CHEAP_DUMMY, check=checks, checks_at_once=1, slot_wait_s=0.05)
    first, second = make_accounts(2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(_outcome, auth, *first)
        try:
            assert checks.started.wait(10), "the first login never reached its check"
            with pytest.raises(ApiError) as busy:
                auth.login(*second, A)
            more = [_outcome(auth, *second) for _ in range(FAILURES_PER_KEY)]
        finally:
            checks.gate.set()
        assert held.result(30) == (200, "")
    assert busy.value.status == 429 and busy.value.error == BUSY and busy.value.retry_after_s == 1
    assert more == [(429, BUSY)] * FAILURES_PER_KEY
    assert auth.throttle.refusal(second[0], A) is None
    assert _outcome(auth, *second) == (200, "")


def _until(condition, seconds: float = 10.0) -> None:
    """Waits until condition() holds, failing after seconds: a wait on a state, not on luck."""
    done = threading.Event()
    for _ in range(int(seconds * 1000)):
        if condition():
            return
        done.wait(0.001)
    raise AssertionError("the condition never held")


def test_a_flood_of_logins_waits_at_most_eight_at_the_slots(db, config, fake: FakeClock):
    """Catches a login flood that holds every request thread (security review of E4-2): fresh user_ids pass the
    throttle (D-226), so past WAITERS_MAX logins at the slots a login is refused at once, without waiting."""
    checks = Checks()
    checks.gate = threading.Event()
    auth = Auth(config, fake, dummy_hash=CHEAP_DUMMY, check=checks, checks_at_once=1, slot_wait_s=30)
    first = make_account()
    with ThreadPoolExecutor(max_workers=WAITERS_MAX + 2) as pool:
        try:
            held = pool.submit(_outcome, auth, *first)
            assert checks.started.wait(10)
            waiting = [pool.submit(_outcome, auth, f"flood_{n}", "x") for n in range(WAITERS_MAX)]
            _until(lambda: auth.waiting == WAITERS_MAX)
            before = auth.waited
            refused = pool.submit(_outcome, auth, "flood_last", "x")
            assert refused.result(5) == (429, BUSY)
            assert auth.waited == before
        finally:
            checks.gate.set()
        assert held.result(30) == (200, "")
        assert [f.result(60) for f in waiting] == [(401, LOGIN_FAILED)] * WAITERS_MAX


def test_a_known_account_entering_its_delay_is_a_warning(db, config, fake: FakeClock, json_log: Path):
    """Catches a targeted lockout nobody sees (security review of E4-2): when a known account enters its delay a
    WARNING names it; an unknown user_id, perhaps a password typed in the wrong box, is never logged."""
    auth = Auth(config, fake, dummy_hash=CHEAP_DUMMY, check=Checks())
    known, _ = make_account()
    typed = "Typed_Passw0rd_9"
    for user_id in (known, typed):
        assert [_outcome(auth, user_id, "wrong") for _ in range(FAILURES_PER_KEY)] == [(401, LOGIN_FAILED)] * 5
    lines = [json.loads(line) for line in json_log.read_text(encoding="utf-8").splitlines()]
    delayed = [line for line in lines if line["event"] == "login_delayed"]
    assert [(d["level"], d["user_id"], d["delay_s"]) for d in delayed] == [("WARNING", known, FIRST_DELAY_S)]
    assert typed not in json_log.read_text(encoding="utf-8")


def test_a_spray_alerts_staff_once_and_the_lab_still_logs_in(client, db, json_log: Path):
    """Catches a spray nobody sees, an alert per failure, and the old rule that made the whole address wait: after 21
    failed logins from the lab's address, 300 students log in from it."""
    for n in range(ADDRESS_FAILURES + 1):
        reply = client.post("/api/auth/login", json={"user_id": f"guess_{n}_{secrets.token_hex(2)}", "password": "x"})
        assert reply.status_code == 401
    alerts = [e for e in db.stubs.hub.events if e.get("type") == "alert"]
    assert alerts == [{"type": "alert", "kind": "login_failures", "address": A}]
    for user_id, password in make_accounts(300):
        reply = client.post("/api/auth/login", json={"user_id": user_id, "password": password})
        assert reply.status_code == 200, reply.text
    assert [e for e in db.stubs.hub.events if e.get("type") == "alert"] == alerts
    lines = [json.loads(line) for line in json_log.read_text(encoding="utf-8").splitlines()]
    spray = [line for line in lines if line["event"] == "login_failures"]
    assert len(spray) == 1 and spray[0]["level"] == "ERROR" and spray[0]["address"] == A
