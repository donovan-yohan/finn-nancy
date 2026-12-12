"""Keyed reads for the existing statement import forms. No alternate writer."""
from __future__ import annotations

import json
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field

from ..config import get_settings
from ..db import engine, repo_structured_imports
from ..ingest.structured.service import load_preview, recover_preview
from ..ingest.structured.types import AdapterLimits, SUPPORTED_DATE_FORMATS
from ..web.routes.structured_imports import IMPORT_ADAPTER_KINDS, _accounts, _form_values, preview_options
from .auth import require_api_token
from .private_json import PrivateJSONRoute


router = APIRouter(prefix='/api/structured-imports', tags=['statement imports'],
                   dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


class Account(BaseModel):
    id: int
    name: str
    institution: str
    kind: str
    currency: str


class ImportChoices(BaseModel):
    read_only: bool
    home_currency: str
    accounts: list[Account]
    adapter_kinds: list[str]
    defaults: dict[str, str]
    date_formats: list[str]
    max_bytes: int
    max_rows: int


class PreviewLookup(BaseModel, extra='forbid', strict=True):
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    fields: dict[str, str]


class PreviewMatch(BaseModel):
    match: Literal['equivalent_preview'] = 'equivalent_preview'
    import_id: int
    source_document_id: int
    detail_href: str


class PreviewRow(BaseModel):
    source_row_number: int
    posted_on: str
    description: str
    amount_cents: int
    currency: str
    balance_cents: int | None
    is_pending: bool
    statement_line_id: int | None = None


class Diagnostic(BaseModel):
    code: str
    message: str
    row_number: int | None = None
    field: str = ''


class ImportDetail(BaseModel):
    import_id: int
    source_document_id: int
    account_id: int
    attempt_number: int
    supersedes_import_id: int | None
    adapter_id: str
    adapter_version: str
    mapping_version: str
    period_start_on: str | None
    period_end_on: str | None
    statement_issued_on: str | None
    currency: str
    opening_balance_cents: int | None
    closing_balance_cents: int | None
    revision: int
    status: str
    evaluated_at: str | None
    can_confirm: bool
    diagnostics: list[Diagnostic]
    review_reasons: list[str]
    row_count: int
    rows: list[PreviewRow]
    statement_review_id: int | None
    staged_count: int
    duplicate_count: int
    overlap_kind: str


@router.get('')
def import_choices() -> ImportChoices:
    settings = get_settings()
    limits = AdapterLimits()
    return ImportChoices(
        read_only=settings.read_only, home_currency=settings.home_currency,
        accounts=[Account.model_validate(dict(account)) for account in _accounts()],
        adapter_kinds=list(IMPORT_ADAPTER_KINDS), defaults=_form_values(),
        date_formats=sorted(SUPPORTED_DATE_FORMATS), max_bytes=limits.max_bytes, max_rows=limits.max_rows,
    )


@router.post('/recover')
def recover_import(query: PreviewLookup) -> PreviewMatch:
    """Read only. A match does not establish receipt of any particular POST."""
    try:
        mapping, metadata = preview_options(query.fields)
        account = query.fields['account_id']
        if not re.fullmatch(r'[1-9][0-9]{0,18}', account) or int(account) >= 2**63:
            raise ValueError
    except (ArithmeticError, ValueError, HTTPException):
        raise HTTPException(422, 'Invalid preview choices.') from None
    try:
        imported = recover_preview(
            sha256=query.sha256, account_id=int(account), adapter_kind=query.fields['adapter_kind'],
            mapping=mapping, metadata=metadata,
        )
    except (ValueError, OSError):
        raise HTTPException(409, 'Cannot verify a unique equivalent preview.') from None
    if imported is None:
        raise HTTPException(404, 'No equivalent preview found.')
    return PreviewMatch(
        import_id=imported['id'], source_document_id=imported['source_document_id'],
        detail_href=f"/api/structured-imports/{imported['id']}",
    )


@router.get('/{import_id}')
def import_detail(request: Request, import_id: int = Path(gt=0, le=2**63 - 1)) -> ImportDetail:
    if request.query_params:
        raise HTTPException(422, 'Use the import ID in the path only.')
    try:
        result = load_preview(import_id)
    except ValueError as exc:
        if str(exc) == 'structured import not found':
            raise HTTPException(404, 'Import not found.') from None
        raise HTTPException(409, 'Import evidence could not be verified.') from None
    except OSError:
        raise HTTPException(409, 'Import evidence unavailable.') from None

    imported, parsed = result.imported, result.parsed
    settings = get_settings()
    # Only a confirmed revision owns staged links. Never join an older preview
    # to another attempt over the same source document.
    line_ids = {}
    if imported['status'] == 'confirmed':
        with engine.read_conn(settings.db_path) as conn:
            line_ids = {row['source_row_number']: row['statement_line_id']
                        for row in repo_structured_imports.rows_for_import(conn, import_id)}
    rows = []
    if parsed is not None:
        for source in parsed.rows:
            row = PreviewRow.model_validate(source, from_attributes=True)
            row.statement_line_id = line_ids.get(source.source_row_number)
            rows.append(row)
    reasons = json.loads(imported['review_reasons_json'])
    if parsed is not None and not imported['evaluated_at']:
        reasons = list(dict.fromkeys([*reasons, *parsed.review_reasons]))
    return ImportDetail(
        **dict(imported), import_id=import_id, rows=rows,
        diagnostics=json.loads(imported['diagnostics_json']), review_reasons=reasons,
        can_confirm=(not settings.read_only and parsed is not None and not imported['evaluated_at']
                     and imported['status'] in {'preview_ready', 'needs_review'}),
    )
