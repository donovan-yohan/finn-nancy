"""Deterministic single-event admission. No similarity score or metadata is authority."""
from __future__ import annotations

from collections import Counter
from sqlite3 import Connection

from ..db import repo_ledger, repo_period_policy, repo_statements
from . import feed, receipt_posting
from .intake_sources import Event, Hold
from .posting_rules import classify

_MOVEMENTS = {'debt_draw', 'debt_payment', 'interest_charge', 'withdrawal', 'investment_transfer'}


def _key(text: str) -> str:
    return ' '.join(text.casefold().split())


def cohort(rows) -> Counter:
    """See competing unconsumed peers before applying the first association."""
    counts = Counter()
    for row in rows:
        if row['pending'] or row['blocker'] or not row['account_id']:
            continue
        base = row['source'], row['origin'], row['account_id'], row['amount_cents'], row['posted_on']
        counts[base] += 1
        reference = row['reference_hash'] or classify(
            row['description'], row['amount_cents'], code=row['code'] or '').reference
        if reference:
            counts['reference', *base[:3], reference] += 1
        else:
            counts['unreferenced', *base] += 1
        if row['predecessor']:
            counts['predecessor', row['origin'], row['predecessor']] += 1
    return counts


def _transaction_key(conn: Connection, transaction_id: int) -> str:
    return conn.execute('SELECT incarnation FROM activity_subject_incarnations WHERE transaction_id=?',
                        (transaction_id,)).fetchone()[0]


def _guard_dispute(conn: Connection, incarnation: str) -> None:
    latest = conn.execute('SELECT wrong FROM activity_review_events WHERE incarnation=? ORDER BY id DESC LIMIT 1',
                          (incarnation,)).fetchone()
    if latest and latest['wrong']:
        raise Hold('disputed')


def _book(conn: Connection, event: Event) -> int:
    if event.role != 'primary':
        raise Hold('corroboration_only')
    meaning = event.meaning
    if meaning.flow == 'unknown':
        raise Hold(meaning.reason)
    movement = meaning.flow in _MOVEMENTS
    transaction_id = repo_ledger.insert_transaction(
        conn, account_id=event.account_id, posted_on=event.posted_on, description=event.description,
        counterparty=event.merchant, amount_cents=event.amount_cents,
        source='bank_feed' if event.source == 'bank' else 'statement', external_id=event.external_id,
        source_document_id=None if event.source == 'bank' else event.origin, source_confidence=1,
        flow_kind='unknown' if movement else meaning.flow)
    if transaction_id is None:
        raise Hold('prior_booking')
    if movement:
        conn.execute("""INSERT INTO movement_details(incarnation,kind,amount_cents,principal_cents,interest_cents)
            VALUES (?,?,?,?,?)""", (_transaction_key(conn, transaction_id), meaning.flow, event.amount_cents,
                                    meaning.principal_cents, meaning.interest_cents))
    parts = [(event.amount_cents, '')]
    if meaning.flow == 'debt_payment':
        parts = [(-meaning.principal_cents, 'Principal'), (-meaning.interest_cents, 'Interest charged')]
    category_id = repo_ledger.ensure_uncategorized(conn)
    for amount, memo in parts:
        if amount:
            repo_ledger.insert_split(conn, transaction_id=transaction_id, category_id=category_id,
                                     amount_cents=amount, memo=memo)
    return transaction_id


