"""Private review snapshots. All decisions still go through the existing forms."""
from __future__ import annotations

import json
from math import isfinite

from fastapi import APIRouter, Depends, HTTPException, Query

from ..banking.receipts import ReceiptComparison, receipt_comparison
from ..config import get_settings
from ..db import engine, repo_documents, repo_statement_expectations, repo_statement_reviews, views
from ..ingest.schemas import ExtractedReceipt
from ..web.processing import review_target
from ..web.routes.manage import ACCOUNT_KINDS
from .auth import require_api_token
from .finance_schemas import HttpId
from .private_json import PrivateJSONRoute

router = APIRouter(prefix='/api/review', tags=['review'], dependencies=[Depends(require_api_token)],
                   route_class=PrivateJSONRoute)


def _fields(row, *names):
    return {name: row[name] for name in names}


def _accounts(conn):
    return [dict(row) for row in conn.execute(
        'SELECT id, name, institution, kind, currency, is_active FROM accounts ORDER BY name, id'
    )]


@router.get('')
def pending_reviews(before_doc_id: HttpId | None = None, limit: int = Query(50, ge=1, le=100)):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        rows = conn.execute('''SELECT d.id, d.kind, d.sha256,
                (SELECT e.id FROM ingest_extractions e WHERE e.source_document_id=d.id
                 AND e.review_status='pending' ORDER BY e.id DESC LIMIT 1) AS extraction_id
            FROM source_documents d WHERE d.status='needs_review' AND (? IS NULL OR d.id < ?)
            ORDER BY d.id DESC LIMIT ?''', (before_doc_id, before_doc_id, limit + 1)).fetchall()
    return {
        'read_only': settings.read_only,
        'items': [{
            'doc_id': row['id'], 'kind': row['kind'], 'extraction_id': row['extraction_id'],
            'detail_href': f"/api/review/documents/{row['id']}",
            'original_href': views.original_href(row['id'], row['sha256']),
        } for row in rows[:limit]],
        'next_before_doc_id': rows[limit - 1]['id'] if len(rows) > limit else None,
    }


def _receipt(conn, extraction, pending, home_currency, *, writable, receipt_token):
    try:
        receipt = ExtractedReceipt.model_validate_json(extraction['extracted_json'])
    except ValueError:
        return None, ReceiptComparison()
    evidence = {
        'merchant': receipt.merchant, 'purchased_on': receipt.purchased_on,
        'total_cents': receipt.total_cents, 'currency': receipt.currency,
        'category_guess': receipt.category_guess, 'unreadable_fields': receipt.unreadable_fields,
        'confidence': receipt.confidence if isfinite(receipt.confidence) else None,
    }
    if not pending:
        return evidence, ReceiptComparison()
    return evidence, receipt_comparison(conn, extraction['extracted_json'], home_currency,
                                        writable=writable, receipt_token=receipt_token)


@router.get('/documents/{doc_id}')
def review_document(doc_id: HttpId):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        doc = repo_documents.processing_document(conn, doc_id)
        if doc is None:
            raise HTTPException(404, 'Document not found.')
        target = review_target(doc)
        original = views.original_href(doc_id, doc['sha256'])
        extraction = conn.execute('''SELECT id, doc_kind, review_status, transaction_id, extracted_json,
                proposed_account_id, proposed_category_id FROM ingest_extractions
            WHERE source_document_id=? ORDER BY id DESC LIMIT 1''', (doc_id,)).fetchone()
        receipt = attachment = separate_purchase = None
        receipt_token = target.key if target and target.kind == 'receipt' and original else None
        comparison = ReceiptComparison()
        if extraction and extraction['doc_kind'] == doc['kind'] == 'receipt':
            receipt, comparison = _receipt(
                conn, extraction, target and target.kind == 'receipt', settings.home_currency,
                writable=not settings.read_only and bool(original), receipt_token=receipt_token)
            if extraction['review_status'] == 'approved' and extraction['transaction_id'] is not None:
                link = (extraction['id'], doc_id, extraction['transaction_id'])
                attachment = conn.execute('''SELECT transaction_id, reason FROM bank_receipt_evidence
                    WHERE extraction_id=? AND source_document_id=? AND transaction_id=?''', link).fetchone()
                separate_purchase = conn.execute('''SELECT transaction_id, reason FROM bank_receipt_decisions
                    WHERE extraction_id=? AND source_document_id=? AND transaction_id=?
                    AND decision='separate_purchase' ''', link).fetchone()
        return {
            'doc_id': doc_id, **_fields(doc, 'kind', 'status', 'sha256', 'mime_type'),
            'original_href': original,
            'read_only': settings.read_only, 'home_currency': settings.home_currency,
            'review_kind': target.kind if target else None,
            'extraction': _fields(extraction, 'id', 'doc_kind', 'review_status', 'transaction_id',
                                  'proposed_account_id', 'proposed_category_id') if extraction else None,
            'receipt_token': receipt_token, 'receipt': receipt,
            'candidates': comparison.candidates, 'candidate_revision': comparison.candidate_revision,
            'attachment': dict(attachment) if attachment else None,
            'separate_purchase': dict(separate_purchase) if separate_purchase else None,
            'accounts': _accounts(conn), 'account_kinds': sorted(ACCOUNT_KINDS),
            'expense_categories': [dict(row) for row in conn.execute(
                "SELECT id, name FROM categories WHERE kind='expense' ORDER BY name, id"
            )],
            'statement_href': f'/api/review/statements/{doc_id}' if doc['review_id'] else None,
        }


