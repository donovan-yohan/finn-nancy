"""Private queue indexes. Existing detail reads and decision forms own each item."""
from __future__ import annotations

import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import get_settings
from ..db import engine, repo_actions, repo_budgets, repo_documents
from ..web.processing import PROCESSING_PAGE_SIZE, ProcessingPage, review_target
from ..web.routes.actions import annotate_approval, approval_forms
from .auth import require_api_token
from .private_json import PrivateJSONRoute

router = APIRouter(prefix='/api/queues', tags=['queues'], dependencies=[Depends(require_api_token)],
                   route_class=PrivateJSONRoute)


class Review(BaseModel):
    kind: str
    href: str
    extraction_id: int | None
    import_id: int | None
    revision: int | None


class ProcessingRow(BaseModel):
    doc_id: int
    sha256: str
    kind: str
    status: str
    created_at: str
    booked: bool = Field(description=(
        'True only for a receipt used as a primary transaction source. '
        'Check detail.extractions[].transaction_id for an attachment to an existing transaction.'
    ))
    extraction_failed: bool
    detail_href: str
    review: Review | None
    retry_href: str | None


class CategoryChange(BaseModel):
    transaction_id: int | None
    transaction_amount_cents: int | None
    currency: str | None
    split_id: int | None
    split_amount_cents: int | None
    current_category_id: int | None
    to_category_id: int | None
    unavailable: list[str]


class ApprovalRow(BaseModel):
    proposal_id: int
    kind: str
    status: str
    created_at: str
    decided_at: str | None
    snoozed_until: str | None
    locked_month: str | None
    category_change: CategoryChange | None
    detail_href: str
    forms: dict[str, str] = Field(description=(
        'POST paths. approve accepts an empty form. edit-approve requires a separately authorized '
        'replacement to_category_id or subscription decision, even when both use the same path.'
    ))


class QueuePage(BaseModel):
    read_only: bool
    page: int
    next_page: int | None


class Processing(QueuePage):
    rows: list[ProcessingRow]


Scope = Literal['pending', 'completed']


class Approvals(QueuePage):
    scope: Scope
    subscription_decisions: dict[str, str]
    rows: list[ApprovalRow]


def _check_query(request: Request, *allowed: str) -> None:
    params = request.query_params
    if set(params) - set(allowed) or len(params.multi_items()) != len(params):
        raise HTTPException(422, 'Unknown or repeated queue filter.')


def _file(doc: sqlite3.Row, read_only: bool) -> ProcessingRow:
    doc_id = doc['id']
    failed = repo_documents.extraction_failure(doc) is not None
    target = review_target(doc)
    review = None
    if target:
        review = Review(
            kind=target.kind, href=f'/processing/{doc_id}/review/{target.key}',
            extraction_id=doc['extraction_id'] if target.kind == 'receipt' else None,
            import_id=doc['import_id'] if target.kind == 'import' else None,
            revision={'statement': doc['review_revision'], 'import': doc['import_revision']}.get(target.kind),
        )
    return ProcessingRow(
        doc_id=doc_id, sha256=doc['sha256'], kind=doc['kind'], status=doc['status'],
        created_at=doc['created_at'], booked=bool(doc['booked']), extraction_failed=failed,
        detail_href=f'/api/documents/{doc_id}', review=review,
        retry_href=f'/documents/{doc_id}/retry' if failed and not read_only else None,
    )


@router.get('/processing')
def processing(request: Request, page: ProcessingPage = 1) -> Processing:
    _check_query(request, 'page')
    settings = get_settings()
    size = PROCESSING_PAGE_SIZE
    with engine.read_conn(settings.db_path) as conn:
        docs = repo_documents.processing_documents(conn, limit=size + 1, offset=(page - 1) * size)
    return Processing(
        read_only=settings.read_only, page=page, next_page=page + 1 if len(docs) > size else None,
        rows=[_file(doc, settings.read_only) for doc in docs[:size]],
    )


def _forms(conn: sqlite3.Connection, proposal: dict, scope: Scope) -> dict[str, str]:
    if proposal['locked_month']:
        return {}  # The period guard covers updates to the proposal itself too.
    base = f"/actions/{proposal['id']}"
    if scope == 'completed':
        if proposal['status'] in repo_actions.APPLIED_STATUSES and proposal['revert']:
            return {'revert': f'{base}/revert'}
        return {}
    forms = {name: f'{base}/{name}' for name in ('request-evidence', 'reject', 'snooze')}
    forms.update(approval_forms(conn, proposal))
    return forms


def _approval(conn: sqlite3.Connection, proposal: dict, scope: Scope, read_only: bool) -> ApprovalRow:
    annotate_approval(conn, proposal)
    change = None
    if consequence := proposal.get('consequence'):
        txn, split, target = consequence['transaction'], consequence['split'], consequence['target']
        change = CategoryChange(
            transaction_id=txn['id'] if txn else None,
            transaction_amount_cents=txn['amount_cents'] if txn else None,
            currency=txn['currency'] if txn else None,
            split_id=split['id'] if split else None,
            split_amount_cents=split['amount_cents'] if split else None,
            current_category_id=split['category_id'] if split else None,
            to_category_id=target['id'] if target else None, unavailable=consequence['unavailable'],
        )
    return ApprovalRow(
        proposal_id=proposal['id'], kind=proposal['kind'], status=proposal['status'],
        created_at=proposal['created_at'], decided_at=proposal['decided_at'],
        snoozed_until=proposal['snoozed_until'], locked_month=proposal['locked_month'],
        category_change=change, detail_href=f"/api/finance/proposals/{proposal['id']}",
        forms={} if read_only else _forms(conn, proposal, scope),
    )


@router.get('/approvals')
def approvals(request: Request, scope: Scope = 'pending', page: ProcessingPage = 1) -> Approvals:
    _check_query(request, 'page', 'scope')
    settings = get_settings()
    statuses = repo_actions.FINAL_STATUSES if scope == 'completed' else None
    size = PROCESSING_PAGE_SIZE
    start = (page - 1) * size
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')  # Read locks, splits and proposal state from one snapshot.
        proposals = repo_actions.list_proposals(conn, statuses=statuses)
        rows = [_approval(conn, p, scope, settings.read_only) for p in proposals[start:start + size]]
    return Approvals(
        scope=scope, page=page, next_page=page + 1 if len(proposals) > start + size else None,
        read_only=settings.read_only, subscription_decisions=repo_budgets.SUBSCRIPTION_WATCHLIST_DECISIONS,
        rows=rows,
    )
