"""E4-10's tables (docs/plans/E4-10.md section 1, D-374): users with a name, a state and a password that may be missing;
classes, class_members, personal_codes and account_events, all written by E4. Each CHECK, unique index, foreign key,
trigger and grant with one row it takes and one it refuses, on the demo's orch_test."""
import pytest
from psycopg import sql

HASH = "$2b$12$" + "." * 53
CODE_HASH = "ab" * 32
NEW_USER = "INSERT INTO users (user_id, role, password_hash, name, status) VALUES (%s, %s, %s, %s, %s)"
NEW_CLASS = "INSERT INTO classes (faculty_id, name) VALUES (%s, %s) RETURNING class_id"
MEMBER = "INSERT INTO class_members (class_id, user_id) VALUES (%s, %s)"
CODE = "INSERT INTO personal_codes (user_id, code_hash, expires_at) VALUES (%s, %s, clock_timestamp())"
EVENT = ("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) VALUES (%s, %s, %s, %s, %s) "
         "RETURNING event_id")
STUDENT, OTHER, TEACHER, ADMIN = "01FE24BCS901", "01FE24BCS902", "FAC001", "ADM001"
OF_E4 = ("classes", "class_members", "personal_codes", "account_events")


def new_class(tx, name="5A") -> int:
    return tx.one(NEW_CLASS, (TEACHER, name))[0]


# users ---------------------------------------------------------------------------------------------------------------

def test_a_row_written_as_before_the_slice_is_active_and_has_no_name(owner_tx):
    """The scripts and the tests that name three columns keep working."""
    owner_tx.run("INSERT INTO users (user_id, role, password_hash) VALUES ('01FE24BCS777', 'student', %s)", (HASH,))
    assert owner_tx.one("SELECT name, status FROM users WHERE user_id = '01FE24BCS777'") == (None, "active")


@pytest.mark.parametrize(("status", "password_hash", "ok"), [
    ("new", None, True), ("new", HASH, False),
    ("waiting", HASH, True), ("waiting", None, False),
    ("active", HASH, True), ("active", None, False),
    ("blocked", HASH, True), ("blocked", None, True),  # blocked before anybody set a password, or after
])
def test_a_state_says_whether_there_is_a_password(owner_tx, status, password_hash, ok):
    row = ("01FE24BCS777", "student", password_hash, None, status)
    if ok:
        owner_tx.run(NEW_USER, row)
    else:
        with owner_tx.refused("23514", "users_password_ck"):
            owner_tx.run(NEW_USER, row)


def test_only_the_four_states_exist(owner_tx):
    with owner_tx.refused("23514", "users_status_check"):
        owner_tx.run(NEW_USER, ("01FE24BCS777", "student", HASH, None, "gone"))


@pytest.mark.parametrize("second", ["01fe24bcs034", "01Fe24bCs034"])
def test_one_account_a_user_id_however_it_is_spelled(owner_tx, second):
    owner_tx.run(NEW_USER, ("01FE24BCS034", "student", None, None, "new"))
    with owner_tx.refused("23505", "users_one_spelling_uk"):
        owner_tx.run(NEW_USER, (second, "student", None, None, "new"))


@pytest.mark.parametrize(("name", "ok"), [
    ("A", True), ("x" * 100, True), ("x" * 101, False), ("", False),
    ("Asha Rao", True), (" Asha", False), ("Asha ", False), ("As\tha", False), ("As\nha", False), ("As\x7fha", False),
    ("\u0ca4\u0ccd\u200c\u0c95\u0cc1 \u0c9c\u0ccd\u200d\u0c9e", True),  # Kannada, with both joiners
    ("Jos\u00e9 O'Neil-D'Souza, Jr.", True),
])
def test_a_name_is_1_to_100_characters_on_one_line(owner_tx, name, ok):
    if ok:
        owner_tx.run(NEW_USER, ("01FE24BCS777", "student", None, name, "new"))
    else:
        with owner_tx.refused("23514", "users_name_ck"):
            owner_tx.run(NEW_USER, ("01FE24BCS777", "student", None, name, "new"))


# classes -------------------------------------------------------------------------------------------------------------

def test_a_class_belongs_to_a_teacher_who_stays_one(owner_tx):
    """FA001 and FA002, as for lab sessions and problems (D-375, choice D)."""
    for not_faculty in (STUDENT, ADMIN):
        with owner_tx.refused("FA001"):
            owner_tx.run(NEW_CLASS, (not_faculty, "5A"))
    owner_tx.run(NEW_USER, ("FAC777", "faculty", HASH, "T", "active"))
    (class_id,) = owner_tx.one(NEW_CLASS, ("FAC777", "5A"))
    with owner_tx.refused("FA001"):
        owner_tx.run("UPDATE classes SET faculty_id = %s WHERE class_id = %s", (ADMIN, class_id))
    with owner_tx.refused("FA002"):
        owner_tx.run("UPDATE users SET role = 'administrator' WHERE user_id = 'FAC777'")
    with owner_tx.refused("23503"):
        owner_tx.run("DELETE FROM users WHERE user_id = 'FAC777'")


