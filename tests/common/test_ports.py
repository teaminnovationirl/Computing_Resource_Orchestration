"""ports.py, the shared types and the stubs of tests/stubs.py (plan 5.3, 5.4, 5.6 and 12.2).
Each docstring names the bug the test catches."""
from __future__ import annotations

import inspect
import typing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from app.common import ports
from app.common.db import tx
from app.common.ports import E1Port, E2Port, E3Port, E4Port, engines
from app.common.types import (AlreadyReleased, Committed, Limits, Refused, Released, Snapshot, SubmitRequest, User,
                              Vector)
from tests.helpers import TempDb
from tests.stubs import StubE1, StubE2, StubE3, StubE4

PAIRS = [(E1Port, StubE1), (E2Port, StubE2), (E3Port, StubE3), (E4Port, StubE4)]
LIMITS = Limits(cpu_millicores=1000, ram_mib=512, gpu_index=None, time_limit_s=5)
ID, OPENS = UUID(int=1), datetime(2027, 1, 15, 10, tzinfo=UTC)
CALLS: dict[str, tuple[object, ...]] = {  # one valid argument list for every port method
    "dispatch": (1042, 5, LIMITS, "payloads/1042"), "stop": (1042,), "cancel": (1042, "01FE24BCS901"),
    "check_sandboxes": (), "publish_problems": ([12], "FAC001"),
    "submit": (User("01FE24BCS901", "student"), SubmitRequest("cpu_bound", 1000, 512, 0, 5), Path("spool/prog")),
    "capacity_changed": (), "requeue": (1042,), "cancel_queued": (1042, "01FE24BCS901"),
    "pause_admission": ("host health",), "resume_admission": (), "set_policy": ("need",), "queue_view": (),
    "admission_state": (), "active_job": (User("01FE24BCS901", "student"), "code_run"),
    "join": (User("01FE24BCS901", "student"), 7, "a" * 64, "10.0.0.5"), "start": (User("01FE24BCS901", "student"), 8),
    "end_sitting": (1, "FAC001"), "bind": (1, "a" * 64), "record_flags": (1, {"tab": 1, "blur": 0, "paste": 0}),
    "extend": (7, 600, "FAC001", ID), "give_time_back": (7, "FAC001", ID), "end_now": (7, "FAC001", ID),
    "undo_end_now": (7, "FAC001", ID), "reschedule": (7, OPENS, OPENS + timedelta(hours=1), "FAC001", ID),
    "cancel_evaluation": (7, "FAC001", ID), "lock_sitting": (1, "FAC001", ID), "unlock_sitting": (1, "FAC001", ID),
    "move": (1, "FAC001", ID), "reopen": (1, "FAC001", ID), "announce": (7, "Use long long.", "FAC001", ID),
    "release_evaluation": (7, None, True, "FAC001", ID), "record_publication": (7, "FAC001"),
    "rejudge": (7, 12, "FAC001", ID), "cancel_rejudge": (7, 12, "FAC001", ID),
    "snapshot": (), "allocate": (1042, Vector(1000, 512)), "release": (1042,),
    "heartbeat": (7,), "register_worker": (7,), "close_worker": (7,), "reopen_worker": (7,),
    "publish": ({"type": "job_state"},), "sittings_ended": (["01FE24BCS901"],),
}


def _methods(protocol: type) -> list[str]:
    return sorted(name for name, value in vars(protocol).items()
                  if inspect.isfunction(value) and not name.startswith("_"))


@pytest.mark.parametrize("protocol, stub", PAIRS)
def test_every_stub_matches_its_port(protocol: type, stub: type):
    """Catches a stub that drifts from its port (a renamed parameter, another return type): the
    engine tests would pass against a contract that the real engine does not have."""
    names = _methods(protocol)
    assert names and set(names) <= set(CALLS), names
    for name in names:
        expected, actual = inspect.signature(getattr(protocol, name)), inspect.signature(getattr(stub, name))
        assert [(p.name, p.kind, p.default) for p in expected.parameters.values()] == \
               [(p.name, p.kind, p.default) for p in actual.parameters.values()], name
        assert typing.get_type_hints(getattr(protocol, name)) == typing.get_type_hints(getattr(stub, name)), name


