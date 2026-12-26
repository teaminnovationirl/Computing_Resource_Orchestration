"""Accounts that people open themselves (slice E4-10, docs/plans/E4-10.md; PRODUCT_SPEC section 19, D-374 to D-377).

lock_accounts() is the only place that locks accounts for a change: in one order, and FOR NO KEY UPDATE, since E2 inserts a
job while it holds its own lock and that job's foreign key waits for a FOR UPDATE on its student's row. Every change reads
the account under that lock and decides from what it reads. Who did it, and from where, is one row of account_events in
the same transaction. Neither a password nor a code is ever logged.
"""
from __future__ import annotations

import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal, NamedTuple

from app.common.db import Tx
from app.e4_monitoring.auth import canonical

Kind = Literal["created", "signed_up", "accepted", "refused", "named", "blocked", "unblocked", "code_made", "code_used",
               "password_reset"]  # account_events' CHECK
ADDRESS_MAX: Final = 64            # characters, account_events' CHECK
ALPHABET: Final = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 31: nobody misreads or mishears one of them (D-377)
CLASS_CODE: Final = 8              # characters
PERSONAL_CODE: Final = 12          # a setup code's too

_LOCK: Final = ('SELECT user_id, role, name, status FROM users WHERE upper(user_id COLLATE "C") = ANY(%s) '
                'ORDER BY upper(user_id COLLATE "C") FOR NO KEY UPDATE')
_RECORD: Final = ("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) SELECT e.user_id, %s, e.kind, %s, %s "
                  "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS e (kind, user_id, n) ORDER BY e.n")
_ASKED: Final = ("SELECT DISTINCT ON (user_id) user_id, class_id FROM account_events WHERE kind = 'signed_up' "
                 "AND user_id = ANY(%s) ORDER BY user_id, event_id DESC")


class Account(NamedTuple):
    """An account as it is while its row is locked; user_id is the stored spelling."""
    user_id: str
    role: str
    name: str | None
    status: str


@dataclass(frozen=True)
class By:
    """Who changes an account, and from which address: no actor for a script on the server's own PC."""
    actor_id: str | None
    address: str


SCRIPT: Final = By(None, "server")


def lock_accounts(t: Tx, user_ids: Sequence[str]) -> list[Account]:
    """The accounts of user_ids, in any spelling, locked until t ends, in the order of their IDs; one that does not exist
    is left out. Read anything else that a decision needs in a later statement: this one sees the other tables as they
    were before it waited."""
    return [Account(*row) for row in t.execute(_LOCK, ([canonical(typed) for typed in user_ids],)).fetchall()]


def record_each(t: Tx, events: Iterable[tuple[Kind, str]], by: By, class_id: int | None = None) -> None:
    """One row for each (kind, user_id), in their order, in one statement: user_ids as they are stored."""
    pairs = list(events)
    if pairs:
        t.execute(_RECORD, (by.actor_id, class_id, by.address[:ADDRESS_MAX], [kind for kind, _ in pairs],
                            [user_id for _, user_id in pairs]))


def record(t: Tx, kind: Kind, user_ids: Sequence[str], by: By, class_id: int | None = None) -> None:
    """One event an account, in the order given: user_ids as they are stored."""
    record_each(t, ((kind, user_id) for user_id in user_ids), by, class_id)


def class_asked(t: Tx, user_ids: Sequence[str]) -> dict[str, int]:
    """The class whose code each of user_ids (as stored) used last, for those who ever used one. Read it after their
    accounts are locked, in this statement of its own, so that it is the latest (R1)."""
    return dict(t.execute(_ASKED, (list(user_ids),)).fetchall())


def new_code(length: int) -> str:
    """A class code, a personal code or a setup code."""
    return "".join(secrets.choice(ALPHABET) for _ in range(length))
