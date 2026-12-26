"""Classes, the class list's import and the single add (E4-10, docs/plans/E4-10.md sections 2, 3 and step 4)."""
from __future__ import annotations

import re
from datetime import datetime

import bcrypt
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.common.db import Tx, tx
from app.e4_monitoring.accounts import By, record
from app.e4_monitoring.classes import CLASS_MAX, CLASSES_MAX, add_members
from app.e4_monitoring.classlist import LIST_MAX_BYTES, Listed
from tests.e4.support import bearer, drive, make_person, session_for
from tests.helpers import TempDb, logged

PASSWORD = "a long password"  # noqa: S105 (a test account's)
CODE = re.compile(r"[A-HJKMNP-Z2-9]{8}")
UNKNOWN = {"error": "not found"}


class People:
    """Two teachers, an administrator and a student, each with a token, and the requests of a teacher's page."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.tokens = {user_id: session_for(make_person(user_id, role, name=f"The {user_id}", password=PASSWORD))
                       for user_id, role in (("FAC001", "faculty"), ("FAC002", "faculty"), ("ADM001", "administrator"),
                                             ("01FE24BCS001", "student"))}

    def __call__(self, method: str, path: str, who: str = "FAC001", **kwargs):
        return self.client.request(method, "/api/classes" + path, headers=bearer(self.tokens[who]), **kwargs)

    def make(self, name: str = "5A", who: str = "FAC001") -> int:
        reply = self("POST", "", who, json={"name": name})
        assert reply.status_code == 201, reply.text
        return reply.json()["class_id"]

    def upload(self, class_id: int, *students: tuple[str, str], who: str = "FAC001"):
        text = "USN,Name\r\n" + "".join(f"{user_id},{name}\r\n" for user_id, name in students)
        return self.send(class_id, text.encode("utf-8-sig"), who)

    def send(self, class_id: int, data: bytes, who: str = "FAC001"):
        return self.client.post(f"/api/classes/{class_id}/list", content=data,
                                headers={**bearer(self.tokens[who]), "Content-Type": "text/csv"})


@pytest.fixture
def people(client: TestClient, db: TempDb) -> People:
    return People(client)


def account(db: TempDb, user_id: str) -> tuple[str, str | None, str, str | None]:
    """(role, name, status, password_hash) as stored."""
    with psycopg.connect(db.owner_url) as conn:
        row = conn.execute("SELECT role, name, status, password_hash FROM users WHERE user_id = %s", (user_id,)).fetchone()
    assert row is not None, f"no account {user_id}"
    return row


def events(db: TempDb, user_id: str) -> list[tuple[str, str | None, str]]:
    with psycopg.connect(db.owner_url) as conn:
        return conn.execute("SELECT kind, actor_id, address FROM account_events WHERE user_id = %s ORDER BY event_id",
                            (user_id,)).fetchall()


def moves(db: TempDb, user_id: str) -> list[tuple[str, int, str | None, str]]:
    """How user_id came into classes and left them: (kind, class_id, actor_id, address)."""
    with psycopg.connect(db.owner_url) as conn:
        return conn.execute("SELECT kind, class_id, actor_id, address FROM account_events WHERE user_id = %s "
                            "AND kind IN ('joined', 'left') ORDER BY event_id", (user_id,)).fetchall()


def members(db: TempDb, class_id: int) -> list[str]:
    with psycopg.connect(db.owner_url) as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM class_members WHERE class_id = %s ORDER BY user_id",
                                               (class_id,))]


def wait_for(user_id: str, class_id: int) -> None:
    """user_id signed up with class_id's code without being on its list."""
    make_person(user_id, status="waiting", password=PASSWORD)
    with tx("E4") as t:
        record(t, "signed_up", [user_id], By(user_id, "10.0.0.9"), class_id)


# --- a class ---------------------------------------------------------------------------------------------------------

