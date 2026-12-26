"""One account however its user ID is typed (E4-10, D-376): capitals or not, with spaces around it."""
from __future__ import annotations

import pytest

from app.e4_monitoring.auth import FAILURES_PER_KEY, LOGIN_FAILED, THROTTLED, canonical
from tests.e4.support import bearer, make_person, session_for, store_job

ID = "01FE24BCS034"
SPELLINGS = (ID, "01fe24bcs034", "01Fe24bCs034", " 01FE24BCS034", "01fe24bcs034 \t")
PASSWORD = "a long password"  # noqa: S105 (a test account's)


@pytest.mark.parametrize(("typed", "counted"), [*((typed, ID) for typed in SPELLINGS), ("\u00a0fac001\u00a0", "FAC001"),
                                                ("ad\u017f001", "ad\u017f001")])
def test_a_user_id_counts_in_capitals_without_the_spaces_around_it(typed, counted):
    """Only the letters a to z turn into capitals: Python would make an S of the long s, which no keyboard types."""
    assert canonical(typed) == counted


@pytest.mark.parametrize("stored", [ID, "01fe24bcs034"])
def test_every_spelling_logs_in_to_the_one_account(client, db, stored):
    """Catches a student who typed small letters told that the login failed, and a login that names the account as it was
    typed: the pages compare user IDs with the stored one. An account of before E4-10 keeps its spelling."""
    make_person(stored, password=PASSWORD)
    for typed in SPELLINGS:
        reply = client.post("/api/auth/login", json={"user_id": typed, "password": PASSWORD})
        assert reply.status_code == 200, (typed, reply.text)
        assert reply.json()["user_id"] == stored
        assert client.get("/api/me", headers=bearer(reply.json()["token"])).json()["user_id"] == stored


def test_five_failures_in_five_spellings_start_one_delay(client, db):
    """Catches a throttle that counts the ID as typed: each spelling would be five fresh guesses, 4,096 of them for a USN."""
    make_person(ID, password=PASSWORD)
    assert len(SPELLINGS) == FAILURES_PER_KEY
    for typed in SPELLINGS:
        reply = client.post("/api/auth/login", json={"user_id": typed, "password": "wrong"})
        assert (reply.status_code, reply.json()["error"]) == (401, LOGIN_FAILED)
    reply = client.post("/api/auth/login", json={"user_id": "01FE24bcs034", "password": PASSWORD})
    assert (reply.status_code, reply.json()["error"]) == (429, THROTTLED)


@pytest.mark.parametrize("stored", [ID, "01fe24bcs034"])
def test_the_job_logs_filter_finds_the_jobs_of_every_spelling(client, db, stored):
    make_person(stored, password=PASSWORD)
    job_id = store_job(stored)
    make_person("01FE24BCS035", password=PASSWORD)
    store_job("01FE24BCS035")
    staff = bearer(session_for(make_person("FAC034", "faculty", password=PASSWORD)))
    for typed in SPELLINGS:
        reply = client.get("/api/jobs", params={"owner": "all", "user_id": typed}, headers=staff)
        assert reply.status_code == 200, reply.text
        assert [job["job_id"] for job in reply.json()] == [job_id], typed
        export = client.get("/api/jobs.csv", params={"user_id": typed}, headers=staff)
        assert export.status_code == 200 and f"{job_id},{stored}," in export.text


@pytest.mark.parametrize("stored", ["01FE24BCS034", "01fe24bcs034"])
@pytest.mark.parametrize("listed", ["01FE24BCS034", "01fe24bcs034 ", "\u00a001Fe24bcs034"])
def test_a_class_list_finds_the_one_account_in_every_spelling(client, db, stored, listed):
    """Catches a list in small letters that makes a second account, or answers with a 500 (users_one_spelling_uk)."""
    make_person(stored, name="Asha Rao", password=PASSWORD)
    token = session_for(make_person("FAC001", "faculty", password=PASSWORD))
    class_id = client.post("/api/classes", json={"name": "5A"}, headers=bearer(token)).json()["class_id"]
    done = client.post(f"/api/classes/{class_id}/list", content=f"USN,Name\n{listed},Asha Rao\n".encode(), headers=bearer(token))
    assert (done.status_code, done.json()["added"], done.json()["new_accounts"]) == (200, 1, 0)
    [member] = client.get(f"/api/classes/{class_id}", headers=bearer(token)).json()["members"]
    assert (member["user_id"], member["status"]) == (stored, "active")
