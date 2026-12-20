"""Coverage separates unavailable sources, unresolved rows and optional refinement."""
from __future__ import annotations

from datetime import UTC, datetime
from sqlite3 import Connection

from ..db.repo_activity import month_bounds
from ..reconcile.intake_links import disputed_pairs
from . import posted
from .source_coverage import source_coverage


def _unlinked(conn: Connection, start: str, end: str):
    # The accepted observation, not its latest replacement, owns a booking.
    # Same-month disputes already appear on that booking. A replacement
    # moved to a different month is also a gap in its new month, never income.
    return conn.execute("""
        WITH inputs AS (
            SELECT 'bank' source,s.id source_id,o.id revision,b.account_id,
                o.connection_id,NULL source_document_id,o.posted_on,o.currency,o.amount_cents,i.incarnation,
                CASE WHEN h.observation_id IS NOT NULL THEN 'source_changed'
                     WHEN o.pending THEN 'pending' WHEN b.id IS NULL THEN 'mapping_needed'
                     WHEN f.observation_id IS NULL THEN 'historical_evidence' END blocker
            FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id
            JOIN activity_subject_incarnations i ON i.bank_subject_id=s.id
            LEFT JOIN v_bank_associations h ON h.subject_id=s.id
            LEFT JOIN bank_observations accepted ON accepted.id=h.observation_id
            LEFT JOIN bank_posting_facts f ON f.observation_id=o.id
            LEFT JOIN bank_accounts ba ON ba.connection_id=s.connection_id AND ba.provider_account_id=o.provider_account_id
            LEFT JOIN v_bank_bindings b ON b.bank_account_id=ba.id
            WHERE o.kind<>'removed' AND o.posted_on BETWEEN :start AND :end AND (b.id IS NULL OR b.included=1)
            AND (h.observation_id IS NULL OR accepted.posted_on NOT BETWEEN :start AND :end)
            AND NOT EXISTS (SELECT 1 FROM bank_exclusions x WHERE x.subject_id=s.id AND x.observation_id=o.id)
            AND NOT (o.pending AND EXISTS (
                SELECT 1 FROM bank_observations n JOIN bank_subjects k ON k.observation_id=n.id
                WHERE n.connection_id=s.connection_id AND n.pending_predecessor=s.provider_transaction_id
                AND n.kind<>'removed' AND n.pending=0 AND n.provider_account_id=o.provider_account_id))
            UNION ALL
            SELECT 'statement',l.id,l.review_revision,l.account_id,NULL,l.source_document_id,
                l.posted_on,l.currency,l.amount_cents,i.incarnation,
                CASE WHEN l.is_pending THEN 'pending' WHEN l.account_id IS NULL THEN 'mapping_needed'
                     WHEN q.incarnation IS NULL THEN 'unmatched' END
            FROM statement_lines l JOIN activity_subject_incarnations i ON i.statement_line_id=l.id
            LEFT JOIN statement_reviews r ON r.source_document_id=l.source_document_id
            LEFT JOIN statement_intake q ON q.incarnation=i.incarnation AND q.line_revision=l.review_revision
                AND q.review_revision=r.revision
            WHERE l.review_disposition='active' AND l.match_status IN ('unmatched','needs_review')
            AND l.posted_on BETWEEN :start AND :end
        ) SELECT x.source,x.source_id,x.revision,x.account_id,x.connection_id,x.source_document_id,
            x.posted_on,x.currency,x.amount_cents,COALESCE(x.blocker,h.reason,'awaiting_posting') reason,
            CASE WHEN x.blocker IS NOT NULL THEN 'held' ELSE COALESCE(h.state,'retry') END state,
            h.id event_id,h.created_at
        FROM inputs x LEFT JOIN intake_events h ON h.id=(SELECT a.id FROM intake_events a
            WHERE a.incarnation=x.incarnation AND a.revision=x.revision ORDER BY a.id DESC LIMIT 1)
        ORDER BY x.source,x.source_id""", dict(start=start,end=end))


def _ledger_issue(entry: dict, disputed: dict[int, int]) -> dict | None:
    reason = entry['invalid']
    if not reason:
        if entry['id'] in disputed:
            reason = 'disputed_relationship'
        elif entry['source_changed']:
            reason = 'source_changed'
        elif entry['semantic_status'] == 'missing_relationship':
            reason = 'missing_relationship'
        elif entry['meaning'] == 'unknown':
            reason = 'unknown_flow'
        elif entry['meaning'] == 'purchase' and any(s['category']=='Uncategorized' for s in entry['splits']):
            reason = 'broad_purchase'
        else:
            return None
    broad = reason == 'broad_purchase'
    amount = entry['amount_cents']
    if broad:
        amount = sum(s['amount_cents'] for s in entry['splits'] if s['category']=='Uncategorized')
    retained = reason == 'source_changed' and (
        entry['semantic_status'] == 'complete' or entry['movement'] is not None)
    return {'source':'ledger', 'source_id':entry['id'], 'transaction_id':entry['id'],
            'account_id':entry['account_id'], 'posted_on':entry['posted_on'], 'currency':entry['currency'],
            'amount_cents':amount, 'reason':reason, 'state':'posted' if broad else 'held',
            'included':broad or retained, 'blocking':not broad}


def _groups(rows: list[dict]) -> list[dict]:
    groups = {}
    for row in rows:
        bucket = {k:row[k] for k in ('reason','currency','included','blocking')}
        group = groups.setdefault(tuple(bucket.values()), {**bucket, 'count':0, 'amount_cents':0, 'known_count':0})
        group['count'] += 1
        if row['amount_cents'] is not None:
            group['amount_cents'] += row['amount_cents']
            group['known_count'] += 1
    return [{**g, 'amount_cents':g['amount_cents'] if g['known_count'] else None} for g in groups.values()]


def coverage(conn: Connection, month: str, currency: str, *, now: int, entries=None) -> dict:
    start,end = month_bounds(month)
    sources = source_coverage(conn, month, now=now)
    if entries is None:
        entries = posted.entries(conn, start, end, currency)
    rows = [dict(r, transaction_id=None, included=False, blocking=r['reason']!='pending')
            for r in _unlinked(conn, start, end)]
    disputed = (disputed_pairs(conn, currency) if any(
        r['meaning'] in {'internal_transfer', 'card_payment'} for r in entries) else {})
    rows.extend(issue for entry in entries if (issue := _ledger_issue(entry, disputed)))
    # A complete statement can cover a short feed. The feed status is still
    # visible; a healthy connection alone never satisfies a statement policy.
    covered = {s['account_id'] for s in sources if s['source']=='statement' and s['complete']
               and any(d['period_start_on'] and d['period_start_on']<=start and d['period_end_on']
                       and d['period_end_on']>=end for d in s['documents'])}
    full_feeds = {s['account_id'] for s in sources if s['source'] == 'bank' and s['complete']}
    for s in sources:
        account = s['account_id']
        if s['source'] == 'statement':
            # Reconciling a statement only certifies the dates it actually covers.
            partial = account not in covered and account not in full_feeds
            if s['complete'] and partial:
                s['reason'] = 'partial_period'
            s['blocking'] = not s['complete'] or partial
        else:
            s['blocking'] = not s['complete'] and account not in covered
    complete = bool(sources) and not any(v['blocking'] for v in sources+rows)
    return {'month':month, 'start_on':start, 'end_on':end, 'currency':currency,
            'as_of':datetime.fromtimestamp(now, UTC).isoformat(), 'complete':complete,
            'sources':sources, 'groups':_groups(rows), 'rows':rows}