def test_a_teacher_makes_a_class_and_reads_it(people: People):
    class_id = people.make("  5th Semester   A ")
    assert people("GET", "").json() == [{
        "class_id": class_id, "name": "5th Semester A", "faculty_id": "FAC001", "faculty_name": "The FAC001",
        "students": 0, "signed_up": 0, "waiting": 0, "signup_ends_at": None}]
    one = people("GET", f"/{class_id}").json()
    assert datetime.fromisoformat(one.pop("server_now")).tzinfo is not None
    assert one == {"class_id": class_id, "name": "5th Semester A", "faculty_id": "FAC001", "faculty_name": "The FAC001",
                   "signup": None, "members": [], "waiting": []}


@pytest.mark.parametrize(("name", "error"), [
    ("", "is missing"), ("   ", "is missing"), ("x" * 101, "has more than 100 characters"),
    ("5\u202eA", "has a character that cannot be shown")])
def test_a_class_needs_a_name_that_can_be_shown(people: People, name, error):
    class_id = people.make()
    for reply in (people("POST", "", json={"name": name}), people("PUT", f"/{class_id}", json={"name": name})):
        assert (reply.status_code, reply.json()) == (400, {"field": "name", "error": error})


def test_a_teachers_classes_have_different_names(people: People):
    """Two teachers may use one name; a teacher may not, or the wrong class gets the list."""
    first, second = people.make("5A"), people.make("5B")
    people.make("5A", "FAC002")
    for reply in (people("POST", "", json={"name": "5A"}), people("PUT", f"/{second}", json={"name": "5A"})):
        assert (reply.status_code, reply.json()) == (409, {"field": "name", "error": "another class of this teacher has that name"})
    assert people("PUT", f"/{second}", json={"name": "5C"}).json() == {"class_id": second, "name": "5C"}
    assert [row["name"] for row in people("GET", "").json()] == ["5A", "5C"]
    assert people("PUT", f"/{first}", json={"name": "5A"}).status_code == 200  # its own name


def test_a_teacher_has_at_most_50_classes(people: People, db):
    assert CLASSES_MAX == 50
    with tx("E4") as t:
        t.execute("INSERT INTO classes (faculty_id, name) SELECT 'FAC001', 'class ' || n FROM generate_series(1, 49) n")
    people.make()
    reply = people("POST", "", json={"name": "one more"})
    assert (reply.status_code, reply.json()) == (409, {"error": "a teacher has at most 50 classes"})
    people.make(who="FAC002")


def test_another_teachers_class_is_not_found(people: People, db):
    """Catches a class reached by its number alone (choice D): the class code, the addresses and the students of every
    other teacher would be open. An administrator reaches every class; a student none."""
    class_id = people.make()
    people.upload(class_id, ("01FE24BCS034", "Asha Rao"))
    requests = [("GET", "", {}), ("PUT", "", {"json": {"name": "mine"}}), ("POST", "/signup", {}),
                ("DELETE", "/signup", {}), ("POST", "/members", {"json": {"user_id": "01FE24BCS035", "name": "R"}}),
                ("DELETE", "/members/01FE24BCS034", {}), ("POST", "/list", {"content": b"01FE24BCS035,R"})]
    for method, path, kwargs in requests:
        foreign = people(method, f"/{class_id}{path}", "FAC002", **kwargs)
        missing = people(method, f"/{class_id + 1000}{path}", **kwargs)
        assert (foreign.status_code, foreign.json()) == (missing.status_code, missing.json()) == (404, UNKNOWN), (method, path)
        assert people(method, f"/{class_id}{path}", "01FE24BCS001", **kwargs).status_code == 403, (method, path)
    assert members(db, class_id) == ["01FE24BCS034"]
    for method, path, kwargs in requests:
        assert people(method, f"/{class_id}{path}", "ADM001", **kwargs).status_code in (200, 204), (method, path)
    assert [row["class_id"] for row in people("GET", "", "ADM001").json()] == [class_id]
    assert people("GET", "", "FAC002").json() == []
    assert people("POST", "", "ADM001", json={"name": "x"}).status_code == 403  # a class is a teacher's