def _compare(event: Event, row) -> str:
    """Distinct stable identifiers at one source do not cancel a real repeat."""
    other = classify(row['description'], row['amount_cents'], code=row['source_code'] or '')
    reference = row['reference_hash'] or other.reference
    same_ref = event.reference and reference == event.reference
    origin = row['connection_id'] if event.source == 'bank' else row['source_document_id']
    if event.source == row['source'] and event.origin == origin:
        if same_ref:
            raise Hold('duplicate_reference')
        return 'distinct'
    if not row['is_current']:
        return 'conflict'
    if event.card and row['card_last4'] and event.card != row['card_last4']:
        return 'conflict' if same_ref else 'distinct'
    if event.reference and reference and not same_ref:
        return 'other_reference'
    # Reference agreement establishes identity, not agreement on loan terms
    # or the target of a refund or transfer.
    meaning = event.meaning
    if (other.flow != meaning.flow or other.principal_cents != meaning.principal_cents
            or other.interest_cents != meaning.interest_cents
            or (meaning.related and other.related and meaning.related != other.related)):
        return 'conflict'
    if same_ref and row['posted_on'] == event.posted_on:
        return 'reference'
    same_name = _key(event.description) == _key(row['description']) or (
        event.meaning.merchant and event.meaning.merchant == other.merchant)
    if same_name and row['posted_on'] == event.posted_on:
        return 'posted_details'
    return 'weak'


def _reserve_overlap(conn: Connection, event: Event, peers, matches) -> tuple[None, str]:
    """Count proven repeats without selecting which bank ID cleared a statement.

    Each matching statement posting covers at most one occurrence. Only siblings
    that independently reached this point in the current writer can establish
    an excess. A retry must still see the previously booked siblings.
    """
    if (event.source != 'bank' or event.role != 'primary' or event.meaning.flow != 'purchase'
            or event.reference or event.card):
        raise Hold('ambiguous_overlap')
    for row, evidence in matches:
        if (len(evidence) != 1 or evidence[0]['source'] != 'statement' or row['source'] != 'statement'
                or evidence[0]['description'] != event.description or evidence[0]['card_last4']
                or row['posted_on'] != event.posted_on or evidence[0]['posted_on'] != event.posted_on):
            raise Hold('ambiguous_overlap')
        _guard_dispute(conn, row['incarnation'])
        repo_period_policy.guard_transaction_write(conn, row['id'], extra_month=event.posted_on[:7])
    group = ('reserved', event.binding_id, event.posted_on, event.amount_cents,
             event.description, event.merchant, frozenset(r['incarnation'] for r, _ in matches))
    peers[group] += 1
    if peers[group] <= len(matches):
        raise Hold('ambiguous_overlap')
    return None, 'additional_purchase'


