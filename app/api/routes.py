from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile

from ..config import get_settings
from ..reporting.exports import UnsupportedPdfGlyphError
from ..reporting.period_statements import (
    FrozenPeriodStatementIntegrityError,
    FrozenPeriodStatementUnavailable,
    FrozenStatementView,
    PeriodStatementError,
    UnsupportedReportCurrency,
    adjacent_frozen_statements,
    read_pinned_statement,
)
from . import service
from .auth import require_api_token
from .schemas import ComparisonMonth, FinanceAgentHelp, MonthComparison, PinnedEvidence, TransactionIn
from .workflows import WORKFLOWS

router = APIRouter(prefix="/api", tags=["api"], dependencies=[Depends(require_api_token)])
_AGENT_GUIDE = Path(__file__).with_name("finance_agent_guide.md").read_text(encoding="utf-8")


@router.get("/help")
def finance_agent_help(request: Request, response: Response) -> FinanceAgentHelp:
    """Discover the daily bookkeeping guide and the current build's HTTP schema."""
    response.headers["Cache-Control"] = "no-store"
    return FinanceAgentHelp(
        guide_version=10,
        workflows=WORKFLOWS,
        guide_markdown=_AGENT_GUIDE,
        openapi_path=request.app.openapi_url,
    )


@router.post("/ingest")
async def ingest(request: Request, file: UploadFile = File(...)):
    raw = await file.read()
    try:
        result = service.ingest_bytes(
            raw=raw,
            filename=file.filename or "upload",
            channel="api",
            declared_mime=file.content_type,
        )
    except service.ReadOnlyWorkspace as exc:
        raise HTTPException(403, str(exc)) from exc
    status_url = str(request.url_for("api_document_status", doc_id=result["doc_id"]))
    return {**result, "status_url": status_url}


@router.post("/transactions")
def record_transaction(body: TransactionIn):
    """Record a structured transaction.

    Category is purpose; ``flow_kind`` is movement meaning. Use ``unknown`` to
    defer ambiguity to review. Omitted or unmatched category names fall back to
    Uncategorized and the response reports that fallback.

    Retries: pass a stable external_id to make the call idempotent; without one
    every call creates a new transaction.
    """
    try:
        return service.record_transaction(**body.model_dump())
    except service.ReadOnlyWorkspace as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/documents/{doc_id}", name="api_document_status")
def api_document_status(doc_id: int):
    result = service.document_status(doc_id=doc_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"no document {doc_id}")
    return result


@router.get("/reports/{report}")
def run_report(report: str, month: str | None = None, limit: int = 50):
    try:
        return service.run_report(report=report, month=month, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/period-statements/{month}/export")
def export_period_statement(month: str, format: str):
    try:
        content, media_type, filename = service.export_period_statement(
            month=month,
            export_format=format,
        )
    except UnsupportedPdfGlyphError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (
        FrozenPeriodStatementIntegrityError,
        FrozenPeriodStatementUnavailable,
        UnsupportedReportCurrency,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (PeriodStatementError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/period-statements/frozen/{month}/{snapshot_id}/{digest}")
def frozen_evidence(month: str, snapshot_id: int, digest: str, response: Response) -> PinnedEvidence:
    """Read the exact compared statement. A reopened or replaced close returns 409."""
    response.headers["Cache-Control"] = "no-store"
    try:
        view = read_pinned_statement(get_settings().db_path, month, snapshot_id, digest)
    except (FrozenPeriodStatementIntegrityError, FrozenPeriodStatementUnavailable) as exc:
        raise HTTPException(409, str(exc)) from exc
    except PeriodStatementError as exc:
        raise HTTPException(400, str(exc)) from exc
    return PinnedEvidence(
        statement=view.statement, exceptions=view.exceptions, snapshot={"id": snapshot_id, **view.snapshot},
    )


def _comparison_month(request: Request, view: FrozenStatementView) -> ComparisonMonth:
    report = view.statement
    pin = request.app.url_path_for(
        "frozen_evidence", month=report.month,
        snapshot_id=str(report.close.snapshot_id), digest=report.close.snapshot_digest,
    )
    return ComparisonMonth(
        month=report.month, close=report.close, exceptions=view.exceptions,
        income_cents=report.household.income.cents,
        net_money_out_cents=report.household.net_money_out.cents, evidence_path=pin,
    )


@router.get("/period-statements/{month}/compare")
def compare_months(month: str, request: Request, response: Response) -> MonthComparison:
    """Compare adjacent frozen months in one read. Changes equal selected minus previous."""
    response.headers["Cache-Control"] = "no-store"
    try:
        prior, anchor = adjacent_frozen_statements(get_settings().db_path, month)
    except (FrozenPeriodStatementUnavailable, UnsupportedReportCurrency) as exc:
        raise HTTPException(409, str(exc)) from exc
    except PeriodStatementError as exc:
        raise HTTPException(400, str(exc)) from exc
    previous = _comparison_month(request, prior)
    selected = _comparison_month(request, anchor)
    return MonthComparison(
        currency=anchor.statement.home_currency, previous=previous, selected=selected,
        income_change_cents=selected.income_cents - previous.income_cents,
        net_money_out_change_cents=selected.net_money_out_cents - previous.net_money_out_cents,
    )


@router.get("/period-statements/{month}")
def get_period_statement(month: str):
    try:
        return service.get_period_statement(month=month)
    except (
        FrozenPeriodStatementIntegrityError,
        FrozenPeriodStatementUnavailable,
        UnsupportedReportCurrency,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PeriodStatementError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/reconcile")
def reconcile_status(doc_id: int | None = None):
    return service.reconcile_status(doc_id=doc_id)
