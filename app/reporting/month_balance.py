"""Calendar cash balances on the caller's snapshot, independent of ledger totals."""
from __future__ import annotations

from datetime import date
from itertools import groupby
from sqlite3 import Connection, Row

from ..db import repo_assertions, repo_statement_reviews
from ..reconcile import adjust, assertions


def adjustments(conn: Connection, start: str, end: str, currency: str) -> list[dict]:
    """Explicit ledger corrections have no bank posting. Do not manufacture one."""
    rows = conn.execute("""SELECT t.id,t.account_id,t.posted_on,t.source,t.external_id,t.notes,t.amount_cents,
                                 a.name account_name,a.kind account_kind,t.source_document_id,
                                 s.id split_id,s.amount_cents split_cents
                          FROM transactions t JOIN accounts a ON a.id=t.account_id
                          LEFT JOIN transaction_splits s ON s.transaction_id=t.id
                          WHERE t.flow_kind='adjustment' AND t.posted_on BETWEEN ? AND ? AND a.currency=?
                          AND a.kind IN ('chequing','savings')
                          AND NOT EXISTS (SELECT 1 FROM v_posting_sources p WHERE p.transaction_id=t.id)
                          ORDER BY t.id,s.id""", (start, end, currency))
    result = []
    for txn, group in groupby(rows, key=lambda r: r['id']):
        parts = list(group)
        row = parts[0]
        if adjust.is_retired_adjustment(conn, row):
            continue
        amount = row['amount_cents']
        valid = (type(amount) is int and amount != 0
                 and all(type(p['split_cents']) is int and p['split_cents'] * amount > 0 for p in parts)
                 and sum(p['split_cents'] for p in parts) == amount)
        result.append(dict(id=txn, account_id=row['account_id'], posted_on=row['posted_on'],
                           source=row['source'], amount_cents=amount, meaning='adjustment', budget_cents=0,
                           description='Balance adjustment', account_name=row['account_name'],
                           account_kind=row['account_kind'], currency=currency, verified_at=None,
                           source_document_id=row['source_document_id'], sources=[], relationships=[],
                           invalid='' if valid else 'invalid_adjustment',
                           splits=[{'id': p['split_id'], 'amount_cents':p['split_cents']} for p in parts if p['split_id'] is not None]))
    return result


def _evidence(conn: Connection, row: Row, currency: str) -> dict | None:
    doc = row['source_document_id']
    if doc is None or type(row['asserted_cents']) is not int:
        return None
    review = repo_statement_reviews.get_for_document(conn, doc)
    if (review is None or review['currency'] != currency
            or type(review['closing_balance_cents']) is not int
            or (review['opening_balance_cents'] is not None and type(review['opening_balance_cents']) is not int)):
        return None
    # Use Reconcile's live attachment, approval, signed amount and exact-key
    # guard. Its ledger sum and ledger-minus-assertion delta are NOT our basis.
    return adjust._statement_evidence(conn, assertions.check_assertion(conn, row), currency)


def boundary(conn: Connection, account_id: int, through: str, currency: str) -> dict:
    """A previous month-end closes one report and opens the next. No extrapolation."""
    proof = dict(asof_date=None, assertion_id=None, source_document_id=None, asserted_cents=None,
                 expectation_id=None, link_id=None, review_id=None, revision=None, review_state=None)
    candidates = repo_assertions.list_assertions(conn, month=through[:7], account_id=account_id)
    for row in candidates:
        day = row['asof_date']
        proof.update(asof_date=day, assertion_id=row['id'], source_document_id=row['source_document_id'])
        try:
            valid = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid or day > through:
            return dict(proof, reason='untrusted_assertion')
        evidence = _evidence(conn, row, currency)
        if not evidence:
            # Reapproval can leave the original date key behind. Never fall
            # back past a withdrawn or detached source to an unrelated date.
            replacement = repo_assertions.audited_replacement(conn, row)
            if (replacement and through[:7] == replacement['asof_date'][:7]
                    and replacement['asof_date'] < day and _evidence(conn, replacement, currency)):
                continue
            return dict(proof, reason='untrusted_assertion')
        return dict(proof | evidence, asserted_cents=row['asserted_cents'],
                    reason='evidenced' if day == through else 'off_cycle')
    return dict(proof, reason='missing_assertion')


def amounts(rows: list[dict], opening: int | None, closing: int | None, *,
            consolidated: bool, observed: bool) -> dict:
    """Gross legs always remain on accounts. Only the combined view cancels pairs."""
    gross_in = sum(max(0, r['cash_cents']) for r in rows)
    gross_out = sum(max(0, -r['cash_cents']) for r in rows)
    removed_in = sum(max(0, r['eliminated_cents']) for r in rows) if consolidated else 0
    removed_out = sum(max(0, -r['eliminated_cents']) for r in rows) if consolidated else 0
    posted_in, posted_out = gross_in - removed_in, gross_out - removed_out
    movement = posted_in - posted_out if observed else None
    adjustments = sum(r['adjustment_cents'] for r in rows)
    computed = None if opening is None or movement is None else opening + movement + adjustments
    return {
        'opening_cents': opening,
        'gross_in_cents': gross_in if observed else None, 'gross_out_cents': gross_out if observed else None,
        'eliminated_in_cents': removed_in, 'eliminated_out_cents': removed_out,
        'posted_in_cents': posted_in if observed else None, 'posted_out_cents': posted_out if observed else None,
        'movement_cents': movement, 'adjustments_cents': adjustments,
        'computed_close_cents': computed, 'evidenced_close_cents': closing,
        'residual_cents': None if closing is None or computed is None else closing - computed,
    }