# --- the sign up's code ----------------------------------------------------------------------------------------------

def test_a_class_code_opens_for_two_hours_and_a_new_one_replaces_it(people: People, db):
    class_id = people.make()
    first, second = (people("POST", f"/{class_id}/signup").json() for _ in range(2))
    assert CODE.fullmatch(first["class_code"]) and CODE.fullmatch(second["class_code"])
    assert first["class_code"] != second["class_code"]
    one = people("GET", f"/{class_id}").json()
    assert one["signup"] == second
    left = datetime.fromisoformat(second["ends_at"]) - datetime.fromisoformat(one["server_now"])
    assert 7190 < left.total_seconds() <= 7200
    assert people("GET", "").json()[0]["signup_ends_at"] == second["ends_at"]
    assert people("DELETE", f"/{class_id}/signup").status_code == 204
    assert people("GET", f"/{class_id}").json()["signup"] is None
    assert people("DELETE", f"/{class_id}/signup").status_code == 204  # again: nothing changes


def test_a_code_past_its_end_is_not_shown(people: People, db):
    class_id = people.make()
    people("POST", f"/{class_id}/signup")
    with tx("E4") as t:
        t.execute("UPDATE classes SET signup_ends_at = clock_timestamp() - interval '1 second'")
    assert people("GET", f"/{class_id}").json()["signup"] is None
    assert people("GET", "").json()[0]["signup_ends_at"] is None


# --- the import ------------------------------------------------------------------------------------------------------

def test_a_list_makes_accounts_that_wait_for_their_first_password(people: People, db):
    """Choice A: the roster of an exam can name a student who has not signed up yet."""
    class_id = people.make()
    reply = people.upload(class_id, ("01fe24bcs034", "Asha  Rao"), ("01FE24BCS035", "Ravi K"))
    assert (reply.status_code, reply.json()) == (200, {
        "added": 2, "already": 0, "new_accounts": 2, "accepted": [], "names_kept": [], "not_in_file": [],
        "read_as": "UTF-8"})
    assert account(db, "01FE24BCS034") == ("student", "Asha Rao", "new", None)
    assert events(db, "01FE24BCS034") == [("created", "FAC001", "10.0.0.1"), ("joined", "FAC001", "10.0.0.1")]
    assert people("GET", f"/{class_id}").json()["members"] == [
        {"user_id": "01FE24BCS034", "name": "Asha Rao", "status": "new", "at": None, "address": None},
        {"user_id": "01FE24BCS035", "name": "Ravi K", "status": "new", "at": None, "address": None}]
    assert people("GET", "").json()[0]["students"] == 2


def test_a_second_import_adds_only_the_new_and_takes_nobody_out(people: People, db):
    class_id = people.make()
    people.upload(class_id, ("01FE24BCS034", "Asha Rao"), ("01FE24BCS035", "Ravi K"))
    reply = people.upload(class_id, ("01FE24BCS035", "Ravi Kumar"), ("01FE24BCS036", "Meena"))
    assert reply.json() == {
        "added": 1, "already": 1, "new_accounts": 1, "accepted": [], "names_kept": [],
        "not_in_file": [{"user_id": "01FE24BCS034", "name": "Asha Rao"}], "read_as": "UTF-8"}
    assert members(db, class_id) == ["01FE24BCS034", "01FE24BCS035", "01FE24BCS036"]
    assert account(db, "01FE24BCS035")[1] == "Ravi Kumar"  # nobody has opened the account: the list corrects its name
    assert events(db, "01FE24BCS035") == [("created", "FAC001", "10.0.0.1"), ("joined", "FAC001", "10.0.0.1"),
                                          ("named", "FAC001", "10.0.0.1")]


