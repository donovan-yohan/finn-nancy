"""Point-in-time balances from current reviewed evidence, not activity or close totals."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from ..accounting.contract import currency_review_reason
from ..db import repo_account_groups as groups, repo_assertions, repo_statement_expectations

_CURRENCY = re.compile(r"[A-Z]{3}")
_CASH_KINDS = {"cash", "chequing", "savings"}
_APPROVED_STATES = {"approved", "approved_with_override"}
_APPROVAL_EVENTS = {"review_approved", "review_approved_with_override"}


class BalanceReason(StrEnum):
    AVAILABLE = "available"
    MISSING_ACCOUNT = "missing_account"
    INACTIVE_ACCOUNT = "inactive_account"
    NO_ASSERTION = "no_assertion"
    UNTRUSTED_SOURCE = "untrusted_source"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    UNPROVEN_CREDIT_SIGN = "unproven_credit_sign"


class BucketMode(StrEnum):
    CASH = "cash"
    CREDIT = "credit"
    SIGNED_NET = "signed_net"


@dataclass(frozen=True)
class BalanceRow:
    member: groups.Member
    reason: BalanceReason
    asof_date: date | None = None
    source_document_id: int | None = None
    signed_cents: int | None = None


@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    mode: BucketMode
    member_count: int
    available_count: int
    min_asof_date: date | None
    max_asof_date: date | None
    signed_cents: int | None
    owed_cents: int | None
    card_credit_cents: int | None


@dataclass(frozen=True)
class GroupReport:
    group: groups.Group
    through: date
    rows: tuple[BalanceRow, ...]
    totals: tuple[CurrencyTotal, ...]
    member_count: int
    available_count: int


def _independent_ledger_cents(conn: sqlite3.Connection, account_id: int, asof_date: str) -> int:
    # reconcile.adjust owns source='adjustment': those splits are calculated from
    # assertions, including prior assertions carried into this balance. Other
    # sources (e.g. manual entries with adjustment flow) are not that provenance.
    return conn.execute(
        """SELECT COALESCE(SUM(ts.amount_cents), 0)
           FROM transaction_splits ts
           JOIN transactions t ON t.id=ts.transaction_id
           WHERE t.account_id=? AND t.posted_on<=? AND t.source<>'adjustment'""",
        (account_id, asof_date),
    ).fetchone()[0]


def _matches_current_statement(
    conn: sqlite3.Connection, assertion: sqlite3.Row, statement: sqlite3.Row,
) -> bool:
    day = assertion["asof_date"]
    month = day[:7]
    cents, printed = assertion["asserted_cents"], statement["closing_balance_cents"]
    account_id, doc = assertion["account_id"], assertion["source_document_id"]
    if (
        doc is None or doc != statement["source_document_id"]
        or statement["source_kind"] != "statement" or statement["source_status"] == "archived"
        or statement["review_state"] not in _APPROVED_STATES
        or statement["reviewed_account_id"] != account_id or statement["period_end_on"] != day
        or statement["period_month"] != month or assertion["statement_period"] != month
        or type(cents) is not int or type(printed) is not int or abs(printed) != abs(cents)
    ):
        return False

    # Lifecycle belongs to the expectation, not to this document alone: new
    # evidence can move it back to received without invalidating an approved,
    # still-attached document. Never require a reconciled or closed period.
    link = repo_statement_expectations.active_link_for_document(conn, doc)
    return link is not None and link["account_id"] == account_id and link["period_month"] == month


def _is_superseded(conn: sqlite3.Connection, candidate: sqlite3.Row) -> bool:
    """Retire a retained assertion key only with a proven same-document correction."""
    prior_date, current_date = candidate["asof_date"], candidate["period_end_on"]
    prior_cents = candidate["asserted_cents"]
    # Rows arrive in descending date order. If the correction moved forward,
    # it either ranked first or is outside the cutoff and cannot retire this key.
    if (
        current_date is None or current_date >= prior_date
        or candidate["statement_period"] != prior_date[:7] or type(prior_cents) is not int
        or candidate["review_state"] not in _APPROVED_STATES
    ):
        return False
    account_id = candidate["account_id"]
    replacement = repo_assertions.get_assertion_by_account_date(conn, account_id, current_date)
    if replacement is None or not _matches_current_statement(conn, replacement, candidate):
        return False

    # Approvals log the state, not the date/amount. Rewind audited metadata
    # edits from this approval to distinguish prior approved evidence from a
    # draft-only date or a mismatched assertion pointing at a genuine source.
    events = conn.execute(
        """SELECT event_kind, operation_key, old_values_json, new_values_json
           FROM statement_review_audit
           WHERE statement_review_id=? AND event_kind IN (
               'metadata_corrected', 'account_resolved', 'review_approved', 'review_approved_with_override'
           ) ORDER BY id DESC""",
        (candidate["review_id"],),
    )
    current = next(events, None)
    if (
        current is None or current["event_kind"] not in _APPROVAL_EVENTS
        or current["operation_key"] != candidate["last_operation_key"]
    ):
        return False
    fields = {
        "account_id": candidate["reviewed_account_id"],
        "period_end_on": current_date,
        "closing_balance_cents": candidate["closing_balance_cents"],
    }
    for event in events:
        if event["event_kind"] in _APPROVAL_EVENTS:
            printed = fields["closing_balance_cents"]
            if (
                fields["account_id"] == account_id and fields["period_end_on"] == prior_date
                and type(printed) is int and abs(printed) == abs(prior_cents)
            ):
                return True
        else:
            old, new = json.loads(event["old_values_json"]), json.loads(event["new_values_json"])
            if not isinstance(old, dict) or not isinstance(new, dict):
                return False
            for field in fields.keys() & (old.keys() | new.keys()):
                if field not in old or field not in new or fields[field] != new[field]:
                    return False
                fields[field] = old[field]
    return False


def _balance(
    conn: sqlite3.Connection, member: groups.Member, through: str, home_currency: str,
) -> BalanceRow:
    if member.account_id is None:
        return BalanceRow(member, BalanceReason.MISSING_ACCOUNT)
    if not member.is_active:
        return BalanceRow(member, BalanceReason.INACTIVE_ACCOUNT)

    # Check the latest remaining candidate even if it is unusable. Only a
    # proven superseded key can be skipped; do not substitute unrelated older
    # evidence for a reopened, detached, archived or ambiguous newest source.
    candidates = conn.execute(
        """SELECT b.*, d.kind AS source_kind, d.status AS source_status,
                  r.id AS review_id, r.last_operation_key, r.review_state,
                  r.account_id AS reviewed_account_id, r.period_end_on, r.period_month,
                  r.currency AS reviewed_currency, r.closing_balance_cents
           FROM account_balance_assertions b
           LEFT JOIN source_documents d ON d.id=b.source_document_id
           LEFT JOIN statement_reviews r ON r.source_document_id=d.id
           WHERE b.account_id=? AND b.asof_date<=?
           ORDER BY b.asof_date DESC""",
        (member.account_id, through),
    )
    for candidate in candidates:
        try:
            day = date.fromisoformat(candidate["asof_date"])
        except ValueError:
            return BalanceRow(member, BalanceReason.UNTRUSTED_SOURCE)
        if day.isoformat() != candidate["asof_date"]:
            return BalanceRow(member, BalanceReason.UNTRUSTED_SOURCE, day)
        if _matches_current_statement(conn, candidate, candidate):
            break
        if _is_superseded(conn, candidate):
            continue
        return BalanceRow(member, BalanceReason.UNTRUSTED_SOURCE, day)
    else:
        return BalanceRow(member, BalanceReason.NO_ASSERTION)

    doc, cents = candidate["source_document_id"], candidate["asserted_cents"]
    if (
        currency_review_reason(member.currency, home_currency) is not None
        or currency_review_reason(candidate["reviewed_currency"], home_currency) is not None
    ):
        return BalanceRow(member, BalanceReason.UNSUPPORTED_CURRENCY, day, doc)

    # The producer can persist an ambiguous printed credit balance verbatim.
    # A magnitude-only tie does not prove its sign. Zero needs no sign proof.
    if member.kind == "credit" and cents != 0 and _independent_ledger_cents(
        conn, member.account_id, day.isoformat(),
    ) != cents:
        return BalanceRow(member, BalanceReason.UNPROVEN_CREDIT_SIGN, day, doc)
    return BalanceRow(member, BalanceReason.AVAILABLE, day, doc, cents)


def _totals(rows: tuple[BalanceRow, ...]) -> tuple[CurrencyTotal, ...]:
    # Accounting meaning comes from the selected group, not just the members
    # with usable evidence in one currency. Never reclassify a mixed group as cards.
    kinds = {row.member.kind for row in rows}
    if kinds == {"credit"}:
        mode = BucketMode.CREDIT
    elif kinds and kinds <= _CASH_KINDS:
        mode = BucketMode.CASH
    else:
        mode = BucketMode.SIGNED_NET

    by_currency: dict[str, list[BalanceRow]] = {}
    for row in rows:
        currency = (row.member.currency or "").strip().upper()
        if _CURRENCY.fullmatch(currency):
            by_currency.setdefault(currency, []).append(row)

    totals = []
    for currency, members in sorted(by_currency.items()):
        amounts = [row.signed_cents for row in members if row.signed_cents is not None]
        days = [row.asof_date for row in members if row.signed_cents is not None and row.asof_date is not None]
        totals.append(CurrencyTotal(
            currency=currency,
            mode=mode,
            member_count=len(members),
            available_count=len(amounts),
            min_asof_date=min(days, default=None),
            max_asof_date=max(days, default=None),
            signed_cents=sum(amounts) if amounts and mode != BucketMode.CREDIT else None,
            owed_cents=sum(max(-cents, 0) for cents in amounts) if amounts and mode == BucketMode.CREDIT else None,
            card_credit_cents=sum(max(cents, 0) for cents in amounts) if amounts and mode == BucketMode.CREDIT else None,
        ))
    return tuple(totals)


def report(
    conn: sqlite3.Connection, group: groups.Group, *, through: date | None = None, home_currency: str,
) -> GroupReport:
    """Use one read snapshot, re-resolving the saved membership by opaque group ID.

    An outer caller can begin a read transaction to share the snapshot across
    reports and account choices; this function never ends the caller's transaction.
    """
    cutoff = date.today() if through is None else through
    if type(cutoff) is not date:
        raise ValueError("Use a calendar date for the balance cutoff.")
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        current = groups.get_group(conn, group.id)
        if current is None:
            raise LookupError("This account group no longer exists.")
        rows = tuple(_balance(conn, member, cutoff.isoformat(), home_currency) for member in current.members)
        return GroupReport(
            current, cutoff, rows, _totals(rows), len(rows), sum(row.signed_cents is not None for row in rows),
        )
    finally:
        if owns_snapshot:
            conn.rollback()
