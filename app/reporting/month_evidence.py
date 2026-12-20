"""Read the owners, card evidence and active counterparts of a month, in batches."""
from __future__ import annotations

import json
from collections import defaultdict
from sqlite3 import Connection

from ..db import repo_card_holders, repo_period_statements, views
from ..reconcile import posting_rules
from . import posted


def statement_originals(conn, coverage, cash):
    ids = {d['source_document_id'] for s in coverage['sources'] for d in s.get('documents', ())}
    ids.update(a[boundary]['source_document_id'] for a in cash['accounts'] for boundary in ('opening','closing'))
    ids.discard(None)
    if not ids:
        return {}
    rows = conn.execute('''SELECT id, sha256 FROM source_documents
                           WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id''', (json.dumps(sorted(ids)),))
    return {str(doc): views.original_href(doc, digest) for doc, digest in rows}


def accounts(conn: Connection, currency: str) -> list[dict]:
    owners = defaultdict(set)
    for row in conn.execute("""SELECT b.account_id,b.ownership,b.owner_member_id,h.name
        FROM v_bank_bindings b LEFT JOIN household_members h ON h.id=b.owner_member_id
        WHERE b.included=1"""):
        owners[row['account_id']].add((row['ownership'], row['owner_member_id'], row['name']))
    result = []
    for account in repo_period_statements.accounts(conn):
        aid = account['id']
        # A shared household mapping is not evidence of joint legal ownership.
        mappings = owners[aid]
        assignment, member_id, owner = next(iter(mappings)) if len(mappings) == 1 else ('unknown', None, None)
        reason = ('investment' if account['kind'] == 'investment' else
                  'other_currency' if account['currency'] != currency else None)
        result.append({k: account[k] for k in ('id','name','kind','currency','is_active')} | {
            'excluded': reason, 'ownership': assignment, 'owner_member_id': member_id, 'owner': owner})
    return result


def _cards(conn, ids):
    found = defaultdict(set)
    for row in conn.execute("""WITH chosen AS (SELECT value id FROM json_each(?)), links AS (
          SELECT t.id transaction_id,e.id extraction_id FROM chosen c JOIN transactions t ON t.id=c.id
          JOIN ingest_extractions e ON e.transaction_id=t.id AND e.source_document_id=t.source_document_id
          WHERE t.source='receipt'
          UNION SELECT transaction_id,extraction_id FROM bank_receipt_evidence b
          JOIN chosen c ON c.id=b.transaction_id)
        SELECT l.transaction_id,e.extracted_json FROM links l JOIN ingest_extractions e ON e.id=l.extraction_id
        WHERE e.doc_kind='receipt' AND e.review_status IN ('auto','approved') AND json_valid(e.extracted_json)
        AND NOT EXISTS (SELECT 1 FROM ingest_extractions n WHERE n.source_document_id=e.source_document_id
                        AND n.id>e.id AND (n.review_status<>'auto' OR n.extracted_json<>e.extracted_json))""", (ids,)):
        receipt = json.loads(row['extracted_json'])
        if not isinstance(receipt, dict):
            continue
        unreadable = receipt.get('unreadable_fields', [])
        if isinstance(unreadable, list) and 'card_last4' not in unreadable and isinstance(receipt.get('card_last4'), str):
            found[row['transaction_id']].add(receipt['card_last4'])
    return found


def _card(entry, receipts, known):
    evidence = receipts | {p['card_last4'] for p in entry['sources'] if p['card_last4']}
    digits = {v for v in evidence if isinstance(v, str) and v.isascii() and v.isdigit() and len(v)==4}
    suffix = next(iter(digits)) if len(digits) == 1 else None
    card = known.get((entry['account_id'], suffix), {})
    return {'last4': suffix, 'role': card.get('role'), 'name': card.get('display_name') or None,
            'conflict': len(digits) > 1}


def _relationships(conn, ids):
    return [dict(row) for row in conn.execute("""WITH chosen AS (SELECT value FROM json_each(?))
        SELECT id,relationship_kind,source_transaction_id,target_transaction_id,status,
               created_by='system:intake' AS automated FROM transaction_relationships
        WHERE status='active' AND (source_transaction_id IN chosen OR target_transaction_id IN chosen)
        ORDER BY id""", (ids,))]