def test_every_stub_call_inside_a_transaction_is_refused(db: TempDb):
    """Catches an engine that calls another engine or pushes an event while its transaction holds
    locks (invariant 3): the stubs refuse it as the real engines will, long before slice C-1."""
    stubs = db.stubs
    for (protocol, _), target in zip(PAIRS, (stubs.e1, stubs.e2, stubs.e3, stubs.e4), strict=True):
        for name in _methods(protocol):
            with tx("E2"):
                with pytest.raises(RuntimeError, match="inside an open transaction"):
                    getattr(target, name)(*CALLS[name])
        assert target.calls == [], target
    with tx("E2"):
        with pytest.raises(RuntimeError, match="inside an open transaction"):
            stubs.hub.publish({"type": "job_state"})
    assert stubs.hub.events == []


def test_stubs_keep_the_port_contracts(db: TempDb):
    """Catches stubs that hide cases the engines must handle: a second release is ALREADY_RELEASED
    (invariant 4), allocate returns only what was scripted, close_worker is True once per attempt
    until reopen_worker gives it back (D-222), a published event reaches the hub, and install_stubs()
    installs what it returns."""
    e1, e3, e4 = db.stubs.e1, db.stubs.e3, db.stubs.e4
    assert engines().e3 is e3
    assert e3.snapshot() == Snapshot(cpu_free=28800, ram_free=117964, gpu_free={0: 14745, 1: 14745})
    e3.allocate_results += [Committed(allocation_id=5, gpu_index=None), Refused(reason="no capacity")]
    assert e3.allocate(1042, Vector(1000, 512)) == Committed(5, None)
    assert e3.allocate(1043, Vector(1000, 512)) == Refused("no capacity")
    with pytest.raises(AssertionError, match="no result scripted"):
        e3.allocate(1044, Vector(1000, 512))
    assert [e3.release(1042), e3.release(1042)] == [Released(5), AlreadyReleased()]
    assert [e4.close_worker(7), e4.close_worker(7)] == [True, False]
    assert [e4.reopen_worker(7), e4.reopen_worker(7), e4.close_worker(7)] == [True, False, True]
    e4.publish({"type": "job_state", "job_id": 1042})
    assert db.stubs.hub.events == [{"type": "job_state", "job_id": 1042}]
    assert [e1.dispatch(1042, 5, LIMITS, "payloads/1042"), e1.dispatch(1043, 6, LIMITS, "payloads/1043")] == [1, 2]
    assert e1.calls[0] == ("dispatch", (1042, 5, LIMITS, "payloads/1042"))


def test_engines_before_install_fails_loudly(monkeypatch: pytest.MonkeyPatch):
    """Catches engines() handing out None before main.py or a test installed the engines."""
    monkeypatch.setattr(ports, "_installed", None)
    with pytest.raises(RuntimeError, match="install"):
        engines()


def test_snapshot_fits_needs_one_gpu_with_all_the_vram():
    """Catches VRAM summed across GPUs (a job runs on one GPU), and an off-by-one on CPU or RAM."""
    free = Snapshot(cpu_free=1000, ram_free=512, gpu_free={0: 8000, 1: 8000})
    assert free.fits(Vector(1000, 512)) and free.fits(Vector(1000, 512, 8000))
    assert not free.fits(Vector(1000, 512, 10000))
    assert not free.fits(Vector(1001, 512)) and not free.fits(Vector(1000, 513))
    assert Snapshot(1000, 512, {}).fits(Vector(1000, 512)) and not Snapshot(1000, 512, {}).fits(Vector(1, 64, 1))