def test_a_teachers_class_names_differ_and_two_teachers_may_share_one(owner_tx):
    new_class(owner_tx)
    owner_tx.run(NEW_USER, ("FAC777", "faculty", HASH, "T", "active"))
    owner_tx.run(NEW_CLASS, ("FAC777", "5A"))
    with owner_tx.refused("23505", "classes_name_uk"):
        owner_tx.run(NEW_CLASS, (TEACHER, "5A"))


@pytest.mark.parametrize("name", ["", "x" * 101, " 5A", "5A ", "5\nA"])
def test_a_class_name_keeps_the_rule_of_a_persons(owner_tx, name):
    with owner_tx.refused("23514", "classes_name_check"):
        owner_tx.run(NEW_CLASS, (TEACHER, name))


@pytest.mark.parametrize("code", ["ABCD234", "ABCD23456", "abcd2345", "ABCD234O", "ABCD2340", "ABCD2341", "ABCD234I",
                                  "ABCD234L"])
def test_a_class_code_has_8_characters_that_nobody_misreads(owner_tx, code):
    class_id = new_class(owner_tx)
    with owner_tx.refused("23514", "classes_signup_code_check"):
        owner_tx.run("UPDATE classes SET signup_code = %s, signup_ends_at = now() WHERE class_id = %s", (code, class_id))


def test_a_class_code_has_an_end_and_opens_one_class(owner_tx):
    first, second = new_class(owner_tx, "5A"), new_class(owner_tx, "5B")
    opened = "UPDATE classes SET signup_code = %s, signup_ends_at = now() WHERE class_id = %s"
    owner_tx.run(opened, ("ABCD2345", first))
    with owner_tx.refused("23505", "classes_signup_code_key"):
        owner_tx.run(opened, ("ABCD2345", second))
    with owner_tx.refused("23514", "classes_signup_ck"):
        owner_tx.run("UPDATE classes SET signup_ends_at = NULL WHERE class_id = %s", (first,))
    with owner_tx.refused("23514", "classes_signup_ck"):
        owner_tx.run("UPDATE classes SET signup_code = NULL WHERE class_id = %s", (first,))


# class_members -------------------------------------------------------------------------------------------------------

def test_a_class_member_is_a_student_and_stays_one(owner_tx):
    """EV002, by the two functions that E2-8 extends to the roster and the sittings (PRODUCT_SPEC section 16)."""
    class_id = new_class(owner_tx)
    for staff in (TEACHER, ADMIN):
        with owner_tx.refused("EV002"):
            owner_tx.run(MEMBER, (class_id, staff))
    owner_tx.run("UPDATE users SET role = role WHERE user_id = %s", (STUDENT,))
    owner_tx.run(MEMBER, (class_id, STUDENT))
    with owner_tx.refused("EV002"):
        owner_tx.run("UPDATE users SET role = 'faculty' WHERE user_id = %s", (STUDENT,))
    owner_tx.run("UPDATE users SET role = 'faculty' WHERE user_id = %s", (OTHER,))  # in no class
    with owner_tx.conn.transaction(force_rollback=True):  # an empty temp table must not hide the membership
        owner_tx.run("CREATE TEMP TABLE class_members (user_id text)")
        with owner_tx.refused("EV002"):
            owner_tx.run("UPDATE users SET role = 'faculty' WHERE user_id = %s", (STUDENT,))


def test_a_student_is_in_a_class_once_and_in_many_classes(owner_tx):
    first, second = new_class(owner_tx, "5A"), new_class(owner_tx, "5B")
    owner_tx.run(MEMBER, (first, STUDENT))
    owner_tx.run(MEMBER, (second, STUDENT))
    with owner_tx.refused("23505", "class_members_pkey"):
        owner_tx.run(MEMBER, (first, STUDENT))
    with owner_tx.refused("23503", "class_members_class_id_fkey"):
        owner_tx.run(MEMBER, (0, STUDENT))
    with owner_tx.refused("23503", "class_members_user_id_fkey"):
        owner_tx.run("DELETE FROM users WHERE user_id = %s", (STUDENT,))
    owner_tx.run("DELETE FROM classes WHERE class_id = %s", (first,))
    assert owner_tx.all("SELECT class_id FROM class_members WHERE user_id = %s", (STUDENT,)) == [(second,)]


# personal_codes ------------------------------------------------------------------------------------------------------

