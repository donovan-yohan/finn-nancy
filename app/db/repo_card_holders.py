"""Map a card's last four digits to the person who spends on it.

Registration binds an explicit role to a credit account. Observing a card
never assigns a role or a name. Reporting an unnamed card uses a stable
placeholder so new cards on a statement cannot stall a close.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

MAX_NAME_CHARS = 120
CARD_ROLES = ("primary", "supplementary")


@dataclass(frozen=True)
class Registration:
    holder_id: int
    already_registered: bool


class CardConflict(ValueError):
    """The selected account or card cannot accept this registration."""


def card_accounts(conn: sqlite3.Connection, *, account_key: str | None = None) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT a.id AS account_id, i.incarnation AS account_key, a.name, a.institution
           FROM accounts a JOIN activity_reference_incarnations i ON i.account_id = a.id
           WHERE a.kind = 'credit' AND a.is_active = 1 AND a.id > 0
             AND (? IS NULL OR i.incarnation = ?)
           ORDER BY a.name, a.institution, a.id""", (account_key, account_key),
    ).fetchall()


def register(
    conn: sqlite3.Connection, *, account_key: str, card_last4: str, role: str,
) -> Registration:
    """Register one scoped card under engine.write_tx. Never set or replace a name."""
    if not conn.in_transaction:
        raise RuntimeError("Card registration requires a write transaction.")
    if not isinstance(account_key, str) or not re.fullmatch(r"[0-9a-f]{32}", account_key):
        raise ValueError("Choose a credit account.")
    if not _valid(card_last4):
        raise ValueError("Enter the last four digits using 0 to 9.")
    if role not in CARD_ROLES:
        raise ValueError("Choose Primary or Supplementary.")

    accounts = card_accounts(conn, account_key=account_key)
    if len(accounts) != 1:
        raise CardConflict("That account is no longer available. Check the credit account before registering.")
    account_id = accounts[0]["account_id"]
    matches = conn.execute(
        """SELECT h.id, r.role FROM card_holders h LEFT JOIN card_roles r ON r.cardholder_id = h.id
           WHERE h.account_id = ? AND h.card_last4 = ?""", (account_id, card_last4),
    ).fetchall()
    if len(matches) > 1:
        raise CardConflict("More than one card on this account has those digits.")
    if matches and matches[0]["role"] is not None:
        if matches[0]["role"] != role:
            raise CardConflict("This card already has a different role on this account.")
        return Registration(matches[0]["id"], already_registered=True)
    if role == "primary" and conn.execute(
        "SELECT 1 FROM card_roles WHERE account_id = ? AND role = 'primary'", (account_id,),
    ).fetchone():
        raise CardConflict("This account already has a primary card.")

    if matches:
        holder_id = matches[0]["id"]
    else:
        holder_id = conn.execute(
            "INSERT INTO card_holders(account_id, card_last4) VALUES (?, ?) RETURNING id",
            (account_id, card_last4),
        ).fetchone()[0]
    conn.execute("INSERT INTO card_roles(cardholder_id, account_id, role) VALUES (?, ?, ?)",
                 (holder_id, account_id, role))
    return Registration(holder_id, already_registered=False)


def unassigned_label(card_last4: str) -> str:
    return f"Unassigned card ••{card_last4}"


def observe(
    conn: sqlite3.Connection, card_last4: str, *, account_id: int | None = None
) -> None:
    """Record that a card exists, without naming it."""
    if not _valid(card_last4):
        return
    conn.execute(
        """INSERT INTO card_holders(account_id, card_last4, display_name)
           VALUES (?,?,'')
           ON CONFLICT(IFNULL(account_id, 0), card_last4) DO NOTHING""",
        (account_id, card_last4),
    )


def observe_section(conn: sqlite3.Connection, card_last4: str, *, account_id: int | None) -> None:
    """Keep household defaults, but never create one for an already scoped card."""
    known = conn.execute(
        """SELECT 1 FROM card_holders WHERE card_last4=? AND
           (? IS NULL OR account_id IS NULL OR account_id=?) LIMIT 1""",
        (card_last4, account_id, account_id),
    ).fetchone()
    if not known:
        observe(conn, card_last4, account_id=account_id)


def set_name(
    conn: sqlite3.Connection,
    card_last4: str,
    display_name: str,
    *,
    account_id: int | None = None,
) -> None:
    if not _valid(card_last4):
        raise ValueError("card_last4 must be four digits")
    if len(display_name) > MAX_NAME_CHARS or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", display_name):
        raise ValueError(f"Enter a single line of at most {MAX_NAME_CHARS} characters.")
    name = display_name.strip()
    conn.execute(
        """INSERT INTO card_holders(account_id, card_last4, display_name)
           VALUES (?,?,?)
           ON CONFLICT(IFNULL(account_id, 0), card_last4)
           DO UPDATE SET display_name=excluded.display_name,
                         updated_at=CURRENT_TIMESTAMP""",
        (account_id, card_last4, name),
    )


def label_for(
    conn: sqlite3.Connection, card_last4: str, *, account_id: int | None = None
) -> str:
    """The display label for a card: its person, or a stable placeholder."""
    if not _valid(card_last4):
        return ""
    row = conn.execute(
        """SELECT display_name FROM card_holders
           WHERE card_last4=? AND (account_id=? OR account_id IS NULL)
           ORDER BY account_id IS NULL
           LIMIT 1""",
        (card_last4, account_id),
    ).fetchone()
    if row is None or not str(row["display_name"]).strip():
        return unassigned_label(card_last4)
    return str(row["display_name"]).strip()


def labels_for(
    conn: sqlite3.Connection, cards, *, account_id: int | None = None
) -> dict[str, str]:
    return {card: label_for(conn, card, account_id=account_id) for card in cards if card}


def listing(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT holder.*, account.name AS account_name, r.role
           FROM card_holders holder
           LEFT JOIN accounts account ON account.id=holder.account_id
           LEFT JOIN card_roles r ON r.cardholder_id=holder.id
           ORDER BY holder.account_id IS NULL, account.name, holder.account_id,
                    r.role IS NULL, r.role, holder.card_last4, holder.id"""
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "card_last4": row["card_last4"],
            "display_name": row["display_name"],
            "account_id": row["account_id"],
            "account_name": row["account_name"] or "",
            "role": row["role"],
            "first_seen_at": row["first_seen_at"],
            "is_named": bool(str(row["display_name"]).strip()),
        }
        for row in rows
    ]


def unnamed_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM card_holders WHERE trim(display_name)=''"
    ).fetchone()
    return int(row["n"] or 0)


def _valid(card_last4: str) -> bool:
    return isinstance(card_last4, str) and re.fullmatch(r"[0-9]{4}", card_last4) is not None