@pytest.mark.parametrize("status", ["active", "blocked", "waiting"])
@pytest.mark.parametrize("stored", ["01FE24BCS034", "01fe24bcs034"])
def test_an_account_that_exists_keeps_everything_but_gains_the_class(people: People, db, status, stored):
    """Question 2: catches a list of a second teacher that resets a password, unblocks a student, or renames one."""
    make_person(stored, status=status, name="Asha Rao", password=PASSWORD)
    before = account(db, stored)
    class_id = people.make()
    reply = people.upload(class_id, ("01FE24BCS034", "Asha R"))
    assert reply.json() == {
        "added": 1, "already": 0, "new_accounts": 0, "accepted": [],
        "names_kept": [{"user_id": stored, "name": "Asha Rao", "in_file": "Asha R"}], "not_in_file": [],
        "read_as": "UTF-8"}
    assert account(db, stored) == before and members(db, class_id) == [stored]
    assert events(db, stored) == [("joined", "FAC001", "10.0.0.1")]


def test_an_account_without_a_name_gets_the_lists(people: People, db):
    """The accounts that scripts/add_users.py made have none: nothing is lost, so nothing has to be kept."""
    make_person("01FE24BCS034", password=PASSWORD)
    assert people.upload(people.make(), ("01FE24BCS034", "Asha Rao")).json()["names_kept"] == []
    assert account(db, "01FE24BCS034")[1:3] == ("Asha Rao", "active")
    assert events(db, "01FE24BCS034") == [("named", "FAC001", "10.0.0.1"), ("joined", "FAC001", "10.0.0.1")]


def test_a_list_all_in_capitals_differs_in_no_name(people: People, db):
    """Catches an answer with 60 names that differ in their capitals alone, among which nobody finds the wrong one."""
    make_person("01FE24BCS034", name="Asha Rao", password=PASSWORD)
    assert people.upload(people.make(), ("01FE24BCS034", "ASHA RAO")).json()["names_kept"] == []
    assert account(db, "01FE24BCS034")[1] == "Asha Rao"


def add_one(people: People, class_id: int, user_id: str, name: str) -> dict[str, object]:
    reply = people("POST", f"/{class_id}/members", json={"user_id": user_id, "name": name})
    assert reply.status_code == 200, reply.text
    return reply.json()


def add_by_list(people: People, class_id: int, user_id: str, name: str) -> dict[str, object]:
    reply = people.upload(class_id, (user_id, name))
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.mark.parametrize("add", [add_by_list, add_one])
def test_a_list_after_the_sign_up_accepts_who_waits_for_this_class(people: People, client, db, add):
    """R1: catches a class whose list came late, where the teacher has to accept 60 students one by one."""
    class_id = people.make()
    wait_for("01FE24BCS034", class_id)
    assert [row["user_id"] for row in people("GET", f"/{class_id}").json()["waiting"]] == ["01FE24BCS034"]
    said = add(people, class_id, "01fe24bcs034", "Asha Rao")
    assert (said["added"], said["new_accounts"], said["accepted"]) == (1, 0, ["01FE24BCS034"])
    role, name, status, hashed = account(db, "01FE24BCS034")
    assert (role, name, status) == ("student", "Asha Rao", "active")
    assert hashed is not None and bcrypt.checkpw(PASSWORD.encode(), hashed.encode())
    assert client.post("/api/auth/login", json={"user_id": "01FE24BCS034", "password": PASSWORD}).status_code == 200
    assert events(db, "01FE24BCS034") == [("signed_up", "01FE24BCS034", "10.0.0.9"), ("accepted", "FAC001", "10.0.0.1"),
                                          ("joined", "FAC001", "10.0.0.1")]
    one = people("GET", f"/{class_id}").json()
    assert one["waiting"] == [] and [row["status"] for row in one["members"]] == ["active"]


