"""Append-only monthly display labels. The posting, claims and splits stay original."""
import json
from sqlite3 import Connection, Row

from ..actions.category_state import category_state, state_digest
from ..db import repo_period_policy as periods
from . import posted
from .enrichment_evidence import FIELDS, Support, support
from .enrichment_labels import Labels, Sources, expense_categories, sources, target


class Conflict(ValueError):
    pass


def _receipt(row: Row) -> dict:
    return {**{key: row[key] for key in ('id', 'transaction_id', 'split_id', 'actor', 'operation_key', 'created_at')},
            **json.loads(row['request_json']), **json.loads(row['result_json'])}


def _target(conn: Connection, entry: dict):
    if len(entry['splits']) == 1:
        return target(conn, entry['id'], entry['splits'][0]['id'])
    return None


def apply_labels(conn: Connection, entries: list[dict]) -> None:
    """Read heads together. Fetch only the original receipts still referenced, never full histories."""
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
    latest = {txn: _receipt(row) for txn, row in heads.items() if row['id'] is not None}
    events = {event['operation_key']: event for event in latest.values()}
    inherited = {op for event in latest.values() for op in sources(event).values()} - events.keys()
    if inherited:
        events.update((r['operation_key'], _receipt(r)) for r in conn.execute('''SELECT * FROM metadata_events
            WHERE operation_key IN (SELECT value FROM json_each(?))''', (json.dumps(sorted(inherited)),)))
    categories = expense_categories(conn) if latest else {}
    for entry in entries:
        head = heads.get(entry['id'])
        event = latest.get(entry['id'])
        if entry['meaning'] == 'purchase':
            entry['_merchant_confirmed'] = bool(head and head['merchant_confirmed'])
        labels = Labels(_target(conn, entry), support(conn, entry), categories, events) if sources(event) else (
            Labels(None, Support(), {}, {}))
        labels.project(entry, event)


def _inspect(conn: Connection, transaction_id: int, currency: str, *, read_only: bool) -> tuple[dict, str, Labels]:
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
    categories = expense_categories(conn)
    labels = Labels(_target(conn, entry), evidence, categories, {r['operation_key']: r for r in history})
    active = labels.project(entry, last)
    months = dict(conn.execute('''SELECT DISTINCT p.month,c.event_id FROM v_metadata_periods p
        LEFT JOIN v_current_period_close_state c USING(month) WHERE p.transaction_id=?''', (transaction_id,)))
    lock = None
    if read_only:
        lock = 'read_only'
    elif set(months) & periods.locked_months(conn):
        lock = 'closed_period'
    elif len(entry['splits']) == 1 and not labels.posting:
        lock = 'unverified_posting'
    blocked = lock or evidence.blocked_by
    blockers = {key: lock or evidence.blocker(key) for key in FIELDS.values()}
    if not categories and not blockers['category_id']:
        blockers['category_id'] = 'no_expense_categories'
    revision = state_digest(dict(state=category_state(conn, transaction_id), life=dict(life), periods=months,
                                 target=labels.posting.identity if labels.posting else None, sources=entry['sources'],
                                 categories=categories, decisions=evidence.decisions, constraints=evidence.constraints,
                                 last=last['id'] if last else None, active=active, examples=evidence.examples,
                                 blocked=blocked, annotation_blockers=blockers))
    offer = {} if blocked else evidence.offer
    return {**entry, 'transaction_id': transaction_id, 'revision': revision, 'history': history,
            'offer': offer, 'allowed_fields': list(offer), 'examples': evidence.examples, 'blocked_by': blocked,
            'annotation_blockers': blockers, 'label_sources': active,
            'expense_categories': [{'id': c['id'], 'name': c['name']} for c in categories.values()],
            'can_undo': not lock and bool(active), 'months': sorted(months)}, life['incarnation'], labels


def inspect(conn: Connection, transaction_id: int, currency: str, *, read_only: bool = False) -> dict:
    return _inspect(conn, transaction_id, currency, read_only=read_only)[0]


