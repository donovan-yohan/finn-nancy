"""Private reads for the existing reconciliation forms. Coverage is a separate report."""
from __future__ import annotations

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import get_settings
from ..db import engine, repo_assertions, repo_statement_expectations
from ..reconcile import adjust, assertions
from ..web.routes import recon
from .auth import require_api_token
from .finance_schemas import HttpId
from .private_json import PrivateJSONRoute

router = APIRouter(prefix='/api/reconcile', tags=['reconciliation'],
                   dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


def _month(request: Request, month: str) -> str:
    try:
        if (request.query_params.multi_items() != [('month', month)]
                or repo_statement_expectations.normalize_month(month) != month):
            raise ValueError
    except ValueError:
        raise HTTPException(422, 'Supply one month=YYYY-MM.') from None
    return month


def _pick(row, names: str) -> dict:
    return {key: row[key] for key in names.split()}


def _readback(line_id: int, month: str) -> str:
    return f'/api/reconcile/lines/{line_id}?month={month}'


def _form(path: str, **fields) -> dict:
    return {'path': f'/recon/{path}', 'fields': fields}


def _transaction(row) -> dict:
    return {
        'transaction_id': row['id'], 'href': f"/api/finance/transactions/{row['id']}",
        **_pick(row, 'posted_on description counterparty account_id account_name amount_cents '
                     'currency flow_kind recon_status cleared_on source source_document_id'),
    }


def _credit_evidence(row) -> dict:
    return _pick(row, 'statement_line_id statement_line_revision source_document_id source_anchor_id '
                      'statement_period period_month document_name account_id account_name account_kind '
                      'raw_description amount_cents currency posted_on match_status row_confidence '
                      'source_kind locator_kind adapter_id adapter_version')


def _pair_candidate(row) -> dict:
    return {
        'transaction_id': row.get('transaction_id', row.get('id')),
        **_pick(row, 'account_id account_name posted_on description counterparty amount_cents '
                     'currency flow_kind recon_status source source_document_id source_document_name'),
        'splits': [_pick(s, 'split_id category_id category_name category_kind amount_cents')
                   for s in row['splits']],
    }


class _Review(recon.DecisionScope):
    """One query-only snapshot. Statement and ledger posting months can differ."""

    def __init__(self, conn: sqlite3.Connection, month: str):
        super().__init__(conn, month)
        self.readbacks: dict[int, str] = {}

    def scope(self) -> dict:
        return {'month': self.month, 'locked': self.locked, 'read_only': self.settings.read_only}

    def item(self, item) -> dict:
        line = item['line']
        in_match_review = line['match_status'] == 'needs_review'
        path = f"line/{line['id']}"
        fields = {'month': self.month, 'expected_revision': line['review_revision']}
        actions = {}
        if item['can_ignore']:
            actions['ignore'] = _form(f'{path}/ignore', **fields)
        if choices := item['flow_kinds']:
            actions['promote'] = {**_form(f'{path}/promote', **fields), 'flow_kinds': choices}
        matches = []
        for candidate in item['candidates']:
            txn = candidate['txn']
            confirm = None
            if candidate['can_confirm']:
                confirm = _form(f'{path}/confirm', **fields, transaction_id=txn['id'])
            matches.append({**_transaction(txn), 'score': candidate['score'], 'confirm': confirm})
        return {
            'line': _pick(line, 'id source_document_id original_name statement_period posted_on '
                                'raw_description account_id amount_cents currency is_pending flow_kind '
                                'match_status match_method match_score match_rationale matched_transaction_id '
                                'source_anchor_id row_confidence review_revision'),
            'readback': _readback(line['id'], self.month), 'in_match_review': in_match_review,
            'candidates': matches, 'actions': actions,
        }

    def document(self, doc, unresolved: dict | None) -> dict:
        scope = unresolved['scope'].copy() if unresolved else recon.document_scope(self.conn, doc['id'])
        rows = scope.pop('rows')
        actions = {}
        if self.writable(*scope['affected_months']):
            for action in ('rerun', 'unreconcile'):
                actions[action] = _form(f"doc/{doc['id']}/{action}", month=self.month)
            if unresolved and unresolved['assignment_revision'] is not None:
                actions['assign-account'] = _form(f"doc/{doc['id']}/assign-account", month=self.month,
                                                  expected_revision=unresolved['assignment_revision'])
        return {
            **doc, 'needs_account': unresolved is not None,
            'lines': [{'line_id': r['id'], 'match_status': r['match_status'],
                       'matched_transaction_id': r['matched_transaction_id'],
                       'readback': _readback(r['id'], self.month)} for r in rows if r['month'] == self.month],
            'whole_document': {**scope, 'line_count': len(rows), 'actions': actions},
        }

    def credit_readback(self, line) -> str | None:
        # Positive-flow review can use the review envelope as a fallback. The
        # ordinary line route uses only an active expectation or declared month.
        line_id = line['statement_line_id']
        if line_id in self.readbacks:
            return self.readbacks[line_id]
        try:
            declared = repo_statement_expectations.normalize_month(line['statement_period'])
        except ValueError:
            return None
        return _readback(line_id, declared)

    def intake(self, item) -> dict:
        line = item['line']
        actions = {}
        readback = self.credit_readback(line)
        if (readback and item['recoverable'] and self.writable(line['posted_on'][:7],
                                                              line['statement_period'][:7] or self.month)):
            actions['recover'] = _form(f"positive/line/{line['statement_line_id']}/recover",
                                       month=self.month, operation_key=item['operation_key'],
                                       evidence_fingerprint=item['evidence_fingerprint'])
        return {'line': {**_credit_evidence(line), **_pick(line, 'is_pending account_currency')},
                **_pick(item, 'recoverable blockers'), 'actions': actions,
                'readback': readback}

    def proposal(self, subject, proposal) -> dict:
        path = f"positive/{subject['transaction_id']}"
        candidate = proposal['candidate']
        fields = {'month': self.month, 'evidence_fingerprint': proposal['evidence_fingerprint']}
        key = proposal['operation_key']
        actions = {}
        if self.writable(subject['posted_on'][:7]) and (not candidate or self.writable(candidate['posted_on'][:7])):
            if proposal['state'] == 'suppressed':
                actions['restore'] = _form(f'{path}/restore', **fields, operation_key=f'{key}:restore',
                                           proposal_key=proposal['proposal_key'])
            elif proposal['proposal_kind'] == 'classification':
                actions['accept-classification'] = _form(f'{path}/accept-classification', **fields,
                                                         operation_key=key, flow_kind=proposal['proposed_flow_kind'])
            else:
                fields['proposal_key'] = proposal['proposal_key']
                actions['reject'] = _form(f'{path}/reject', **fields, operation_key=f'{key}:reject')
                if not proposal['requires_allocation'] or proposal['allocation_options']:
                    actions['accept-pair'] = _form(f'{path}/accept-pair', **fields, operation_key=key)
        return {
            **_pick(proposal, 'proposal_key proposal_kind state proposed_flow_kind relationship_kind '
                              'candidate_transaction_id proposed_candidate_flow_kind requires_allocation '
                              'allocation_options projected_effect_cents confidence_pct reasons'),
            'candidate': _pair_candidate(candidate) if candidate else None, 'actions': actions,
        }

    def acceptance(self, subject, accepted) -> dict:
        candidate = accepted['candidate']
        event_id = accepted['event_id']
        actions = {}
        same_scope = self.conn.execute('''SELECT 1 FROM positive_flow_decision_events
            WHERE id=? AND statement_line_id=? AND selected_statement_month=?''',
            (event_id, subject['statement_line_id'], self.month)).fetchone()
        if (same_scope and self.writable(subject['posted_on'][:7])
                and (not candidate or self.writable(candidate['posted_on'][:7]))):
            actions['undo'] = _form(f'positive/acceptance/{event_id}/undo', month=self.month,
                                    evidence_fingerprint=accepted['undo_fingerprint'],
                                    operation_key=accepted['operation_key'])
        return {**_pick(accepted, 'event_id proposed_flow_kind relationship_kind accepted_relationship_id '
                                  'selected_category allocation_explicit undo_fingerprint'),
                'candidate': _pair_candidate(candidate) if candidate else None, 'actions': actions}

    def positive_review(self, review) -> dict:
        subject = review['subject']
        accepted = review['acceptance']
        return {
            'subject': {**_credit_evidence(subject), **_pick(subject, 'transaction_id flow_kind recon_status '
                                                                      'semantic_status semantic_reason')},
            'readback': self.credit_readback(subject), 'status': review['status'],
            'proposals': [self.proposal(subject, p) for p in review['proposals']],
            'acceptance': self.acceptance(subject, accepted) if accepted else None,
        }


def assertion_evidence(review: adjust.AdjustmentReview, *, read_only: bool, on_close: bool = False) -> dict:
    check = review.check
    month = check.asof_date[:7]
    existing = review.existing
    actions = {}
    if not read_only and not review.blocked_by and review.locked == on_close:
        fields = {'account_id': check.account_id, 'asof_date': check.asof_date,
                  'assertion_id': check.assertion_id, 'evidence_fingerprint': review.fingerprint}
        if on_close:
            fields['month'] = month
        actions['adjust'] = {'path': '/close/assertion/adjust' if on_close else '/recon/assertion/adjust',
                             'fields': fields}
    return {
        'month': month, 'read_only': read_only, 'locked': review.locked, 'close_state': review.close_state,
        'current_snapshot_id': review.current_snapshot_id, 'assertion_id': check.assertion_id,
        'account_id': check.account_id, 'account_name': check.account_name, 'currency': review.currency,
        'asof_date': check.asof_date, 'source_document_id': check.source_document_id,
        'statement_period': check.statement_period, 'status': check.status,
        'statement_evidence': None if review.statement_evidence is None else {
            **review.statement_evidence, 'href': f'/api/review/statements/{check.source_document_id}',
        },
        'asserted_cents': check.asserted_cents, 'ledger_cents': check.ledger_cents,
        'delta_cents': check.delta_cents, 'adjustment_cents': -check.delta_cents,
        'projected_amount_cents': review.projected_amount_cents,
        'adjustment': None if existing is None else {
            'transaction_id': existing['id'], 'href': f"/api/finance/transactions/{existing['id']}",
            **_pick(existing, 'account_id posted_on flow_kind amount_cents split_id split_cents category_id'),
        },
        'blocked_by': review.blocked_by, 'actions': actions,
        'readback': f'/api/reconcile/assertions/{check.account_id}/{check.asof_date}',
    }


@router.get('/assertions/{account_id}/{asof_date}')
def assertion_readback(request: Request, account_id: HttpId, asof_date: str):
    try:
        if request.query_params or date.fromisoformat(asof_date).isoformat() != asof_date:
            raise ValueError
    except ValueError:
        raise HTTPException(422, 'Supply one account and YYYY-MM-DD in the path only.') from None
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        row = repo_assertions.get_assertion_by_account_date(conn, account_id, asof_date)
        if row is None:
            raise HTTPException(404, 'No assertion for this account and date.')
        review = adjust.review_adjustment(conn, assertions.check_assertion(conn, row))
        return assertion_evidence(review, read_only=settings.read_only)


@router.get('/decisions')
def decisions(month: str = Depends(_month)):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        view = _Review(conn, month)
        data = recon.decision_context(view)
        unresolved = {d['id']: d for d in data['unresolved_docs']}
        documents = [view.document(doc, unresolved.get(doc['id'])) for doc in data['doc_summaries']]
        view.readbacks = {r['line_id']: r['readback'] for doc in documents for r in doc['lines']}
        return {
            **view.scope(), 'accounts': [dict(row) for row in data['accounts']],
            'documents': documents,
            'balance_discrepancies': [
                assertion_evidence(review, read_only=view.settings.read_only)
                for review in adjust.scan_adjustment_reviews(conn, month=month)
            ],
            'positive_flow_intake': [view.intake(i) for i in data['positive_flow_intake']],
            'positive_flow_reviews': [view.positive_review(r) for r in data['positive_flow_reviews']],
            'review_items': [view.item(item) for item in data['review_items']],
        }


@router.get('/lines/{line_id}')
def line_evidence(line_id: HttpId, month: str = Depends(_month)):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        line = recon.scoped_line(conn, line_id, month)
        view = _Review(conn, month)
        txn = conn.execute('''SELECT t.*, a.name AS account_name, a.currency AS currency
                              FROM transactions t JOIN accounts a ON a.id=t.account_id WHERE t.id=?''',
                           (line['matched_transaction_id'],)).fetchone()
        return {**view.scope(), **view.item(view.line_item(line, line['account_currency'])),
                'document_status': line['document_status'], 'transaction': _transaction(txn) if txn else None}