@pytest.mark.parametrize("add", [add_by_list, add_one])
def test_who_waits_for_another_class_becomes_a_member_and_still_waits(people: People, client, db, add):
    """R1: catches a teacher's list that lets in whoever used another teacher's code, whom that teacher has not seen."""
    theirs, mine = people.make("5B", "FAC002"), people.make()
    wait_for("01FE24BCS034", mine)          # tried this class first,
    with tx("E4") as t:                     # was refused, and then used the other class's code: the latest counts
        record(t, "signed_up", ["01FE24BCS034"], By("01FE24BCS034", "10.0.0.9"), theirs)
    said = add(people, mine, "01FE24BCS034", "Asha Rao")
    assert (said["added"], said["accepted"]) == (1, [])
    assert account(db, "01FE24BCS034")[1:3] == ("Asha Rao", "waiting") and members(db, mine) == ["01FE24BCS034"]
    assert client.post("/api/auth/login", json={"user_id": "01FE24BCS034", "password": PASSWORD}).status_code == 403
    assert [row["user_id"] for row in people("GET", f"/{theirs}", "FAC002").json()["waiting"]] == ["01FE24BCS034"]


def test_one_bad_line_writes_nothing(people: People, db):
    class_id = people.make()
    reply = people.upload(class_id, ("01FE24BCS034", "Asha Rao"), ("01FE24BCS035", ""))
    assert (reply.status_code, reply.json()) == (400, {"field": "file",
                                                       "error": "line 3: the name of 01FE24BCS035 is missing"})
    assert members(db, class_id) == []


def test_a_staff_id_is_refused_with_its_line_and_nothing_is_written(people: People, db):
    """Catches a teacher among the students of a class, whom EV002 would answer with a 500."""
    class_id = people.make()
    reply = people.upload(class_id, ("01FE24BCS034", "Asha Rao"), ("fac002", "Colleague"))
    assert (reply.status_code, reply.json()) == (400, {
        "field": "file", "error": "line 3: FAC002 is the ID of a teacher or an administrator"})
    single = people("POST", f"/{class_id}/members", json={"user_id": "ADM001", "name": "x"})
    assert (single.status_code, single.json()) == (400, {
        "field": "user_id", "error": "is the ID of a teacher or an administrator"})
    assert members(db, class_id) == []
    with psycopg.connect(db.owner_url) as conn:
        assert conn.execute("SELECT count(*) FROM users WHERE user_id = '01FE24BCS034'").fetchone() == (0,)


def _many(count: int, first: int = 0) -> list[tuple[str, str]]:
    return [(f"01FE24BCS{n:04d}", f"Student {n}") for n in range(first, first + count)]


def test_a_class_has_at_most_500_students(people: People, db):
    assert CLASS_MAX == 500
    class_id = people.make()
    assert people.upload(class_id, *_many(499)).json()["added"] == 499
    over = people.upload(class_id, *_many(2, first=499))
    assert (over.status_code, over.json()) == (409, {"error": "a class has at most 500 students, and this would make 501"})
    assert people.upload(class_id, *_many(2, first=498)).json()["added"] == 1   # one of the two is in it already
    assert people("POST", f"/{class_id}/members", json={"user_id": "01FE24BCS9999", "name": "x"}).status_code == 409