def test_one_open_code_a_person_and_only_its_hash(owner_tx):
    owner_tx.run(CODE, (STUDENT, CODE_HASH))
    with owner_tx.refused("23505", "personal_codes_pkey"):
        owner_tx.run(CODE, (STUDENT, "cd" * 32))
    with owner_tx.refused("23514", "personal_codes_code_hash_check"):
        owner_tx.run(CODE, (OTHER, "ABCD2345WXYZ"))
    with owner_tx.refused("23503", "personal_codes_user_id_fkey"):
        owner_tx.run(CODE, ("nobody", CODE_HASH))


# account_events ------------------------------------------------------------------------------------------------------

def test_an_event_is_never_changed(owner_tx):
    (event_id,) = owner_tx.one(EVENT, (STUDENT, TEACHER, "code_made", None, "10.0.0.7"))
    with owner_tx.refused("AO001"):
        owner_tx.run("UPDATE account_events SET address = 'x' WHERE event_id = %s", (event_id,))
    with owner_tx.refused("AO001"):
        owner_tx.run("DELETE FROM account_events WHERE event_id = %s", (event_id,))


@pytest.mark.parametrize("kind", ["signed_up", "joined", "left"])
def test_a_sign_up_and_who_joins_or_leaves_name_the_class_and_no_other_event_does(owner_tx, kind):
    class_id = new_class(owner_tx)
    owner_tx.run(EVENT, (STUDENT, STUDENT, kind, class_id, "10.0.0.7"))
    with owner_tx.refused("23514", "account_events_class_ck"):
        owner_tx.run(EVENT, (STUDENT, STUDENT, kind, None, "10.0.0.7"))
    for other in ("created", "accepted", "refused", "named", "blocked", "unblocked", "code_made", "code_used", "password_reset"):
        with owner_tx.refused("23514", "account_events_class_ck"):
            owner_tx.run(EVENT, (STUDENT, TEACHER, other, class_id, "10.0.0.7"))
    with owner_tx.refused("23503", "account_events_class_id_fkey"):
        owner_tx.run("DELETE FROM classes WHERE class_id = %s", (class_id,))


def test_an_event_has_a_known_kind_and_an_address(owner_tx):
    owner_tx.run(EVENT, (STUDENT, None, "created", None, "server"))       # a script on the server's own PC
    owner_tx.run(EVENT, (STUDENT, None, "created", None, "fe80::1%12"))   # an IPv6 zone of Windows, which INET refuses
    with owner_tx.refused("23514", "account_events_kind_check"):
        owner_tx.run(EVENT, (STUDENT, None, "deleted", None, "server"))
    for address in ("", "x" * 65):
        with owner_tx.refused("23514", "account_events_address_check"):
            owner_tx.run(EVENT, (STUDENT, None, "created", None, address))
    for unknown in (("nobody", None), (STUDENT, "nobody")):
        with owner_tx.refused("23503"):
            owner_tx.run(EVENT, (*unknown, "created", None, "server"))
    with owner_tx.refused("23503"):
        owner_tx.run("DELETE FROM users WHERE user_id = %s", (STUDENT,))


# Grants --------------------------------------------------------------------------------------------------------------

def test_e4_alone_writes_the_accounts(app_tx):
    app_tx.role("e4_role")
    (class_id,) = app_tx.one(NEW_CLASS, (TEACHER, "5A"))
    app_tx.run(MEMBER, (class_id, STUDENT))
    app_tx.run(CODE, (STUDENT, CODE_HASH))
    app_tx.run(EVENT, (STUDENT, TEACHER, "code_made", None, "10.0.0.7"))
    app_tx.run("UPDATE classes SET name = '5B' WHERE class_id = %s", (class_id,))
    app_tx.run("DELETE FROM personal_codes WHERE user_id = %s", (STUDENT,))
    app_tx.run("DELETE FROM class_members WHERE class_id = %s", (class_id,))
    with app_tx.refused("42501"):
        app_tx.run("DELETE FROM classes WHERE class_id = %s", (class_id,))  # no route deletes a class
    with app_tx.refused("42501"):
        app_tx.run("DELETE FROM account_events")
    for role in ("e1_role", "e2_role", "e3_role"):
        for statement, values in ((NEW_CLASS, (TEACHER, "5C")), (MEMBER, (class_id, OTHER)), (CODE, (OTHER, CODE_HASH)),
                                  (EVENT, (STUDENT, None, "created", None, "server"))):
            with app_tx.refused("42501"):
                app_tx.role(role)
                app_tx.run(statement, values)
        app_tx.role(role)
        for table in OF_E4:
            app_tx.run(sql.SQL("SELECT 1 FROM {}").format(sql.Identifier(table)))  # reads are open: E2-8 fills its roster from class_members