def _source_locator(line, imported) -> dict | None:
    """Return evidence coordinates, never arbitrary text from an anchor."""
    if line['source_locator_kind'] in ('page', 'page_region'):
        return {'kind': 'page', 'page_number': line['source_page_number']}
    if line['source_locator_kind'] != 'raw_row' or imported is None:
        return None
    try:
        locator = json.loads(line['source_locator_json'])
    except (TypeError, ValueError, RecursionError):
        return None
    adapter = imported['adapter_id']
    if not isinstance(locator, dict) or locator.get('kind') != 'raw_row' or locator.get('adapter') != adapter:
        return None
    if adapter == 'mapped_csv':
        number = locator.get('row_number')
        if type(number) is int and 2 <= number <= imported['row_count'] + 1:
            return {'kind': 'raw_row', 'adapter': adapter, 'row_number': number}
    elif adapter in ('ofx_xml', 'ofx_sgml'):
        index, tag = locator.get('transaction_index'), locator.get('tag')
        if type(index) is int and 1 <= index <= imported['row_count'] and tag in ('STMTTRN', 'STMTTRNP'):
            return {'kind': 'raw_row', 'adapter': adapter, 'transaction_index': index, 'tag': tag}
    return None


@router.get('/statements/{doc_id}')
def statement_review_detail(doc_id: HttpId):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        doc = repo_documents.get_document(conn, doc_id)
        if doc is None or doc['kind'] != 'statement':
            raise HTTPException(404, 'Statement review not found.')
        try:
            detail = repo_statement_reviews.detail(conn, doc_id)
        except ValueError:
            raise HTTPException(404, 'Statement review not found.') from None
        review = detail['review']
        locked = repo_statement_reviews.locked_review_month(conn, review) is not None
        link = repo_statement_expectations.active_link_for_document(conn, doc_id)
        structured = review['source_kind'] == 'structured_rows'
        imported = detail['structured_import'] if structured else None
        return {
            'doc_id': doc_id, 'status': doc['status'], 'original_href': views.original_href(doc_id, doc['sha256']),
            'read_only': settings.read_only, 'home_currency': settings.home_currency,
            'period_locked': locked if locked or review['period_month'] else None,
            'accounts': [row for row in _accounts(conn) if row['is_active']],
            'review': _fields(review, 'id', 'extraction_id', 'revision', 'review_state', 'account_id',
                              'period_month', 'period_start_on', 'period_end_on', 'statement_issued_on',
                              'opening_balance_cents', 'closing_balance_cents', 'currency', 'activity_kind',
                              'source_kind', 'declared_page_count', 'declared_row_count', 'observed_page_count',
                              'extracted_page_count', 'extraction_truncated'),
            'expectation': _fields(link, 'expectation_id', 'account_id', 'period_month', 'requirement_state',
                                   'lifecycle_state') if link else None,
            'completeness': _fields(detail['completeness'], 'complete', 'hard_blockers', 'review_blockers',
                                    'active_row_count', 'excluded_row_count', 'observed_page_count', 'source_anchor_count'),
            'structured_import': _fields(imported, 'adapter_version', 'status', 'row_count', 'overlap_kind')
                                 if imported else None,
            'pages': [_fields(page, 'page_number', 'included_in_extraction', 'anchor_id') for page in detail['pages']],
            'lines': [{
                **_fields(line, 'id', 'account_id', 'review_revision', 'review_disposition', 'posted_on',
                          'amount_cents', 'currency', 'balance_cents', 'row_confidence', 'flow_kind',
                          'match_status', 'matched_transaction_id', 'source_anchor_id'),
                'description': line['raw_description'], 'is_pending': bool(line['is_pending']),
                'source_page': (line['source_anchor_ordinal'] or None) if structured else line['source_page_number'],
                'source_locator': _source_locator(line, imported),
            } for line in detail['lines']],
            'audit': [_fields(event, 'id', 'statement_line_id', 'event_kind', 'reason', 'created_at')
                      for event in detail['audit']],
        }