def attach(conn: Connection, entries: list[dict], currency: str, disputed: set[int]) -> dict[int, dict]:
    """Resolve both ends (including other months), without moving a leg or multiplying a split."""
    here = {r['id']: r for r in entries}
    if not here:
        return {}
    ids = json.dumps(sorted(here))
    edges = _relationships(conn, ids)
    outside = {edge[k] for k in ('source_transaction_id','target_transaction_id') for edge in edges} - here.keys()
    peers = {row['id']: row for row in posted.entries(conn, '', '', currency, transaction_ids=outside)
             if not row['invalid']}
    all_rows = here | peers
    cards = {(c['account_id'], c['card_last4']):c for c in repo_card_holders.listing(conn) if c['account_id']}
    receipts = _cards(conn, ids)
    subscriptions = conn.execute("""SELECT account_id,merchant FROM subscription_watchlist_decisions
                                      WHERE decision='subscription'""").fetchall()
    recurring = {(row['account_id'], row['merchant']) for row in subscriptions}
    for row in entries:
        row['relationships'] = []
        row['card'] = _card(row, receipts[row['id']], cards)
        label = (row['counterparty'] or row['description']).strip()
        frequency = row.pop('frequency_note')
        if row['meaning']=='purchase' and (row['account_id'], label) in recurring:
            frequency = 'unknown' if frequency == 'one-off' else 'recurring'
        row['frequency'] = frequency or 'unknown'
    for edge in edges:
        a, b = edge['source_transaction_id'], edge['target_transaction_id']
        if edge.pop('automated') and edge['relationship_kind'] == 'transfer_pair' and disputed.intersection((a, b)):
            edge.update(recorded_status=edge['status'], status='disputed')
        for current, other in ((a,b), (b,a)):
            if current not in here:
                continue
            if edge['status'] == 'disputed':
                here[current]['semantic_status'] = 'missing_relationship'
            peer = all_rows.get(other)
            summary = {k: peer[k] for k in ('id','account_id','account_kind','account_name','amount_cents',
                                           'posted_on','currency','meaning','source_changed')} if peer else None
            here[current]['relationships'].append({**edge, 'peer': summary})
    return all_rows


def _event_references(row) -> set[str]:
    # An unsupported breakdown has no classified meaning, but its explicit
    # REF still constrains identity. ORIGINAL and COUNTERPART are other events.
    parsed = posting_rules._references(' '.join(row['description'].upper().split()))
    inline = parsed[1].get('REF') if parsed else None
    return set(filter(None, (inline, row['reference_hash'])))


def _reference_conflicts(conn, candidates) -> set[int]:
    claims = defaultdict(set)
    conflicts = set()
    for row in candidates:
        references = _event_references(row)
        if len(references) > 1:
            conflicts.add(row['id'])
        for ref in references:
            claims[row['account_id'], ref].add(row['id'])
    if not claims:
        return conflicts

    # Like intake, check across dates and amounts. Include accepted evidence
    # even when the bank has since replaced its current observation.
    peers = conn.execute("""WITH evidence AS (
        SELECT s.id,b.account_id,o.description,f.reference_hash
        FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id
        JOIN bank_posting_facts f ON f.observation_id=o.id
        JOIN bank_accounts a ON a.connection_id=s.connection_id AND a.provider_account_id=o.provider_account_id
        JOIN v_bank_bindings b ON b.bank_account_id=a.id AND b.included=1 AND b.role='primary'
        WHERE o.kind!='removed' AND o.pending=0
        UNION ALL SELECT NULL,account_id,description,reference_hash FROM v_posting_sources)
        SELECT * FROM evidence WHERE account_id IN (SELECT value FROM json_each(?))
          AND (reference_hash<>'' OR description LIKE '%REF:%')""",
        (json.dumps(sorted({aid for aid, _ in claims})),))
    for peer in peers:
        for ref in _event_references(peer):
            conflicts.update(claims.get((peer['account_id'], ref), set()) - {peer['id']})
    return conflicts


