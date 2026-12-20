"""Read accepted posting evidence once per ledger event on an existing snapshot."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from sqlite3 import Connection

from ..accounting.contract import currency_review_reason


_SOURCE_FIELDS = """source,source_id,revision,posted_on,amount_cents,currency,account_id,connection_id,
    source_document_id,card_last4,ownership,owner_member_id,is_current"""


def posting_detail(conn: Connection, transaction_id: int) -> dict:
    """Keep raw bank payloads, account credentials and private references off this wire."""
    params = (transaction_id,)
    sources = conn.execute(f"""SELECT {_SOURCE_FIELDS} FROM v_posting_sources
        WHERE transaction_id=? ORDER BY source,source_id""", params)
    events = conn.execute("""SELECT h.id,h.source,h.revision,h.state,h.reason,h.actor,h.created_at
        FROM intake_events h JOIN activity_subject_incarnations i ON i.incarnation=h.transaction_incarnation
        WHERE i.transaction_id=? ORDER BY h.id""", params)
    movement = conn.execute("""SELECT m.kind,m.amount_cents,m.principal_cents,m.interest_cents
        FROM movement_details m JOIN activity_subject_incarnations i ON i.incarnation=m.incarnation
        JOIN transactions t ON t.id=i.transaction_id AND m.amount_cents=t.amount_cents AND t.flow_kind='unknown'
        WHERE i.transaction_id=?""", params).fetchone()
    edges = conn.execute("""SELECT id,relationship_kind,source_transaction_id,target_transaction_id,
        status,created_at,revoked_at FROM transaction_relationships WHERE source_transaction_id=?
        OR target_transaction_id=? ORDER BY id""", (transaction_id,transaction_id))
    return {'sources': [dict(r) for r in sources], 'history': [dict(r) for r in events],
            'movement': dict(movement) if movement else None, 'relationships': [dict(r) for r in edges]}


def _invalid(entry: dict, currency: str) -> str:
    proofs, splits = entry['sources'], entry['splits']
    amount = entry['amount_cents']
    if (not amount or not splits or sum(s['amount_cents'] for s in splits) != amount
            or any((s['amount_cents'] > 0) != (amount > 0) or not s['amount_cents'] for s in splits)):
        return 'invalid_splits'
    if currency_review_reason(entry['currency'], currency):
        return 'currency_review'
    if any(p['account_id'] != entry['account_id'] or p['currency'] != entry['currency']
           or p['amount_cents'] != amount or p['posted_on'] != entry['posted_on'] for p in proofs):
        return 'conflicting_sources'
    try:
        if date.fromisoformat(entry['posted_on']).isoformat() != entry['posted_on']:
            return 'invalid_date'
    except (ValueError, TypeError):
        return 'invalid_date'
    if entry['movement']:
        if entry['movement_amount'] != amount or entry['flow_kind'] != 'unknown':
            return 'movement_changed'
        if entry['movement'] == 'debt_payment':
            expected = sorted(-n for n in (entry['principal_cents'],entry['interest_cents']) if n)
            if expected != sorted(s['amount_cents'] for s in splits):
                return 'movement_changed'
    return ''


def entries(conn: Connection, start: str, end: str, currency: str, *,
            transaction_ids: set[int] | None = None) -> list[dict]:
    """Select by evidenced posting date, not provisional capture or clearing time.

    Pull all proofs for each selected transaction, including another month's
    conflicting date. Never join many proofs to many splits before aggregation.
    """
    if transaction_ids is None:
        scope = """WITH selected AS (SELECT DISTINCT transaction_id FROM v_posting_sources
                   WHERE posted_on BETWEEN ? AND ?) """
        params = start, end
    else:
        if not transaction_ids:
            return []
        scope = """WITH selected AS (SELECT DISTINCT transaction_id FROM v_posting_sources
                   WHERE transaction_id IN (SELECT value FROM json_each(?))) """
        params = (json.dumps(sorted(transaction_ids)),)
    proofs = defaultdict(list)
    for row in conn.execute(scope + f"""SELECT transaction_id,description,{_SOURCE_FIELDS} FROM v_posting_sources
            JOIN selected USING(transaction_id) ORDER BY transaction_id,source,source_id""", params):
        proofs[row['transaction_id']].append(dict(row))
    allocations = defaultdict(list)
    for row in conn.execute(scope + """SELECT s.id,s.transaction_id,s.category_id,c.name category,
            c.kind category_kind,s.amount_cents,s.memo FROM selected JOIN transaction_splits s USING(transaction_id)
            JOIN categories c ON c.id=s.category_id ORDER BY s.transaction_id,s.id""", params):
        allocations[row['transaction_id']].append(dict(row))
    result = []
    for row in conn.execute(scope + """SELECT t.id,t.posted_on ledger_date,t.description,t.counterparty,
            t.account_id,a.kind account_kind,a.name account_name,a.currency,t.source,t.source_document_id,
            t.amount_cents,t.flow_kind,f.semantic_status,m.kind movement,m.amount_cents movement_amount,
            m.principal_cents,m.interest_cents,
            (SELECT MAX(h.created_at) FROM intake_events h WHERE h.transaction_incarnation=i.incarnation) verified_at,
            CASE WHEN lower(trim(t.notes)) IN ('one-off','recurring') THEN lower(trim(t.notes)) END frequency_note
        FROM selected d JOIN transactions t ON t.id=d.transaction_id JOIN accounts a ON a.id=t.account_id
        JOIN v_transaction_flow_status f ON f.transaction_id=t.id
        JOIN activity_subject_incarnations i ON i.transaction_id=t.id
        LEFT JOIN movement_details m ON m.incarnation=i.incarnation
        WHERE a.kind<>'investment' ORDER BY t.id""", params):
        sources = proofs[row['id']]
        entry = {**row, 'sources': sources, 'posted_on': sources[0]['posted_on'], 'splits': allocations[row['id']]}
        entry['invalid'] = _invalid(entry, currency)
        entry['source_changed'] = any(not p['is_current'] for p in sources)
        entry['meaning'] = entry['movement'] or entry['flow_kind']
        result.append(entry)
    return result
