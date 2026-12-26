"""Create accounts from a CSV file, or give existing ones new passwords (plan 10.1 and 16.1; slices E4-2 and E4-10).

    python -m scripts.add_users users.csv            create the accounts      (from the repository root)
    python -m scripts.add_users --reset users.csv    new passwords for existing accounts (the demo's, plan 16.1)

The file starts with the header user_id,role,password and holds one account a line. Every row is checked before
anything is hashed or written: a user_id as the users table allows it (3 to 32 letters, digits, dots, dashes or
underscores), the role student, faculty or administrator, a password of 1 to 72 bytes without a NUL character and
other than its user_id, and no user_id twice. A user_id counts in capitals and without spaces around it (D-376), and is
stored so. Accounts that share a password are named in a warning (security review of E4-2). Each password is hashed with bcrypt at cost 12
(BCRYPT_COST, the cost login's dummy check uses); then one tx("E4") writes every account, or none. Creating, a user_id
that already exists, in any spelling, refuses the whole file; with --reset every user_id must exist with the role the file
gives (a role is never changed here), and each account's login sessions and its personal code end. --reset also opens an
account that nobody opened yet or that waits for a teacher, and leaves a blocked one blocked: it is the way back in for a
server whose only administrator forgot the password. Each account gets one row in account_events. The file is staff's own, and still bounded: at
most FILE_MAX_BYTES and ROWS_MAX rows (proposals). Passwords are never printed.

Exit 0 when written; 1 when the database refuses or cannot be reached; 2 for a bad argument, setting or file.
Nothing is written unless the exit is 0. DATABASE_URL is never printed (D-137).
"""
import argparse
import csv
import io
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import bcrypt
import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.common.db import close_pool, init_pool, tx
from app.config import Config
from app.e4_monitoring.accounts import SCRIPT, lock_accounts, record
from app.e4_monitoring.auth import BCRYPT_COST, PASSWORD_MAX_BYTES, ROLES, USER_ID, canonical

FILE_MAX_BYTES: Final = 1048576   # 1 MiB
ROWS_MAX: Final = 2000
HEADER: Final = ["user_id", "role", "password"]
CHECK_S_AT_COST_12: Final = 0.36  # one bcrypt hash at cost 12 on the development laptop, for the estimate printed
EXISTING: Final = 'SELECT user_id FROM users WHERE upper(user_id COLLATE "C") = ANY(%s) ORDER BY user_id LIMIT 1'
INSERT: Final = ("INSERT INTO users (user_id, role, password_hash) "
                 "SELECT * FROM unnest(%s::text[], %s::text[], %s::text[])")
NEW_HASHES: Final = ("UPDATE users SET password_hash = given.password_hash, "
                     "status = CASE WHEN users.status = 'blocked' THEN 'blocked' ELSE 'active' END "
                     "FROM unnest(%s::text[], %s::text[]) AS given (user_id, password_hash) "
                     "WHERE users.user_id = given.user_id")
END_SESSIONS: Final = "DELETE FROM login_sessions WHERE user_id = ANY(%s)"
END_CODES: Final = "DELETE FROM personal_codes WHERE user_id = ANY(%s)"


class UsersError(Exception):
    """The file or the database refuses the accounts. Raised before any write, so nothing changes."""


@dataclass(frozen=True)
class Account:
    user_id: str
    role: str
    password: str = field(repr=False)  # never in a message or a log


def read_accounts(path: Path) -> list[Account]:
    """The accounts of the CSV file at path, every row checked. UsersError naming the first bad line (never a
    password) for a file that is missing, too large, not UTF-8, without the header, or with a bad or repeated row."""
    try:
        with open(path, "rb") as file:
            data = file.read(FILE_MAX_BYTES + 1)
    except OSError as exc:
        raise UsersError(f"cannot read {path}: {exc.strerror}") from None
    if len(data) > FILE_MAX_BYTES:
        raise UsersError(f"{path} is larger than {FILE_MAX_BYTES} bytes")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise UsersError(f"{path} is not UTF-8 text") from None
    rows = csv.reader(io.StringIO(text, newline=""))
    try:
        return _accounts(rows)
    except csv.Error as exc:  # a field past csv's 131,072 characters; its text quotes no field
        raise UsersError(f"line {rows.line_num}: cannot be read as CSV ({exc})") from None


def _accounts(rows: Any) -> list[Account]:
    if next(rows, None) != HEADER:
        raise UsersError(f"line 1 must be the header {','.join(HEADER)}")
    accounts: list[Account] = []
    seen: set[str] = set()
    for row in rows:
        line = rows.line_num
        if not row:
            continue  # a blank line
        if len(accounts) == ROWS_MAX:
            raise UsersError(f"more than {ROWS_MAX} accounts")
        if len(row) != len(HEADER):
            raise UsersError(f"line {line}: expected 3 fields, user_id,role,password")
        user_id, role, password = canonical(row[0]), row[1], row[2]
        if not USER_ID.fullmatch(user_id):
            raise UsersError(f"line {line}: user_id must be 3 to 32 letters, digits, dots, dashes or underscores")
        if user_id in seen:
            raise UsersError(f"line {line}: user {row[0]} appears twice")
        if role not in ROLES:
            raise UsersError(f"line {line}: role must be student, faculty or administrator")
        size = len(password.encode("utf-8"))
        if not 1 <= size <= PASSWORD_MAX_BYTES or "\x00" in password:
            raise UsersError(f"line {line}: the password must be 1 to {PASSWORD_MAX_BYTES} bytes, without NUL")
        if canonical(password) == user_id:
            raise UsersError(f"line {line}: the password must not be the user_id")
        seen.add(user_id)
        accounts.append(Account(user_id, role, password))
    if not accounts:
        raise UsersError("the file holds no account")
    return accounts


