"""Append-only monthly display labels. The posting, claims and splits stay original."""
import json
from sqlite3 import Connection, Row

from ..actions.category_state import category_state, state_digest
from ..db import repo_period_policy as periods
from . import posted
from .enrichment_evidence import Support, support


class Conflict(ValueError):
    pass


def _receipt(row: Row) -> dict:
    return {**{key: row[key] for key in ('id', 'transaction_id', 'split_id', 'actor', 'operation_key', 'created_at')},
            **json.loads(row['request_json']), **json.loads(row['result_json'])}


def _project(entry: dict, event: dict | None, evidence: Support) -> None:
    entry.update(display_merchant=None, metadata_event_id=None)
    for split in entry['splits']:
        split.update(display_category=None, display_category_id=None)
    if not event or event['action'] == 'undo' or not evidence.offer:
        return
    [split] = entry['splits']
    if split['id'] != event['split_id']:
        return
    # A new confirmation, correction or withdrawal supersedes the old offer.
    # Don't transfer authority to another example that happens to agree.
    for claim in event['evidence']['claims']:
        if claim not in evidence.examples:
            continue
        if claim['claim_kind'] == 'canonical_merchant' and event.get('merchant') == claim['canonical_name']:
            entry.update(display_merchant=claim['canonical_name'], metadata_event_id=event['id'])
        if claim['claim_kind'] == 'expense_category' and event.get('category_id') == claim['category_id']:
            split.update(display_category=claim['category_name'], display_category_id=claim['category_id'])
            entry['metadata_event_id'] = event['id']


def apply_labels(conn: Connection, entries: list[dict]) -> None:
    """One lookup per batch. Only revalidate evidence for purchases with labels."""
    heads = {r['txn']: r for r in conn.execute('''WITH chosen AS (SELECT value FROM json_each(?)), confirmed AS (
        SELECT transaction_id FROM v_active_merchant_resolution_claims
        WHERE claim_kind='canonical_merchant' AND transaction_id IN chosen
        UNION
        SELECT l.matched_transaction_id FROM statement_lines l
        JOIN v_active_merchant_resolution_claims c ON c.statement_line_id=l.id
        WHERE c.claim_kind='canonical_merchant' AND c.transaction_id IS NULL AND l.matched_transaction_id IN chosen
          AND l.review_disposition='active' AND l.match_status IN ('matched','promoted'))
        SELECT i.transaction_id txn,i.transaction_id IN confirmed merchant_confirmed,h.*
        FROM activity_subject_incarnations i LEFT JOIN metadata_events h
          ON h.id=(SELECT max(id) FROM metadata_events WHERE incarnation=i.incarnation) AND h.transaction_id=i.transaction_id
        WHERE i.transaction_id IN chosen''',
        (json.dumps([entry['id'] for entry in entries]),))}
    for entry in entries:
        head = heads.get(entry['id'])
        event = _receipt(head) if head and head['id'] is not None else None
        if entry['meaning'] == 'purchase':
            entry['_merchant_confirmed'] = bool(head and head['merchant_confirmed'])
        _project(entry, event, support(conn, entry) if event and event['action'] == 'set' else Support())