def _change(state: dict, labels: Labels, action: str, supplied: dict, provenance: dict | None) -> Sources:
    """Return the live field sources this operation builds on (or restores)."""
    active = state['label_sources']
    if action == 'undo':
        if supplied or provenance is not None or not state['can_undo']:
            raise Conflict('No such label change available.')
        current = max((labels.events[key] for key in active.values()), key=lambda r: r['id'])
        # Undo only fields that are still effective. Don't revive a replaced category.
        previous = current.get('previous_sources', {})
        return labels.live({key: op for key, op in previous.items() if key in active})
    if not supplied or action not in ('annotate', 'set'):
        raise Conflict('No such label change available.')
    if action == 'annotate':
        if not provenance or provenance.keys() != supplied.keys():
            raise Conflict('Evidence required for each supplied label.')
    elif provenance is not None or any(state['offer'].get(k) != v for k, v in supplied.items()):
        raise Conflict('Use only exact offered labels for set.')
    for key, value in supplied.items():
        if reason := state['annotation_blockers'][key]:
            raise Conflict(reason)
        if key == 'category_id' and value not in labels.categories:
            raise Conflict('invalid_category')
        if not labels.support.accepts(key, value):
            raise Conflict('conflicting_evidence')
    if action == 'set':
        # The original exact-offer command replaces the server-offer layer.
        # It must not acquire the ability to erase unrelated client evidence.
        return {key: op for key, op in active.items() if labels.events[op]['action'] == 'annotate'}
    return active


def record(conn: Connection, transaction_id: int, currency: str, *, actor: str, operation_key: str,
           split_id: int, expected_revision: str, action: str, merchant: str | None = None,
           category_id: int | None = None, provenance: dict | None = None) -> dict:
    """Called in the authenticated adapter's BEGIN IMMEDIATE transaction."""
    supplied = {k: v for k, v in (('merchant', merchant), ('category_id', category_id)) if v is not None}
    command: dict = dict(action=action, expected_revision=expected_revision, **supplied)
    if provenance is not None:
        command['provenance'] = provenance
    request = json.dumps(command, sort_keys=True)
    prior = conn.execute('SELECT * FROM metadata_events WHERE operation_key=?', (operation_key,)).fetchone()
    if prior:
        if (prior['transaction_id'], prior['split_id'], prior['actor'], prior['request_json']) != (
            transaction_id, split_id, actor, request
        ):
            raise Conflict('Operation key already used.')
        receipt = _receipt(prior)
        posting = target(conn, transaction_id, split_id)
        if not posting or prior['incarnation'] != posting.incarnation or not posting.matches(receipt):
            raise Conflict('Posting or split replaced.')
        return receipt
    state, incarnation, labels = _inspect(conn, transaction_id, currency, read_only=False)
    periods.guard_months(conn, state['months'])
    if expected_revision != state['revision']:
        raise Conflict('Inspect the current posting and evidence again.')
    if not labels.posting or split_id != state['splits'][0]['id']:
        raise Conflict('Unsupported split.')
    previous = _change(state, labels, action, supplied, provenance)
    [split] = state['splits']
    original = dict(merchant=state['counterparty'] or state['description'], category_id=split['category_id'],
                    category=split['category'])
    before = {**original, **labels.values(state['label_sources'])}
    after = {**original, **labels.values(previous), **supplied}
    if category_id is not None:
        after['category'] = labels.categories[category_id]['name']
    if action != 'undo' and before == after:
        raise Conflict('Display labels are unchanged.')
    rule = {'set': 'account_exact_tokens_v2', 'annotate': 'client_evidence', 'undo': 'restore_previous'}[action]
    claims = [c for c in state['examples'] if action == 'set' and FIELDS[c['claim_kind']] in supplied]
    result = dict(before=before, after=after, replaces_event_id=state['metadata_event_id'],
                  previous_sources=previous, label_sources={**previous, **dict.fromkeys(supplied, operation_key)},
                  evidence=dict(rule=rule, claims=claims, target=labels.posting.identity,
                                bindings={key: labels.binding(key, value) for key, value in supplied.items()}))
    row = conn.execute('''INSERT INTO metadata_events
        (incarnation,transaction_id,split_id,actor,operation_key,request_json,result_json)
        VALUES (?,?,?,?,?,?,?) RETURNING *''',
        (incarnation, transaction_id, split_id, actor, operation_key, request, json.dumps(result))).fetchone()
    return _receipt(row)