def test_500_students_cost_as_many_statements_as_one(db, monkeypatch):
    """The hostile input budget (D-156): at most 10 statements an import with the route's own check, whatever its size."""
    make_person("FAC001", "faculty", password=PASSWORD)
    with tx("E4") as t:
        ids = [t.execute("INSERT INTO classes (faculty_id, name) VALUES ('FAC001', %s) RETURNING class_id",
                         (name,)).fetchone() for name in ("5A", "5B")]
    ran: list[int] = []
    real = Tx.execute

    def counting(self: Tx, query, params=None):
        ran[-1] += 1
        return real(self, query, params)

    with tx("E4") as t:  # half of the 500 wait with the class's own code: then every statement of an import runs
        waits = [f"01FE24BCS{n:04d}" for n in range(0, 500, 2)]
        t.execute("INSERT INTO users (user_id, role, password_hash, status) SELECT u, 'student', %s, 'waiting' "
                  "FROM unnest(%s::text[]) u", ("$2b$12$" + "." * 53, waits))
        for (class_id,), asked in zip([row for row in ids if row], (waits[:1], waits[1:]), strict=True):
            record(t, "signed_up", asked, By(None, "10.0.0.9"), class_id)
    with monkeypatch.context() as patched:
        patched.setattr(Tx, "execute", counting)
        for (class_id,), rows in zip([row for row in ids if row], (_many(1), _many(500)), strict=True):
            ran.append(0)
            with tx("E4") as t:
                add_members(t, class_id, [Listed(n, *row) for n, row in enumerate(rows, 2)], By("FAC001", "10.0.0.1"))
    assert ran[0] == ran[1] <= 9
    with psycopg.connect(db.owner_url) as conn:  # and each student has the event of joining
        assert conn.execute("SELECT class_id, count(*) FROM account_events WHERE kind = 'joined' GROUP BY class_id "
                            "ORDER BY class_id").fetchall() == [(row[0], count) for row, count in zip(ids, (1, 500), strict=True)
                                                                if row]


# --- the file on its way ---------------------------------------------------------------------------------------------

def test_the_list_may_have_256_kib_and_no_other_body_may(app, people: People, client):
    class_id = people.make()
    head = b"USN,Name,Notes\r\n01FE24BCS034,Asha,"
    assert LIST_MAX_BYTES == 262_144
    assert people.send(class_id, head + b"x" * (LIST_MAX_BYTES - len(head))).status_code == 400  # read: a cell over csv's cap
    lines = head + b"\r\n" + b",,\r\n" * ((LIST_MAX_BYTES - len(head) - 2) // 4)
    assert people.send(class_id, lines).status_code == 200
    assert people.send(class_id, b"x" * (LIST_MAX_BYTES + 1)).status_code == 413
    big = b'{"name": "' + b"x" * 5000 + b'"}'
    assert people("POST", "", content=big).status_code == 413
    assert people("PUT", f"/{class_id}", content=big).status_code == 413


def test_no_byte_of_the_file_is_read_before_the_token_and_the_role(app, people: People):
    """Catches a stranger who makes the server hold 256 KiB a request, and a student who does."""
    class_id = people.make()
    chunks = [b"x" * 1000] * 5
    for token, status in ((None, 401), (people.tokens["01FE24BCS001"], 403)):
        headers = [] if token is None else [("authorization", f"Bearer {token}")]
        reply = drive(app, "POST", f"/api/classes/{class_id}/list", headers=headers, chunks=chunks)
        assert (reply.status, reply.pulled) == (status, 0)


# --- one student -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("body", "field", "error"), [
    ({"user_id": "TOTAL", "name": "x"}, "user_id", "TOTAL is not a USN: it has no digit"),
    ({"user_id": "", "name": "x"}, "user_id", "the USN is missing"),
    ({"user_id": "01FE24BCS034", "name": " "}, "name", "is missing"),
    ({"user_id": "01FE24BCS034"}, "name", None), ({"user_id": "01FE24BCS034", "name": "x", "role": "faculty"}, "role", None),
])
def test_a_student_who_cannot_be_added_says_why(people: People, body, field, error):
    reply = people("POST", f"/{people.make()}/members", json=body)
    assert reply.status_code == 400 and reply.json()["field"] == field
    assert error is None or reply.json()["error"] == error


def test_a_student_taken_out_keeps_the_account(people: People, db):
    class_id = people.make()
    people.upload(class_id, ("01FE24BCS034", "Asha Rao"))
    assert people("DELETE", f"/{class_id}/members/01fe24bcs034").status_code == 204
    assert members(db, class_id) == [] and account(db, "01FE24BCS034")[2] == "new"
    again = people("DELETE", f"/{class_id}/members/01FE24BCS034")
    assert (again.status_code, again.json()) == (404, UNKNOWN)


