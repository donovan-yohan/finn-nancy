"""Keyed projections of the category backlog and its suggestion jobs."""
import hashlib
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ...api.auth import require_api_token
from ...api.finance_schemas import HttpId
from ...api.private_json import PrivateJSONRoute
from ...backlog import jobs
from ...backlog.batch import active_backlog_proposals_by_transaction, active_recategorization_txn_ids
from ...backlog.suggest import list_uncategorized_expense_backlog
from ...config import get_settings
from ...db import engine, repo_period_policy
from ...evals.metrics import expense_uncategorized_metrics

router = APIRouter(prefix='/api/backlog', dependencies=[Depends(require_api_token)],
                   route_class=PrivateJSONRoute)
PAGE_SIZE = 100
Page = Annotated[int, Query(ge=1, le=2**63 // PAGE_SIZE)]


class BacklogRow(BaseModel):
    transaction_id: int
    transaction_split_id: int
    posted_on: str
    closed: bool
    split_amount_cents: int
    currency: str | None
    category_id: int
    category_name: str
    recon_status: str
    resolution_status: str
    split_count: int
    mutation_supported: bool
    has_active_recategorization: bool
    proposal_id: int | None
    proposal_href: str | None


class ReportCounts(BaseModel):
    total: int
    uncategorized_count: int


class Backlog(BaseModel):
    all_months_expense_splits: ReportCounts
    read_only: bool
    include_closed: bool
    page: int
    next_page: str | None = Field(description='Pass unchanged as page with the same include_closed filter.')
    rows: list[BacklogRow]


def _check_query(request: Request, *allowed: str) -> None:
    params = request.query_params
    if set(params) - set(allowed) or len(params.multi_items()) != len(params):
        raise HTTPException(422, 'Unknown or repeated backlog filter.')


def _position_digest(conn: sqlite3.Connection, excluded_months: set[str]) -> str:
    # Hash every sort key in stable split-ID order, including the unseen tail.
    # A category approval removes a review row but does not move its underlying split.
    positions = conn.execute(
        """SELECT json_array(s.id, t.id, t.posted_on, s.amount_cents, life.incarnation)
           FROM transaction_splits s JOIN transactions t ON t.id=s.transaction_id
           LEFT JOIN activity_subject_incarnations life ON life.transaction_id=t.id
           WHERE t.flow_kind IN ('purchase', 'fee') AND t.source <> 'opening'
             AND substr(t.posted_on, 1, 7) NOT IN (SELECT value FROM json_each(?))
           ORDER BY s.id""", (json.dumps(sorted(excluded_months)),),
    )
    digest = hashlib.sha256()
    for position, in positions:
        digest.update(position.encode())
    return digest.hexdigest()


def _continuation(row: sqlite3.Row, number: int, include_closed: str, positions: str) -> str:
    # Keep amounts and dates out of URLs. Bind the sort position to this transaction lifetime.
    fields = (number, include_closed, positions, row['transaction_id'], row['transaction_split_id'],
              row['split_amount_cents'], row['posted_on'], row['incarnation'], row['revision'])
    digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    return f"{number}.{row['transaction_split_id']}.{digest}"


BacklogPage = Annotated[str, Query(pattern=r'^(1|[1-9][0-9]{0,15}\.[1-9][0-9]{0,18}\.[0-9a-f]{64})$')]


@router.get('')
def backlog(request: Request, page: BacklogPage = '1', include_closed: Literal['0', '1'] = '0') -> Backlog:
    _check_query(request, 'page', 'include_closed')
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        closed = repo_period_policy.locked_months(conn)
        excluded = closed if include_closed == '0' else set()
        number, anchor, positions = 1, None, None
        if page != '1':
            raw_number, split_id, _ = page.split('.')
            number = int(raw_number)
            anchor = conn.execute(
                """SELECT s.id AS transaction_split_id, s.transaction_id, s.amount_cents AS split_amount_cents,
                          t.posted_on, life.incarnation, life.revision
                   FROM transaction_splits s JOIN transactions t ON t.id=s.transaction_id
                   JOIN activity_subject_incarnations life ON life.transaction_id=t.id
                   WHERE s.id=?""", (split_id,),
            ).fetchone()
            positions = _position_digest(conn, excluded)
            if anchor is None or _continuation(anchor, number, include_closed, positions) != page:
                raise HTTPException(409, 'Backlog position changed. Restart without page.')
        rows = list_uncategorized_expense_backlog(
            conn, limit=PAGE_SIZE + 1, after=anchor, include_closed=include_closed == '1',
        )
        visible = rows[:PAGE_SIZE]
        counts = ReportCounts(**expense_uncategorized_metrics(conn))
        active = active_recategorization_txn_ids(conn)
        proposals = active_backlog_proposals_by_transaction(
            conn, [row['transaction_id'] for row in visible if row['mutation_supported']],
        )
        next_page = None
        if len(rows) > PAGE_SIZE:
            positions = positions or _position_digest(conn, excluded)
            next_page = _continuation(visible[-1], number + 1, include_closed, positions)
    result = []
    for row in visible:
        txn = row['transaction_id']
        proposal_id = proposals[txn]['id'] if txn in proposals else None
        result.append(BacklogRow(
            **dict(row), closed=row['posted_on'][:7] in closed,
            has_active_recategorization=txn in active, proposal_id=proposal_id,
            proposal_href=f'/api/finance/proposals/{proposal_id}' if proposal_id else None,
        ))
    return Backlog(all_months_expense_splits=counts, read_only=settings.read_only, include_closed=include_closed == '1',
                   page=number, rows=result, next_page=next_page)


OperationKey = Annotated[str, Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')]


class Suggest(BaseModel, extra='forbid', strict=True):
    operation_key: OperationKey
    limit: int = Field(default=jobs.DEFAULT_LIMIT, ge=1, le=jobs.MAX_LIMIT)
    include_closed: bool = Field(default=False, description=(
        'Receipt compatibility only. Workers always exclude locked months before applying the limit.'
    ))


class Receipt(BaseModel):
    job_id: int
    status_href: str
    limit: int
    include_closed: bool = Field(description='Requested flag, not authorization to process locked months.')


class JobStatus(Receipt):
    status: Literal['pending', 'running', 'done', 'dead', 'error']
    attempts: int
    proposal_ids: list[int] | None
    next_page: int | None


def _receipt(job: jobs.SuggestionJob) -> Receipt:
    return Receipt(job_id=job.job_id, status_href=f'/api/backlog/jobs/{job.job_id}',
                   limit=job.limit, include_closed=job.include_closed)


@router.post('/suggest')
def suggest(command: Suggest) -> Receipt:
    try:
        return _receipt(jobs.enqueue(**command.model_dump()))
    except jobs.ReadOnly as exc:
        raise HTTPException(400, str(exc)) from None
    except jobs.JobConflict as exc:
        raise HTTPException(409, str(exc)) from None


@router.get('/requests/{operation_key}')
def recover(request: Request, operation_key: OperationKey) -> Receipt:
    _check_query(request)
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            job = jobs.by_request(conn, operation_key)
        except jobs.JobConflict as exc:
            raise HTTPException(409, str(exc)) from None
    if job is None:
        raise HTTPException(404, 'Backlog request not found.')
    return _receipt(job)


@router.get('/jobs/{job_id}')
def job_status(request: Request, job_id: HttpId, page: Page = 1) -> JobStatus:
    _check_query(request, 'page')
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            job = jobs.by_id(conn, job_id)
        except jobs.JobConflict as exc:
            raise HTTPException(409, str(exc)) from None
        if job is None:
            raise HTTPException(404, 'Backlog job not found.')
        ids = jobs.proposal_ids(conn, job, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
    return JobStatus(**_receipt(job).model_dump(), status=job.status, attempts=job.attempts,
                     proposal_ids=ids[:PAGE_SIZE] if ids is not None else None,
                     next_page=page + 1 if ids and len(ids) > PAGE_SIZE else None)
