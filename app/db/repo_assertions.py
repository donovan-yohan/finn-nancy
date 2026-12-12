"""account_balance_assertions access — record + read per-account balance assertions.

A row records that at ``asof_date`` the account balance was asserted to be
``asserted_cents`` (signed as the ledger is: expenses negative, credits positive),
captured from a statement's closing balance. Writes upsert on UNIQUE(account_id,
asof_date) so a re-approved/re-processed statement refreshes the assertion in place.
"""
from __future__ import annotations

import json
import sqlite3

_APPROVAL_EVENTS = {"review_approved", "review_approved_with_override"}


def record_assertion(conn: sqlite3.Connection, *, account_id: int, asof_date: str,
                     asserted_cents: int, source_document_id: int | None = None,
                     statement_period: str = "") -> int:
    """Upsert one assertion; returns its id. Re-recording the same (account, date)
    refreshes the asserted amount and its provenance rather than duplicating."""
    cur = conn.execute(
        """INSERT INTO account_balance_assertions(
             account_id, asof_date, asserted_cents, source_document_id, statement_period)
           VALUES (?,?,?,?,?)
           ON CONFLICT(account_id, asof_date) DO UPDATE SET
             asserted_cents=excluded.asserted_cents,
             source_document_id=excluded.source_document_id,
             statement_period=excluded.statement_period,
             created_at=CURRENT_TIMESTAMP
           RETURNING id""",
        (account_id, asof_date, asserted_cents, source_document_id, statement_period),
    )
    return int(cur.fetchone()[0])


def get_assertion(conn: sqlite3.Connection, assertion_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM account_balance_assertions WHERE id=?", (assertion_id,)
    ).fetchone()


def get_assertion_by_account_date(conn: sqlite3.Connection, account_id: int,
                                  asof_date: str) -> sqlite3.Row | None:
    """The assertion for one (account, asof_date) — the pair is UNIQUE, so at most one."""
    return conn.execute(
        "SELECT * FROM account_balance_assertions WHERE account_id=? AND asof_date=?",
        (account_id, asof_date),
    ).fetchone()


def audited_replacement(conn: sqlite3.Connection, prior: sqlite3.Row) -> sqlite3.Row | None:
    """Find a same-document date correction. Callers must also validate live evidence."""
    prior_date, prior_cents = prior["asof_date"], prior["asserted_cents"]
    if (
        prior["source_document_id"] is None or prior["statement_period"] != prior_date[:7]
        or type(prior_cents) is not int
    ):
        return None
    account_id = prior["account_id"]
    replacement = conn.execute(
        """SELECT b.*, r.id AS review_id, r.last_operation_key, r.closing_balance_cents
           FROM statement_reviews r
           JOIN account_balance_assertions b ON b.account_id=r.account_id
             AND b.source_document_id=r.source_document_id AND b.asof_date=r.period_end_on
           WHERE r.source_document_id=? AND r.account_id=? AND r.period_end_on<>?
             AND r.review_state IN ('approved', 'approved_with_override')""",
        (prior["source_document_id"], account_id, prior_date),
    ).fetchone()
    if (
        replacement is None or type(replacement["asserted_cents"]) is not int
        or type(replacement["closing_balance_cents"]) is not int
    ):
        return None

    # Approvals log the state, not the date/amount. Rewind audited metadata
    # edits from this approval to distinguish prior approved evidence from a
    # draft-only date or a mismatched assertion pointing at a genuine source.
    events = conn.execute(
        """SELECT event_kind, operation_key, old_values_json, new_values_json
           FROM statement_review_audit
           WHERE statement_review_id=? AND event_kind IN (
               'metadata_corrected', 'account_resolved', 'review_approved', 'review_approved_with_override'
           ) ORDER BY id DESC""",
        (replacement["review_id"],),
    )
    current = next(events, None)
    if (
        current is None or current["event_kind"] not in _APPROVAL_EVENTS
        or current["operation_key"] != replacement["last_operation_key"]
    ):
        return None
    fields = {
        "account_id": account_id,
        "period_end_on": replacement["asof_date"],
        "closing_balance_cents": replacement["closing_balance_cents"],
    }
    for event in events:
        if event["event_kind"] in _APPROVAL_EVENTS:
            printed = fields["closing_balance_cents"]
            if (
                fields["account_id"] == account_id and fields["period_end_on"] == prior_date
                and type(printed) is int and abs(printed) == abs(prior_cents)
            ):
                return replacement
        else:
            old, new = json.loads(event["old_values_json"]), json.loads(event["new_values_json"])
            if not isinstance(old, dict) or not isinstance(new, dict):
                return None
            for field in fields.keys() & (old.keys() | new.keys()):
                if field not in old or field not in new or fields[field] != new[field]:
                    return None
                fields[field] = old[field]
    return None


def latest_for_account(conn: sqlite3.Connection, account_id: int) -> sqlite3.Row | None:
    """The most recent assertion for an account, by asof_date."""
    return conn.execute(
        """SELECT * FROM account_balance_assertions
           WHERE account_id=? ORDER BY asof_date DESC, id DESC LIMIT 1""",
        (account_id,),
    ).fetchone()


def list_assertions(conn: sqlite3.Connection, *, month: str | None = None,
                    account_id: int | None = None) -> list[sqlite3.Row]:
    """All assertions, newest asof first. Filter by closing ``month`` ('YYYY-MM',
    matched against the asof_date prefix) and/or a single ``account_id``."""
    sql = ["SELECT * FROM account_balance_assertions WHERE 1=1"]
    args: list = []
    if month is not None:
        sql.append("AND asof_date LIKE ?")
        args.append(f"{month}-%")
    if account_id is not None:
        sql.append("AND account_id=?")
        args.append(account_id)
    sql.append("ORDER BY asof_date DESC, id DESC")
    return conn.execute(" ".join(sql), args).fetchall()