def shared_passwords(accounts: list[Account]) -> list[list[str]]:
    """The user_ids of each group of accounts with one password, in file order; the passwords themselves are kept
    nowhere but in the accounts."""
    groups: dict[str, list[str]] = {}
    for account in accounts:
        groups.setdefault(account.password, []).append(account.user_id)
    return [ids for ids in groups.values() if len(ids) > 1]


def hash_accounts(accounts: list[Account], cost: int = BCRYPT_COST) -> list[tuple[str, str, str]]:
    """(user_id, role, bcrypt hash) for each account, in file order: about 0.36 s of CPU each at cost 12."""
    return [(a.user_id, a.role, bcrypt.hashpw(a.password.encode("utf-8"), bcrypt.gensalt(cost)).decode("ascii"))
            for a in accounts]


def write(database_url: str, rows: list[tuple[str, str, str]], *, reset: bool = False) -> list[str]:
    """Every row in one tx("E4") on a pool of one connection, or none. Creating: UsersError when a user_id exists.
    Resetting: UsersError when a user_id does not exist or has another role; the passwords replaced, the accounts opened
    unless they are blocked, and their login sessions and personal codes deleted. rows' IDs are canonical()'s. This process opens and closes the pool, so write() refuses to run where a pool is
    already open (as in the server). Returns the accounts that stay blocked."""
    init_pool(database_url, min_size=1, max_size=1)
    try:
        with tx("E4") as t:
            ids = [row[0] for row in rows]
            if not reset:
                taken = t.execute(EXISTING, (ids,)).fetchone()
                if taken is not None:
                    raise UsersError(f"user {taken[0]} already exists (--reset gives existing accounts new passwords)")
                t.execute(INSERT, (ids, [row[1] for row in rows], [row[2] for row in rows]))
                record(t, "created", ids, SCRIPT)
                return []
            found = {canonical(account.user_id): account for account in lock_accounts(t, ids)}
            for user_id, role, _ in rows:
                if user_id not in found:
                    raise UsersError(f"user {user_id} does not exist")
                if found[user_id].role != role:
                    raise UsersError(f"user {user_id} is {found[user_id].role}, not {role}: --reset changes no role")
            stored = [found[user_id].user_id for user_id in ids]
            t.execute(NEW_HASHES, (stored, [row[2] for row in rows]))
            t.execute(END_SESSIONS, (stored,))
            t.execute(END_CODES, (stored,))
            record(t, "password_reset", stored, SCRIPT)
            return [account.user_id for account in found.values() if account.status == "blocked"]
    finally:
        close_pool()


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, cost: int = BCRYPT_COST) -> int:
    """The command line. cost is bcrypt's, 12 unless a test passes a cheaper one."""
    parser = argparse.ArgumentParser(prog="python -m scripts.add_users",
                                     description="Create accounts from a CSV file of user_id,role,password.")
    parser.add_argument("--reset", action="store_true",
                        help="give existing accounts new passwords (their roles unchanged, their sessions ended)")
    parser.add_argument("csv_file", type=Path, help="the accounts, with the header user_id,role,password")
    args = parser.parse_args(argv)
    try:
        cfg = Config.from_env() if env is None else Config.from_env(env)
    except ValueError as exc:  # a bad setting is a usage error, like a bad argument
        print(f"add_users.py: {exc}", file=sys.stderr)
        return 2
    try:
        database = conninfo_to_dict(cfg.database_url).get("dbname")
    except psycopg.ProgrammingError:  # psycopg may quote the URL, password and all (D-137)
        print("add_users.py: DATABASE_URL is not a valid connection string. Nothing was written.", file=sys.stderr)
        return 2
    try:
        accounts = read_accounts(args.csv_file)
    except UsersError as exc:
        print(f"add_users.py: {exc}. Nothing was written.", file=sys.stderr)
        return 2
    for ids in shared_passwords(accounts):
        print(f"add_users.py: warning: {len(ids)} accounts share one password ({', '.join(ids[:5])}"
              f"{', ...' if len(ids) > 5 else ''})", file=sys.stderr)
    print(f"Hashing {len(accounts)} passwords at cost {cost}: about "
          f"{max(1, round(len(accounts) * CHECK_S_AT_COST_12 * 2 ** (cost - BCRYPT_COST)))} s.")
    rows = hash_accounts(accounts, cost)
    try:
        blocked = write(cfg.database_url, rows, reset=args.reset)
    except UsersError as exc:
        print(f"add_users.py: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    except psycopg.errors.UniqueViolation:  # a user_id written by another process since the check
        print("add_users.py: a user_id of the file was created meanwhile. Nothing was written.", file=sys.stderr)
        return 1
    except psycopg.OperationalError as exc:
        print(f"add_users.py: database {database}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:  # privileges, a constraint: its primary message only, never a row's values
        primary = exc.diag.message_primary or type(exc).__name__
        print(f"add_users.py: database {database}: {primary}. Nothing was written.", file=sys.stderr)
        return 1
    print(f"{'Reset' if args.reset else 'Wrote'} {len(rows)} accounts in the database {database}.")
    if blocked:
        print(f"add_users.py: warning: still blocked, so the new password does not open it yet: {', '.join(blocked)}",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
