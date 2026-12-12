"""Forced reconciliation adjustment (FN-107).

YNAB's insight: a small unexplained variance should not block close forever — it can
be *accepted*, logged, and moved past. From a balance-assertion exception (FN-106) we
insert one clearly-tagged, reversible transaction that moves the ledger exactly onto
the asserted balance, clearing the exception, and write a ``close_audit`` row so the
forced adjustment is never silent.

Sign convention (mirrors ``assertions``): ``delta_cents = ledger - asserted``. To zero
the mismatch the ledger must gain ``asserted - ledger == -delta_cents``, so the
adjustment transaction (and its single split) is booked at ``-delta_cents``. Because
``assertions.ledger_balance_cents`` sums ``transaction_splits`` on the account through
``asof_date`` inclusive, a split posted on ``asof_date`` re-runs the check to a tie.

There is exactly one adjustment per ``(source='adjustment', external_id)``: a re-submit
that finds the ledger already tied is a no-op, but a re-submit after a *backdated or
edited* transaction reopened the exception **re-books in place** — the existing
adjustment's amount (and split) move so the ledger ties again, instead of silently
no-op'ing on the amount-blind key. It stays reversible by the ordinary transaction
delete (FN-103's month-lock guard applies there): removing the transaction drops its
split and the exception re-appears on the next scan. Creating or revising one in a
*closed* month is refused unless ``override`` is set — the normal flow is pre-sign-off,
when the exception is still open by definition.
"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, replace

from ..accounting.contract import FlowKind, currency_review_reason
from ..actions.category_state import state_digest
from ..config import get_settings
from ..db import (
    repo_assertions, repo_close, repo_documents, repo_ledger, repo_period_policy,
    repo_statement_expectations, repo_statement_reviews,
)
from ..reporting.account_groups import _independent_ledger_cents
from . import assertions


@dataclass(frozen=True)
class AdjustmentResult:
    status: str  # 'created' | 'rebooked' | 'exists' | 'tie' | 'no_assertion'
    account_id: int
    asof_date: str
    delta_cents: int = 0        # ledger - asserted at (re)booking time
    amount_cents: int = 0       # the booked adjustment amount now on the transaction
    transaction_id: int | None = None


def _external_id(account_id: int, asof_date: str) -> str:
    return f"reconadj:{account_id}:{asof_date}"


@dataclass(frozen=True)
class AdjustmentReview:
    check: assertions.AssertionCheck
    currency: str
    close_state: str
    locked: bool
    current_snapshot_id: int | None
    existing: sqlite3.Row | None
    projected_amount_cents: int | None
    fingerprint: str
    blocked_by: str | None
    statement_evidence: dict | None


def _statement_evidence(conn: sqlite3.Connection, check: assertions.AssertionCheck, currency: str) -> dict | None:
    """Pin the exact approval and attachment independently of the ledger and close state."""
    doc_id = check.source_document_id
    if doc_id is None:
        return None
    document = repo_documents.get_document(conn, doc_id)
    review = repo_statement_reviews.get_for_document(conn, doc_id)
    link = repo_statement_expectations.active_link_for_document(conn, doc_id)
    month = check.asof_date[:7]
    # Another document can return the whole expectation to received without
    # invalidating this document's approval. Check this link, not the aggregate.
    if (
        document is None or document["kind"] != "statement" or document["status"] == "archived"
        or link is None or link["account_id"] != check.account_id or link["period_month"] != month
        or link["requirement_state"] != "required"
        or review is None or review["review_state"] not in {"approved", "approved_with_override"}
        or review["account_id"] != check.account_id or review["period_end_on"] != check.asof_date
        or review["period_month"] != month or check.statement_period != month
        or (review["currency"] or "").strip().upper() != (currency or "").strip().upper()
        or review["closing_balance_cents"] is None
    ):
        return None
    total = sum(row[0] for row in conn.execute(
        "SELECT amount_cents FROM statement_lines WHERE source_document_id=? AND review_disposition='active'",
        (doc_id,),
    ))
    if repo_statement_reviews._canonical_asserted_cents(review, total) != check.asserted_cents:
        return None
    return {
        "expectation_id": link["expectation_id"], "link_id": link["id"],
        "review_id": review["id"], "revision": review["revision"], "review_state": review["review_state"],
    }


def review_adjustment(conn: sqlite3.Connection, check: assertions.AssertionCheck) -> AdjustmentReview:
    """Resolve the same adjustment key, split and signed replacement for review and booking."""
    month = check.asof_date[:7]
    locked = repo_close.is_month_locked(conn, month)
    state = repo_period_policy.get_state(conn, month)
    snapshot_id = state["snapshot_id"] if locked and state else None
    account = conn.execute(
        "SELECT kind, currency, is_active FROM accounts WHERE id=?", (check.account_id,),
    ).fetchone()
    existing = conn.execute(
        """SELECT t.id, t.account_id, t.posted_on, t.amount_cents, t.flow_kind, t.notes,
                  life.incarnation, life.revision, s.id AS split_id, s.amount_cents AS split_cents,
                  s.category_id, s.memo, COUNT(*) OVER () AS split_count
           FROM transactions t
           LEFT JOIN activity_subject_incarnations life ON life.transaction_id=t.id
           LEFT JOIN transaction_splits s ON s.transaction_id=t.id
           WHERE t.source='adjustment' AND t.external_id=?""",
        (_external_id(check.account_id, check.asof_date),),
    ).fetchone()
    # A transaction editor can move or change the row while leaving its external key intact.
    conflict = existing is not None and (
        existing["account_id"] != check.account_id or existing["posted_on"] != check.asof_date
        or existing["flow_kind"] != FlowKind.ADJUSTMENT or not existing["incarnation"]
        or existing["split_count"] != 1 or existing["split_cents"] != existing["amount_cents"]
    )
    statement = _statement_evidence(conn, check, account["currency"])
    evidence = {
        "statement": statement,
        "assertion": asdict(check), "account": dict(account),
        "period_event": state["event_id"] if state else None, "locked": locked,
        "existing": dict(existing) if existing else None,
    }
    # An offsetting adjustment can preserve the tie while the independent
    # card balance changes. Bind the cents used for sign proof, not just the result.
    unproven = False
    if account["kind"] == "credit" and check.asserted_cents != 0:
        independent = _independent_ledger_cents(conn, check.account_id, check.asof_date)
        evidence["independent_ledger_cents"] = independent
        unproven = independent != check.asserted_cents
    fingerprint = state_digest(evidence)
    blocked = None
    if check.source_document_id is not None and statement is None:
        blocked = "statement_evidence_changed"
    elif conflict:
        blocked = "adjustment_conflict"
    elif unproven:
        blocked = "unproven_credit_sign"
    if blocked:
        if check.status == "tie":
            reason = {
                "statement_evidence_changed": "The current statement no longer supports this balance.",
                "adjustment_conflict": "The adjustment no longer matches its account, date or split.",
                "unproven_credit_sign": "Check whether this card balance is an amount owed or a credit.",
            }[blocked]
            check = replace(
                check, reason_code=blocked, title=f"Review the balance for {check.account_name}",
                detail=f"{check.account_name} totals {assertions._money(check.ledger_cents)} "
                       f"on {check.asof_date}. {reason}",
            )
        return AdjustmentReview(check, account["currency"], repo_period_policy.current_state(conn, month),
                                locked, snapshot_id, None, None, fingerprint, blocked, statement)

    if check.status == "tie":
        blocked = "tie"
    elif locked and snapshot_id is None:
        blocked = "reopen_required"
    elif not account["is_active"]:
        blocked = "inactive_account"
    else:
        blocked = currency_review_reason(account["currency"], get_settings().home_currency)
    old_amount = existing["amount_cents"] if existing else 0
    projected = old_amount - check.delta_cents if check.delta_cents else None
    return AdjustmentReview(check, account["currency"], repo_period_policy.current_state(conn, month),
                            locked, snapshot_id, existing, projected, fingerprint, blocked, statement)


def scan_adjustment_reviews(conn: sqlite3.Connection, *, month: str | None = None,
                            account_id: int | None = None) -> list[AdjustmentReview]:
    """List active discrepancies without changing exact reads of historical keys."""
    reviews = []
    for row in repo_assertions.list_assertions(conn, month=month, account_id=account_id):
        review = review_adjustment(conn, assertions.check_assertion(conn, row))
        if review.blocked_by == "tie":
            continue
        if review.blocked_by == "statement_evidence_changed":
            # Active scans have no historical cutoff. A correction can move in
            # either direction, but its own discrepancy still needs review.
            replacement = repo_assertions.audited_replacement(conn, row)
            if replacement is not None and _statement_evidence(
                conn, assertions.check_assertion(conn, replacement), review.currency,
            ):
                continue
        reviews.append(review)
    return sorted(reviews, key=lambda r: (-r.check.severity_cents, r.check.asof_date, r.check.account_id))


def is_retired_adjustment(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """A zero alone is not proof that a forced adjustment was rebooked away."""
    if (
        row["amount_cents"] != 0 or row["source"] != "adjustment"
        or row["external_id"] != _external_id(row["account_id"], row["posted_on"])
    ):
        return False
    audit = conn.execute(
        """SELECT month, new_value, reason,
                  CAST(CAST(old_value AS INTEGER) AS TEXT) = old_value AND old_value <> '0' AS was_nonzero
           FROM close_audit
           WHERE entity='transaction' AND entity_id=? AND field='reconciliation_adjustment'
           ORDER BY id DESC LIMIT 1""",
        (row["id"],),
    ).fetchone()
    if (
        audit is None or audit["month"] != row["posted_on"][:7]
        or audit["new_value"] != "0" or not audit["was_nonzero"]
        or not audit["reason"] or audit["reason"] != row["notes"]
    ):
        return False
    splits = conn.execute(
        "SELECT amount_cents FROM transaction_splits WHERE transaction_id=? LIMIT 2", (row["id"],),
    ).fetchall()
    return len(splits) == 1 and splits[0]["amount_cents"] == 0


def require_standalone_assertion(conn: sqlite3.Connection, account_id: int, asof_date: str) -> None:
    """Legacy forms without a review token cannot authorize a statement-backed write."""
    row = repo_assertions.get_assertion_by_account_date(conn, account_id, asof_date)
    if row is not None and row["source_document_id"] is not None:
        raise repo_period_policy.PeriodTransitionError("review the statement balance before adjusting")


def create_adjustment(
    conn: sqlite3.Connection,
    *,
    account_id: int,
    asof_date: str,
    override: bool = False,
    actor: str = "",
    override_reason: str = "",
    operation_key: str = "",
    expected_review: tuple[int, str] | None = None,
) -> AdjustmentResult:
    """Book (or re-book) the reconciliation adjustment that zeroes the assertion at
    ``asof_date``.

    Raises :class:`repo_close.MonthLockedError` when the adjustment's month is closed
    and ``override`` is falsy. A legacy close without a period event requires an
    explicit reopen before booking. A closed-month override also requires ``actor``,
    ``override_reason``, and ``operation_key``; the shared period policy reopens the
    month and durably records that authority before this writer mutates the ledger.
    Returns an :class:`AdjustmentResult`; ``status`` is ``no_assertion`` when no
    assertion is stored, ``tie`` when the ledger already reconciles (nothing to book),
    ``rebooked`` when a prior adjustment was moved in place because drift reopened the
    exception, ``exists`` when an adjustment could not be (re)booked (a race left the
    key taken), and ``created`` on the first booking.
    """
    row = repo_assertions.get_assertion_by_account_date(conn, account_id, asof_date)
    if row is None:
        return AdjustmentResult(status="no_assertion", account_id=account_id, asof_date=asof_date)

    check = assertions.check_assertion(conn, row)
    review = review_adjustment(conn, check)
    # Legacy callers still get the tie no-op and the specific lock refusal below.
    if review.blocked_by not in (None, "tie", "reopen_required"):
        raise repo_period_policy.PeriodTransitionError("balance adjustment unavailable; review the evidence again")
    if expected_review is not None and (
        expected_review != (check.assertion_id, review.fingerprint)
        or review.blocked_by or override != review.locked
    ):
        raise repo_period_policy.PeriodTransitionError("balance evidence changed; review the assertion again")
    if not check.is_exception:
        # The ledger already reconciles — possibly *because* a prior adjustment is in
        # place. Nothing to (re)book.
        return AdjustmentResult(status="tie", account_id=account_id, asof_date=asof_date,
                                delta_cents=check.delta_cents)

    month = asof_date[:7]
    locked = review.locked
    if locked and not override:
        # Same override semantics for a fresh booking or a re-book: the revised
        # transaction also posts in ``month``, so FN-103's soft lock applies to it too.
        raise repo_close.MonthLockedError(month)

    external_id = _external_id(account_id, asof_date)
    existing = review.existing
    # Late activity can replace the entire adjustment. Retire it in place,
    # preserving its transaction, split and audit trail. Never insert a zero.
    if review.projected_amount_cents is None or (review.projected_amount_cents == 0 and existing is None):
        raise repo_period_policy.PeriodTransitionError("review the existing adjustment before rebooking")
    old_amount = int(existing["amount_cents"]) if existing is not None else 0
    # ``check.delta_cents`` is measured *with* any prior adjustment already in the ledger,
    # so the correction stacks on the old amount — setting it to ``-delta`` alone would
    # drop the prior adjustment's contribution and re-open the exception.
    booked = review.projected_amount_cents

    reason = (
        f"forced reconciliation adjustment {assertions._money(booked)} on "
        f"{check.account_name} to zero the balance assertion at {asof_date} "
        f"(ledger {assertions._money(check.ledger_cents)} vs asserted "
        f"{assertions._money(check.asserted_cents)})"
    )
    if locked:  # only reachable with override
        reason += (
            f" (override: month closed; actor={actor.strip() or 'missing'}; "
            f"reason={override_reason.strip() or 'missing'})"
        )
    if existing is not None:
        reason += f" (revised from {assertions._money(old_amount)})"

    if locked and override:
        if repo_period_policy.get_state(conn, month) is None:
            raise repo_period_policy.PeriodTransitionError(
                "reopen this older close before adjusting the balance"
            )
        repo_period_policy.guard_months(
            conn,
            [month],
            override=True,
            actor=actor,
            reason=override_reason,
            operation_key=operation_key,
            affected_ids={
                "account_id": int(account_id),
                "assertion_id": int(row["id"]),
                **(
                    {}
                    if existing is None
                    else {"transaction_id": int(existing["id"])}
                ),
            },
            evidence={
                "action": (
                    "rebook_reconciliation_adjustment"
                    if existing is not None
                    else "create_reconciliation_adjustment"
                ),
                "asof_date": asof_date,
                "delta_cents": int(check.delta_cents),
                "booked_amount_cents": int(booked),
            },
        )

    if existing is not None:
        # Re-book: a backdated or edited transaction reopened the exception after a prior
        # adjustment. Move the existing adjustment (and its split) in place so the ledger
        # ties again — the amount-blind idempotency key would otherwise no-op this.
        txn_id = int(existing["id"])
        conn.execute("UPDATE transactions SET amount_cents=?, notes=? WHERE id=?",
                     (booked, reason, txn_id))
        conn.execute(
            "UPDATE transaction_splits SET amount_cents=?, memo='reconciliation adjustment (revised)' "
            "WHERE transaction_id=?",
            (booked, txn_id),
        )
        repo_close.record_audit(
            conn, month=month, entity="transaction", entity_id=txn_id,
            field="reconciliation_adjustment", old_value=old_amount, new_value=booked,
            reason=reason,
        )
        return AdjustmentResult(status="rebooked", account_id=account_id, asof_date=asof_date,
                                delta_cents=check.delta_cents, amount_cents=booked,
                                transaction_id=txn_id)

    txn_id = repo_ledger.insert_transaction(
        conn,
        account_id=account_id,
        posted_on=asof_date,
        description=f"Reconciliation adjustment — {check.account_name}",
        counterparty="Reconciliation adjustment",
        amount_cents=booked,
        source="adjustment",
        external_id=external_id,
        source_document_id=None,
        source_confidence=1.0,
        flow_kind=FlowKind.ADJUSTMENT,
        notes=reason,
        # Any locked month was already atomically reopened above through the
        # canonical audited FN-147 capability.
        closed_month_override=False,
    )
    if txn_id is None:  # (source, external_id) taken under a race — surface, don't fake success
        return AdjustmentResult(status="exists", account_id=account_id, asof_date=asof_date,
                                delta_cents=check.delta_cents, amount_cents=booked)

    category_id = repo_ledger.ensure_uncategorized(conn)
    repo_ledger.insert_split(conn, transaction_id=txn_id, category_id=category_id,
                             amount_cents=booked, memo="reconciliation adjustment")
    repo_close.record_audit(
        conn, month=month, entity="transaction", entity_id=txn_id,
        field="reconciliation_adjustment", old_value=None, new_value=booked,
        reason=reason,
    )
    return AdjustmentResult(status="created", account_id=account_id, asof_date=asof_date,
                            delta_cents=check.delta_cents, amount_cents=booked,
                            transaction_id=txn_id)