def _existing(conn: Connection, event: Event, peers) -> tuple[int | None, str]:
    possible = conn.execute("""SELECT t.*, i.incarnation, COALESCE(m.kind,t.flow_kind) meaning,
               (SELECT SUM(amount_cents) FROM transaction_splits WHERE transaction_id=t.id) split_total
        FROM transactions t JOIN activity_subject_incarnations i ON i.transaction_id=t.id
        LEFT JOIN movement_details m ON m.incarnation=i.incarnation
        WHERE t.id IN (
            SELECT id FROM transactions WHERE account_id=:account AND amount_cents=:amount
              AND posted_on BETWEEN date(:day,'-7 days') AND date(:day,'+7 days')
            UNION
            SELECT transaction_id FROM v_posting_sources WHERE account_id=:account AND amount_cents=:amount
              AND posted_on BETWEEN date(:day,'-7 days') AND date(:day,'+7 days')
        )""", {'account': event.account_id, 'amount': event.amount_cents, 'day': event.posted_on})
    matches = []
    booked_sibling = False
    by_reference = False
    different_reference = False
    uncertain = receipt_posting.has_unplaced_receipt(conn, event)
    for row in possible:
        evidence = conn.execute('SELECT * FROM v_posting_sources WHERE transaction_id=?', (row['id'],)).fetchall()
        if (not evidence and row['source'] == 'receipt' and row['meaning'] == event.meaning.flow
                and row['split_total'] == event.amount_cents
                and receipt_posting.receipt_matches(conn, event, row['id'])):
            matches.append((row, evidence))
            continue
        checks = {_compare(event, r) for r in evidence}
        if 'distinct' in checks:
            if (event.source == 'bank' and len(evidence) == 1 and evidence[0]['source'] == 'bank'
                    and evidence[0]['posted_on'] == event.posted_on
                    and evidence[0]['description'] == event.description):
                booked_sibling = True
            continue
        # Ledger edits cannot erase the overlap or rewrite the date on the original.
        # Receipts, in contrast, may legitimately have a different purchase date.
        if (not evidence or 'conflict' in checks or row['meaning'] != event.meaning.flow
                or row['account_id'] != event.account_id or row['amount_cents'] != event.amount_cents
                or (row['source'] in {'statement', 'bank_feed'}
                    and any(r['posted_on'] != row['posted_on'] for r in evidence))
                or row['split_total'] != event.amount_cents
                or any(r['account_id'] != event.account_id or r['currency'] != event.currency
                       or r['amount_cents'] != event.amount_cents for r in evidence)):
            uncertain = True
            continue
        if 'other_reference' in checks:
            different_reference = True
            continue
        if event.source == 'statement' and any(r['source'] == 'statement' for r in evidence):
            raise Hold('statement_overlap')
        if checks.intersection({'reference', 'posted_details'}):
            by_reference = 'reference' in checks
            matches.append((row, evidence))
        else:
            uncertain = True
    # References from two different institutions need not share a namespace.
    # Disregard other IDs only when a unique positive match proves this one.
    if uncertain or (different_reference and not by_reference):
        raise Hold('ambiguous_overlap')
    if not matches:
        return None, event.meaning.reason
    base = event.source, event.origin, event.account_id, event.amount_cents, event.posted_on
    if (len(matches) > 1 or (booked_sibling and not by_reference)
            or (peers[base] != 1 and (not by_reference or peers['unreferenced', *base]))):
        return _reserve_overlap(conn, event, peers, matches)
    target, _ = matches[0]
    _guard_dispute(conn, target['incarnation'])
    repo_period_policy.guard_transaction_write(conn, target['id'], extra_month=event.posted_on[:7])
    return target['id'], 'unique_posting'


def reconcile(conn: Connection, event: Event, peers) -> tuple[str, bool, str]:
    _guard_dispute(conn, event.incarnation)
    if event.predecessor and peers['predecessor', event.origin, event.predecessor] > 1:
        raise Hold('competing_replacement')
    if event.meaning.flow == 'unknown':
        raise Hold(event.meaning.reason)
    existing, reason = _existing(conn, event, peers)
    if event.reference:
        if peers['reference', event.source, event.origin, event.account_id, event.reference] != 1:
            raise Hold('duplicate_reference')
        # Check outside the candidate date/amount window too. A changed amount
        # under an accepted ID must not look like an unrelated new purchase.
        if conn.execute('''SELECT 1 FROM intake_events e JOIN activity_subject_incarnations i
                ON i.incarnation=e.transaction_incarnation JOIN transactions t ON t.id=i.transaction_id
                WHERE e.reference_hash=? AND t.account_id=? AND t.id IS NOT ? LIMIT 1''',
                (event.reference, event.account_id, existing)).fetchone():
            raise Hold('duplicate_reference')
    transaction_id = existing or _book(conn, event)
    if event.source == 'bank':
        request = feed.canonical(dict(incarnation=event.incarnation, observation=event.revision,
                                      binding=event.binding_id, rule=reason))
        feed.record(conn, event.id, event.revision, event.binding_id, request=request,
                    operation_key=f'intake:{event.incarnation}:{event.revision}',
                    result={'status': 'matched' if existing else 'booked', 'transaction_id': transaction_id},
                    actor='system:intake', reason=reason)
    else:
        repo_statements.set_match(conn, event.id, status='matched' if existing else 'promoted',
                                  transaction_id=transaction_id, method='exact' if existing else '',
                                  score=1.0, rationale=reason)
        repo_statements.mark_cleared(conn, transaction_id, event.posted_on)
    return _transaction_key(conn, transaction_id), not existing, reason
