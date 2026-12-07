"""Connection-owned storage for explicit balance-report account selections.

Call mutations inside ``engine.write_tx``. Reads neither begin nor end a
transaction, so callers can compose them into their own read snapshot.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import uuid4

MAX_GROUPS = 32
MAX_MEMBERS = 32
MAX_NAME_LENGTH = 80
_INCARNATION = re.compile(r"[a-f0-9]{32}")


class Conflict(ValueError):
    """The requested change conflicts with current storage."""


class NameConflict(Conflict):
    """An existing group has the case-insensitive name."""


class StaleRevision(Conflict):
    """The group changed or no longer exists."""


class InvalidSelection(ValueError):
    """The selected accounts are absent, stale, duplicate or out of bounds."""


@dataclass(frozen=True)
class Member:
    key: str
    account_id: int | None
    name: str
    institution: str
    kind: str | None
    currency: str | None
    is_active: bool


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    revision: int
    members: tuple[Member, ...]


def _member(row: sqlite3.Row) -> Member:
    return Member(
        row["incarnation"], row["account_id"], row["account_name"], row["institution"],
        row["kind"], row["currency"], bool(row["is_active"]),
    )


_GROUP_ROWS = """SELECT g.id, g.name, g.revision, m.incarnation, a.id AS account_id,
                        coalesce(a.name, m.saved_name) AS account_name,
                        coalesce(a.institution, m.saved_institution) AS institution,
                        a.kind, a.currency, a.is_active
                 FROM account_groups g
                 LEFT JOIN account_group_members m ON m.group_id=g.id
                 LEFT JOIN activity_reference_incarnations i ON i.incarnation=m.incarnation
                 LEFT JOIN accounts a ON a.id=i.account_id"""


def _read_groups(rows: Sequence[sqlite3.Row]) -> tuple[Group, ...]:
    groups: dict[str, tuple[sqlite3.Row, list[Member]]] = {}
    for row in rows:
        _, members = groups.setdefault(row["id"], (row, []))
        if row["incarnation"] is not None:
            members.append(_member(row))
    return tuple(
        Group(group_id, row["name"], row["revision"], tuple(members))
        for group_id, (row, members) in groups.items()
    )


def list_groups(conn: sqlite3.Connection) -> tuple[Group, ...]:
    return _read_groups(conn.execute(
        f"{_GROUP_ROWS} ORDER BY g.name_key, g.id, m.position"
    ).fetchall())


def get_group(conn: sqlite3.Connection, group_id: str) -> Group | None:
    groups = _read_groups(conn.execute(
        f"{_GROUP_ROWS} WHERE g.id=? ORDER BY m.position", (group_id,)
    ).fetchall())
    return groups[0] if groups else None


def list_accounts(conn: sqlite3.Connection) -> tuple[Member, ...]:
    """Current active choices; edit forms may also render the saved retired members."""
    return tuple(_member(row) for row in conn.execute(
        """SELECT i.incarnation, a.id AS account_id, a.name AS account_name,
                  a.institution, a.kind, a.currency, a.is_active
           FROM accounts a JOIN activity_reference_incarnations i ON i.account_id=a.id
           WHERE a.is_active=1
           ORDER BY a.name COLLATE NOCASE, a.institution COLLATE NOCASE, a.id"""
    ))


def _validated_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME_LENGTH or not name.isprintable():
        raise ValueError(f"Enter a group name of 1 to {MAX_NAME_LENGTH} printable characters.")
    return name


def _selection(
    conn: sqlite3.Connection, tokens: Sequence[str], retained: Sequence[Member] = (),
) -> tuple[Member, ...]:
    if isinstance(tokens, str) or not 1 <= len(tokens) <= MAX_MEMBERS:
        raise InvalidSelection(f"Select between 1 and {MAX_MEMBERS} accounts.")
    if any(not isinstance(token, str) or not _INCARNATION.fullmatch(token) for token in tokens):
        raise InvalidSelection("An account selection is invalid.")
    if len(tokens) != len(set(tokens)):
        raise InvalidSelection("Select each account only once.")

    choices = {member.key: member for member in retained}
    marks = ",".join("?" for _ in tokens)
    for row in conn.execute(
        f"""SELECT i.incarnation, a.id AS account_id, a.name AS account_name,
                   a.institution, a.kind, a.currency, a.is_active
            FROM activity_reference_incarnations i JOIN accounts a ON a.id=i.account_id
            WHERE a.is_active=1 AND i.incarnation IN ({marks})""", tuple(tokens),
    ):
        choices[row["incarnation"]] = _member(row)
    if any(token not in choices for token in tokens):
        raise InvalidSelection("An account selection is no longer available.")
    return tuple(choices[token] for token in tokens)


@contextmanager
def _change(conn: sqlite3.Connection) -> Iterator[None]:
    # Use the caller's write transaction, but keep a failed multi-row operation
    # atomic even if the caller catches the error and commits other work.
    if not conn.in_transaction:
        raise RuntimeError("Account group changes require a write transaction.")
    conn.execute("SAVEPOINT account_group_change")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO account_group_change")
        raise
    finally:
        conn.execute("RELEASE account_group_change")


def _write_name(conn: sqlite3.Connection, sql: str, args: tuple[object, ...]) -> None:
    try:
        conn.execute(sql, args)
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE":
            raise NameConflict("An account group already has that name.") from None
        if exc.sqlite_errorname == "SQLITE_CONSTRAINT_TRIGGER" and str(exc) == "account group capacity reached":
            raise Conflict(f"Save at most {MAX_GROUPS} account groups.") from None
        raise


def _write_members(conn: sqlite3.Connection, group_id: str, members: Sequence[Member]) -> None:
    conn.executemany(
        """INSERT INTO account_group_members(group_id, incarnation, position, saved_name, saved_institution)
           VALUES (?, ?, ?, ?, ?)""",
        [(group_id, m.key, position, m.name, m.institution) for position, m in enumerate(members, 1)],
    )


def create(conn: sqlite3.Connection, name: str, member_keys: Sequence[str]) -> str:
    with _change(conn):
        name = _validated_name(name)
        members = _selection(conn, member_keys)
        group_id = uuid4().hex
        _write_name(conn, "INSERT INTO account_groups(id,name,name_key) VALUES (?,?,?)",
                    (group_id, name, name.casefold()))
        _write_members(conn, group_id, members)
    return group_id


def _at_revision(conn: sqlite3.Connection, group_id: str, revision: int) -> Group:
    group = get_group(conn, group_id)
    if group is None or type(revision) is not int or group.revision != revision:
        raise StaleRevision("This account group changed or was deleted. Reload before trying again.")
    return group


def update(
    conn: sqlite3.Connection, group_id: str, revision: int, name: str, member_keys: Sequence[str],
) -> None:
    with _change(conn):
        group = _at_revision(conn, group_id, revision)
        name = _validated_name(name)
        members = _selection(conn, member_keys, group.members)
        _write_name(conn, "UPDATE account_groups SET name=?, name_key=?, revision=revision+1 WHERE id=?",
                    (name, name.casefold(), group.id))
        conn.execute("DELETE FROM account_group_members WHERE group_id=?", (group.id,))
        _write_members(conn, group.id, members)


def remove(conn: sqlite3.Connection, group_id: str, revision: int) -> None:
    with _change(conn):
        group = _at_revision(conn, group_id, revision)
        conn.execute("DELETE FROM account_groups WHERE id=?", (group.id,))