def _inspect(conn: Connection, transaction_id: int, currency: str, *, read_only: bool) -> tuple[dict, str]:
    life = conn.execute('''SELECT i.incarnation,i.revision,min(p.posted_on) day,
        (SELECT max(id) FROM activity_review_events WHERE incarnation=i.incarnation) review_event_id
        FROM activity_subject_incarnations i JOIN v_posting_sources p USING(transaction_id)
        WHERE i.transaction_id=? GROUP BY i.incarnation''', (transaction_id,)).fetchone()
    if not life:
        raise LookupError
    rows = posted.entries(conn, life['day'], life['day'], currency, transaction_ids={transaction_id})
    if not rows:
        raise LookupError
    [entry] = rows
    history = [_receipt(r) for r in conn.execute('SELECT * FROM metadata_events WHERE incarnation=? ORDER BY id',
                                                (life['incarnation'],))]
    last = history[-1] if history else None
    evidence = support(conn, entry)
    _project(entry, last, evidence)
    months = dict(conn.execute('''SELECT DISTINCT p.month,c.event_id FROM v_metadata_periods p
        LEFT JOIN v_current_period_close_state c USING(month) WHERE p.transaction_id=?''', (transaction_id,)))
    blocked = evidence.blocked_by
    if read_only:
        blocked = 'read_only'
    elif set(months) & periods.locked_months(conn):
        blocked = 'closed_period'
    revision = state_digest(dict(state=category_state(conn, transaction_id), life=dict(life), periods=months,
                                 last=last['id'] if last else None, examples=evidence.examples, blocked=blocked))
    offer = {} if blocked else evidence.offer
    return {**entry, 'transaction_id': transaction_id, 'revision': revision, 'history': history,
            'offer': offer, 'allowed_fields': list(offer), 'examples': evidence.examples, 'blocked_by': blocked,
            'can_undo': not blocked and entry['metadata_event_id'] is not None, 'months': sorted(months)}, life['incarnation']


def inspect(conn: Connection, transaction_id: int, currency: str, *, read_only: bool = False) -> dict:
    return _inspect(conn, transaction_id, currency, read_only=read_only)[0]


def record(conn: Connection, transaction_id: int, currency: str, *, actor: str, operation_key: str,
           split_id: int, expected_revision: str, action: str, merchant: str | None = None,
           category_id: int | None = None) -> dict:
    """Called in the authenticated adapter's BEGIN IMMEDIATE transaction."""
    labels = {k: v for k, v in (('merchant', merchant), ('category_id', category_id)) if v is not None}
    request = json.dumps(dict(action=action, expected_revision=expected_revision, **labels), sort_keys=True)
    prior = conn.execute('SELECT * FROM metadata_events WHERE operation_key=?', (operation_key,)).fetchone()
    if prior:
        if (prior['transaction_id'], prior['split_id'], prior['actor'], prior['request_json']) != (
            transaction_id, split_id, actor, request
        ):
            raise Conflict('Operation key already used.')
        return _receipt(prior)
    state, incarnation = _inspect(conn, transaction_id, currency, read_only=False)
    periods.guard_months(conn, state['months'])
    if expected_revision != state['revision'] or state['blocked_by']:
        raise Conflict('Inspect the current posting and evidence again.')
    [split] = state['splits']
    if split_id != split['id'] or any(state['offer'].get(k) != v for k, v in labels.items()):
        raise Conflict('Unsupported split or labels.')
    if not (action == 'set' and labels or action == 'undo' and not labels and state['can_undo']):
        raise Conflict('No such label change available.')
    original = dict(merchant=state['counterparty'] or state['description'], category_id=split['category_id'],
                    category=split['category'])
    before = dict(merchant=state['display_merchant'] or original['merchant'],
                  category_id=split['display_category_id'] or original['category_id'],
                  category=split['display_category'] or original['category'])
    after = {**original, **labels}
    claims = [c for c in state['examples'] if c['claim_kind'] == 'canonical_merchant' and merchant
              or c['claim_kind'] == 'expense_category' and category_id]
    if category_id:
        after['category'] = next(c['category_name'] for c in claims if c['category_id'] == category_id)
    if action == 'set' and before == after:
        raise Conflict('Display labels are unchanged.')
    result = dict(before=before, after=after, replaces_event_id=state['metadata_event_id'],
                  evidence={'rule': 'restore_original' if action == 'undo' else 'account_exact_tokens_v2',
                            'claims': claims})
    row = conn.execute('''INSERT INTO metadata_events
        (incarnation,transaction_id,split_id,actor,operation_key,request_json,result_json)
        VALUES (?,?,?,?,?,?,?) RETURNING *''',
        (incarnation, transaction_id, split_id, actor, operation_key, request, json.dumps(result))).fetchone()
    return _receipt(row)
