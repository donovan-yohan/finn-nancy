"""Corroborate an independently validated purchase. Receipts never supply its flow."""
from __future__ import annotations

import re
from datetime import date
from sqlite3 import Connection
from typing import TYPE_CHECKING

from ..banking.receipts import attachment_terms, receipt_selection
from ..db import repo_period_policy
from ..ingest.schemas import ExtractedReceipt
from . import feed
from .descriptor_normalization import normalize_descriptor_v2
from .posting_rules import Meaning, classify, reference_hash

if TYPE_CHECKING:
    from .intake_sources import Event


def receipt_account(conn: Connection, receipt: ExtractedReceipt, explicit: int | None) -> int | None:
    """A scoped registration is evidence. A name, observation or default is not."""
    if explicit is not None and (type(explicit) is not int or explicit <= 0):
        return None
    if 'card_last4' in receipt.unreadable_fields:
        return None
    card = receipt.card_last4
    if not card:
        return explicit
    if not re.fullmatch(r'[0-9]{4}', card):
        return None
    rows = conn.execute('''SELECT h.account_id, r.role, a.kind, a.is_active
        FROM card_holders h JOIN accounts a ON a.id=h.account_id
        LEFT JOIN card_roles r ON r.cardholder_id=h.id AND r.account_id=h.account_id
        WHERE h.card_last4=? LIMIT 2''', (card,)).fetchall()
    if not rows:
        return explicit
    if len(rows) != 1 or (explicit is not None and rows[0]['account_id'] != explicit):
        return None
    row = rows[0]
    if not row['is_active'] or row['kind'] != 'credit':
        return None
    return row['account_id'] if row['role'] else explicit


def _same_purchase(receipt: ExtractedReceipt, *, posted_on: str, meaning: Meaning,
                   merchant: str | None, card: str | None, reference: str | None) -> bool:
    if meaning.flow != 'purchase' or (card and receipt.card_last4 and card != receipt.card_last4):
        return False
    if {'currency', 'total_cents', 'purchased_on', 'card_last4', 'merchant'}.intersection(receipt.unreadable_fields):
        return False
    if meaning.reference and reference and meaning.reference != reference:
        return False
    reference = reference or meaning.reference
    # The extraction has no dedicated reference field. Only the same standalone
    # REF suffix as the posting grammar is eligible, never numbers in a name.
    name = receipt.merchant.strip()
    shared = False
    if ':' in name:
        name, _, ref = name.rpartition(' ')
        if ':' in name or not ref.upper().startswith('REF:'):
            return False
        digest = reference_hash(ref[4:])
        if not digest or (reference and digest != reference):
            return False
        shared = digest == reference
    try:
        posted = date.fromisoformat(posted_on)
        lag = (posted - date.fromisoformat(receipt.purchased_on)).days
        if posted.isoformat() != posted_on or not 0 <= lag <= (7 if shared else 0):
            return False
        if (meaning.reason == 'source_marker' and merchant and meaning.merchant
                and normalize_descriptor_v2(merchant).value != normalize_descriptor_v2(meaning.merchant).value):
            return False
        source_name = merchant or meaning.merchant
        if not name or not source_name:
            return shared
        actual = normalize_descriptor_v2(name).value
        return any(c.isalpha() for c in actual) and actual == normalize_descriptor_v2(source_name).value
    except (TypeError, ValueError):
        return False


def receipt_matches(conn: Connection, event: Event, transaction_id: int) -> bool:
    """Prove one provisional receipt; the posting writer owns uniqueness and locks."""
    rows = conn.execute('''SELECT e.extracted_json,e.proposed_account_id,t.posted_on,t.counterparty
        FROM transactions t JOIN accounts a ON a.id=t.account_id
        JOIN source_documents d ON d.id=t.source_document_id
        JOIN ingest_extractions e ON e.transaction_id=t.id AND e.source_document_id=d.id
        WHERE t.id=? AND t.source='receipt' AND t.flow_kind='purchase' AND t.recon_status='uncleared'
        AND t.account_id=? AND t.amount_cents=? AND a.currency=? AND a.is_active=1
        AND t.external_id='rcpt:'||substr(d.sha256,1,16) AND d.kind='receipt' AND e.doc_kind='receipt'
        AND d.status IN ('staged','processed') AND e.review_status IN ('auto','approved')
        AND NOT EXISTS (SELECT 1 FROM ingest_extractions newer WHERE newer.source_document_id=d.id
                        AND newer.id>e.id AND (newer.review_status<>'auto' OR newer.extracted_json<>e.extracted_json))
        AND NOT EXISTS (SELECT 1 FROM bank_receipt_decisions WHERE transaction_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM bank_associations WHERE transaction_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM bank_receipt_evidence WHERE transaction_id=t.id)
        LIMIT 2''', (transaction_id, event.account_id, event.amount_cents, event.currency)).fetchall()
    if len(rows) != 1 or event.source not in ('bank', 'statement'):
        return False
    row = rows[0]
    raw = row['extracted_json']
    if attachment_terms(raw) != (event.amount_cents, row['posted_on'], event.currency):
        return False
    try:
        receipt = ExtractedReceipt.model_validate_json(raw)
    except ValueError:
        return False
    return (row['counterparty'] == receipt.merchant
            and receipt_account(conn, receipt, row['proposed_account_id']) == event.account_id
            and _same_purchase(receipt, posted_on=event.posted_on, meaning=event.meaning,
                               merchant=event.merchant, card=event.card, reference=event.reference))


