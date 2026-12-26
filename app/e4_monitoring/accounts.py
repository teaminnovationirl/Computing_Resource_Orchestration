"""Accounts that people open themselves (slice E4-10, docs/plans/E4-10.md; PRODUCT_SPEC section 19, D-374 to D-377).

lock_accounts() is the only place that locks accounts for a change: in one order, and FOR NO KEY UPDATE, since E2 inserts a
job while it holds its own lock and that job's foreign key waits for a FOR UPDATE on its student's row. Every change reads
the account under that lock and decides from what it reads. Who did it, and from where, is one row of account_events in
the same transaction. Neither a password nor a code is ever logged.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, NamedTuple

from app.common.db import Tx
from app.e4_monitoring.auth import canonical

Kind = Literal["created", "signed_up", "accepted", "refused", "named", "blocked", "unblocked", "code_made", "code_used",
               "password_reset"]  # account_events' CHECK
ADDRESS_MAX: Final = 64            # characters, account_events' CHECK

_LOCK: Final = ('SELECT user_id, role, name, status FROM users WHERE upper(user_id COLLATE "C") = ANY(%s) '
                'ORDER BY upper(user_id COLLATE "C") FOR NO KEY UPDATE')
_RECORD: Final = ("INSERT INTO account_events (user_id, actor_id, kind, class_id, address) "
                  "SELECT u.user_id, %s, %s, %s, %s FROM unnest(%s::text[]) WITH ORDINALITY AS u (user_id, n) ORDER BY u.n")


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


def record(t: Tx, kind: Kind, user_ids: Sequence[str], by: By, class_id: int | None = None) -> None:
    """One event an account, in the order given: user_ids as they are stored."""
    t.execute(_RECORD, (by.actor_id, kind, class_id, by.address[:ADDRESS_MAX], list(user_ids)))