@pytest.mark.parametrize("stored", ["01FE24BCS034", "01fe24bcs034"])
def test_who_joins_a_class_or_leaves_it_has_an_event_with_the_class(people: People, db, stored):
    """D-381: being in a class is what lets its teacher read an account and make a code for it. Catches a teacher who puts
    somebody else's student on a list, reads the history and takes the student out, without a trace in that history."""
    make_person(stored, name="Asha Rao", password=PASSWORD)
    first, second = people.make("5A"), people.make("5B")
    add_one(people, first, "01FE24BCS034", "Asha Rao")
    add_one(people, first, "01FE24BCS034", "Asha Rao")  # in it already: nothing happened
    add_by_list(people, second, "01FE24BCS034", "Asha Rao")
    assert people("DELETE", f"/{first}/members/01fe24bcs034", "ADM001").status_code == 204
    assert people("DELETE", f"/{first}/members/01fe24bcs034", "ADM001").status_code == 404
    assert moves(db, stored) == [("joined", first, "FAC001", "10.0.0.1"), ("joined", second, "FAC001", "10.0.0.1"),
                                 ("left", first, "ADM001", "10.0.0.1")]


def test_who_puts_a_student_in_a_class_or_takes_one_out_is_in_the_log(people: People, db, json_log):
    """Being in a class is what lets its teacher read an account and make a code for it: catches one who comes and goes
    without a trace. A list names the accounts there were before; the new ones have an event."""
    class_id = people.make()
    for n in (4, 5):
        make_person(f"01FE24BCS03{n}", name="Asha Rao", password=PASSWORD)
    for _ in range(2):  # the second time the student is in already: nothing happened
        assert people("POST", f"/{class_id}/members", json={"user_id": "01fe24bcs034", "name": "Asha Rao"}).status_code == 200
    assert people("DELETE", f"/{class_id}/members/01fe24bcs034", "ADM001").status_code == 204
    assert people("DELETE", f"/{class_id}/members/01fe24bcs034").status_code == 404
    assert people.upload(class_id, ("01FE24BCS035", "Asha Rao"), ("01FE24BCS036", "Ravi K")).status_code == 200

    def said(event: str) -> list[tuple[object, ...]]:
        return [tuple(line.get(name) for name in ("class_id", "user_id", "actor", "address")) for line in logged(json_log, event)]

    assert said("student_added") == [(class_id, "01FE24BCS034", "FAC001", "10.0.0.1")]
    assert said("student_taken_out") == [(class_id, "01FE24BCS034", "ADM001", "10.0.0.1")]
    [line] = logged(json_log, "class_list")
    assert (line["user_id"], line["address"], line["joined"]) == ("FAC001", "10.0.0.1", ["01FE24BCS035"])


def test_the_page_says_when_and_from_where_each_student_opened_the_account(people: People, db):
    """How a teacher sees that five accounts were opened from one PC."""
    class_id = people.make()
    people.upload(class_id, ("01FE24BCS034", "Asha Rao"), ("01FE24BCS035", "Ravi K"))
    with tx("E4") as t:
        t.execute("UPDATE users SET status = 'active', password_hash = %s WHERE user_id LIKE '01FE24BCS03_'",
                  ("$2b$12$" + "." * 53,))
        record(t, "signed_up", ["01FE24BCS034"], By("01FE24BCS034", "10.0.0.7"), class_id)
        record(t, "named", ["01FE24BCS034"], By("FAC001", "10.0.0.1"))
        record(t, "code_used", ["01FE24BCS035"], By("01FE24BCS035", "10.0.0.8"))
    rows = people("GET", f"/{class_id}").json()["members"]
    assert [(row["user_id"], row["address"], row["at"] is not None) for row in rows] == [
        ("01FE24BCS034", "10.0.0.7", True), ("01FE24BCS035", "10.0.0.8", True)]
    assert people("GET", "").json()[0]["signed_up"] == 2