def unallocated(conn, coverage, accounts):
    """A verified standalone debit may explain cash without creating an installment or a split."""
    unlinked = {r['source_id']:r for r in coverage['rows']
                if r['source']=='bank' and r['state'] in ('held','retry')}
    if not unlinked:
        return []
    # The cash report determines historical scope from these debits as well as ledger rows.
    eligible = {a['id']:a for a in accounts if not a['excluded'] and a['kind'] in ('chequing','savings')}
    result = []
    candidates = conn.execute("""SELECT s.id,s.observation_id,o.description,f.reference_hash,
            b.account_id,b.owner_member_id,b.ownership,verified.created_at AS verified_at
        FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id
        JOIN bank_posting_facts f ON f.observation_id=o.id
        JOIN bank_accounts a ON a.connection_id=s.connection_id AND a.provider_account_id=o.provider_account_id
        JOIN v_bank_bindings b ON b.bank_account_id=a.id AND b.included=1 AND b.role='primary'
        JOIN activity_subject_incarnations i ON i.bank_subject_id=s.id
        -- A retry blocked before classification changes coverage, not the last
        -- assessment of this exact observation. Never carry proof to a revision.
        JOIN intake_events verified ON verified.id=(
            SELECT e.id FROM intake_events e
            WHERE e.incarnation=i.incarnation AND e.revision=o.id AND e.source='bank'
              AND e.state!='retry'
              AND e.reason NOT IN ('account_out_of_scope','access_interrupted','closed_period')
            ORDER BY e.id DESC LIMIT 1)
          AND verified.state='held' AND verified.reason='unsupported_breakdown'
        WHERE s.id IN (SELECT value FROM json_each(?)) AND o.kind!='removed' AND o.pending=0
          AND o.amount_cents<0 AND o.currency=a.currency AND o.currency=?
          AND NOT EXISTS (SELECT 1 FROM bank_associations h WHERE h.subject_id=s.id)
          AND NOT EXISTS (SELECT 1 FROM bank_exclusions x WHERE x.subject_id=s.id)
          -- Each possible overlap must resolve to a different current posting
          -- on this primary binding. An unlinked statement line still competes.
          AND NOT EXISTS (
              SELECT 1 FROM (
                  SELECT t.id transaction_id FROM transactions t WHERE t.account_id=b.account_id
                    AND t.amount_cents=o.amount_cents
                    AND t.posted_on BETWEEN date(o.posted_on,'-7 days') AND date(o.posted_on,'+7 days')
                  UNION ALL
                  SELECT CASE WHEN l.match_status IN ('matched','promoted') AND l.currency=o.currency
                              THEN l.matched_transaction_id END
                  FROM statement_lines l WHERE l.account_id=b.account_id
                    AND l.review_disposition='active' AND l.is_pending=0
                    AND l.amount_cents=o.amount_cents AND l.posted_on=o.posted_on
              ) candidate
              WHERE NOT EXISTS (SELECT 1 FROM v_bank_associations h
                  JOIN bank_subjects k ON k.id=h.subject_id AND k.observation_id=h.observation_id
                  WHERE h.transaction_id=candidate.transaction_id AND h.binding_id=b.id AND k.id<>s.id))
          AND NOT EXISTS (SELECT 1 FROM bank_subjects other JOIN bank_observations n ON n.id=other.observation_id
              WHERE other.id!=s.id AND other.connection_id=s.connection_id AND n.kind!='removed' AND n.pending=0
              AND (n.pending_predecessor IN (o.pending_predecessor,s.provider_transaction_id)
                   OR other.provider_transaction_id=o.pending_predecessor))
          AND NOT COALESCE((SELECT wrong FROM activity_review_events e WHERE e.incarnation=i.incarnation
              ORDER BY e.id DESC LIMIT 1),0)
        ORDER BY s.id""", (json.dumps(sorted(unlinked)), coverage['currency'])).fetchall()
    conflicts = _reference_conflicts(conn, candidates)
    for row in candidates:
        if row['id'] in conflicts:
            continue
        issue = unlinked[row['id']]
        account = eligible.get(row['account_id'])
        if not account or issue['revision']!=row['observation_id'] or issue['account_id']!=account['id']:
            continue
        proof = {k:issue[k] for k in ('source','source_id','revision','connection_id','account_id',
                                      'amount_cents','posted_on','currency','source_document_id')}
        proof.update(description=row['description'], is_current=True, card_last4=None,
                     ownership=row['ownership'], owner_member_id=row['owner_member_id'])
        result.append({**proof, 'id':-row['id'], 'account_name':account['name'], 'account_kind':account['kind'],
                       'sources':[proof], 'splits':[], 'relationships':[], 'meaning':'unallocated',
                       'semantic_status':'unknown','flow_kind':'unknown','source_changed':False,
                       'budget_cents':0, 'verified_at':row['verified_at'], 'invalid':'', 'movement':None,
                       'interest_cents':None,'principal_cents':None, 'frequency':'unknown', 'card':None})
    return result