def has_unplaced_receipt(conn: Connection, event: Event) -> bool:
    """Check provisional fallbacks outside the writer's account and date window.

    A fallback can block a second purchase, never establish a match.
    """
    if event.meaning.flow != 'purchase':
        return False
    rows = conn.execute('''SELECT t.account_id, e.proposed_account_id, e.extracted_json,
            t.posted_on BETWEEN date(:day,'-7 days') AND date(:day,'+7 days') AS nearby
        FROM transactions t JOIN accounts a ON a.id=t.account_id
        JOIN ingest_extractions e ON e.transaction_id=t.id AND e.source_document_id=t.source_document_id
        WHERE t.source='receipt' AND t.recon_status='uncleared' AND t.amount_cents=:amount
        AND a.currency=:currency AND e.doc_kind='receipt'
        AND NOT EXISTS (SELECT 1 FROM v_bank_associations WHERE transaction_id=t.id)''',
        {'day': event.posted_on, 'amount': event.amount_cents, 'currency': event.currency})
    for row in rows:
        try:
            receipt = ExtractedReceipt.model_validate_json(row['extracted_json'])
        except ValueError:
            return True
        dated = attachment_terms(row['extracted_json']) and 'purchased_on' not in receipt.unreadable_fields
        if dated and (not row['nearby'] or row['account_id'] == event.account_id):
            continue
        account = receipt_account(conn, receipt, row['proposed_account_id'])
        if account != row['account_id'] or account == event.account_id:
            return True
    return False


def unlisted_overlap(conn: Connection, *, amount: int, currency: str, day: str | None) -> bool:
    """A fallback date cannot limit the search. A cleared receipt is not a new attachment target."""
    return conn.execute('''SELECT 1 FROM transactions t JOIN accounts a ON a.id=t.account_id
        WHERE t.amount_cents=:amount AND a.currency=:currency AND (
            (:day IS NULL AND (t.source IN ('bank_feed','statement')
                OR EXISTS (SELECT 1 FROM bank_associations WHERE transaction_id=t.id)))
            OR (t.source='receipt' AND EXISTS (SELECT 1 FROM statement_lines WHERE matched_transaction_id=t.id)
                AND (:day IS NULL OR t.posted_on BETWEEN date(:day,'-7 days') AND date(:day,'+7 days'))))
        LIMIT 1''', {'day': day, 'amount': amount, 'currency': currency}).fetchone() is not None


def attach_purchase(conn: Connection, *, extraction_id: int, receipt: ExtractedReceipt,
                    target: dict, account_id: int | None, home_currency: str) -> dict | None:
    """Require current accepted source evidence, not a merchant edited on the ledger."""
    if (account_id != target['account_id'] or target['flow_kind'] != 'purchase'
            or target['source'] not in ('statement', 'bank_feed')):
        return None
    extraction = conn.execute('SELECT * FROM ingest_extractions WHERE id=?', (extraction_id,)).fetchone()
    if (not extraction or not receipt_selection(conn, extraction)
            or ExtractedReceipt.model_validate_json(extraction['extracted_json']) != receipt):
        return None
    txn = target['id']
    eligible = conn.execute('''SELECT 1 FROM transactions t JOIN accounts a ON a.id=t.account_id
        WHERE t.id=? AND a.is_active=1 AND a.currency=?
        AND t.amount_cents=(SELECT SUM(amount_cents) FROM transaction_splits WHERE transaction_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM bank_receipt_evidence WHERE transaction_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM bank_receipt_decisions WHERE transaction_id=t.id)
        AND NOT COALESCE((SELECT wrong FROM activity_review_events WHERE incarnation=?
                          ORDER BY id DESC LIMIT 1),0)''', (txn, home_currency, target['incarnation'])).fetchone()
    if not eligible:
        return None
    sources = conn.execute('''SELECT p.*,o.merchant,
        (SELECT i.state FROM intake_events i WHERE i.source=p.source AND i.incarnation=p.incarnation
            AND i.revision=p.revision AND i.transaction_incarnation=? AND i.state IN ('posted','linked')
            ORDER BY i.id DESC LIMIT 1) AS accepted,
        (SELECT wrong FROM activity_review_events WHERE incarnation=p.incarnation ORDER BY id DESC LIMIT 1) AS disputed
        FROM v_posting_sources p LEFT JOIN bank_observations o ON p.source='bank' AND o.id=p.revision
        WHERE p.transaction_id=?''', (target['incarnation'], txn)).fetchall()
    if not any(source['accepted'] == 'posted' for source in sources):
        return None
    for source in sources:
        if (not source['accepted'] or not source['is_current'] or source['disputed']
                or source['account_id'] != account_id or source['currency'] != home_currency
                or source['amount_cents'] != target['amount_cents'] or source['posted_on'] != target['posted_on']):
            return None
        meaning = classify(source['description'], source['amount_cents'], code=source['source_code'] or '')
        if not _same_purchase(receipt, posted_on=source['posted_on'], meaning=meaning,
                              merchant=source['merchant'], card=source['card_last4'], reference=source['reference_hash']):
            return None
    try:
        return feed.attach_receipt(conn, extraction_id=extraction_id, transaction_id=txn,
                                   operation_key=f'intake:receipt:{extraction_id}', actor='system:intake',
                                   reason='unique_posted_purchase', home_currency=home_currency)
    except repo_period_policy.PeriodPolicyError:
        return None
