"""Uncategorized expense backlog review and suggestion enqueue routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from ...backlog import jobs as backlog_jobs
from ...backlog.batch import active_backlog_proposals_by_transaction
from ...backlog.suggest import list_uncategorized_expense_backlog
from ...config import get_settings
from ...db import engine
from ...evals.metrics import expense_uncategorized_metrics
from ..templating import templates
from . import backlog_api
from .actions import annotate_approval, approval_forms

router = APIRouter()
router.include_router(backlog_api.router)

DEFAULT_BACKLOG_LIST_LIMIT = 100


def _parse_limit(raw: str) -> int:
    value = (raw or "").strip().lower()
    if value in {"", "all"}:
        return backlog_jobs.MAX_LIMIT
    try:
        parsed = int(value)
    except ValueError:
        raise HTTPException(400, "limit must be a positive integer or all") from None
    if parsed <= 0:
        raise HTTPException(400, "limit must be positive")
    return min(parsed, backlog_jobs.MAX_LIMIT)


def _latest_jobs(conn) -> list:
    return conn.execute(
        """
        SELECT *
        FROM jobs
        WHERE type='backlog_suggest'
        ORDER BY created_at DESC, id DESC
        LIMIT 5
        """
    ).fetchall()


@router.get("/backlog", response_class=HTMLResponse)
def backlog_page(request: Request):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        conn.execute('BEGIN')
        metrics = expense_uncategorized_metrics(conn)
        rows = list_uncategorized_expense_backlog(conn, limit=DEFAULT_BACKLOG_LIST_LIMIT)
        proposals = active_backlog_proposals_by_transaction(
            conn,
            [
                int(row["id"])
                for row in rows
                if int(row["mutation_supported"]) == 1
            ],
        )
        if not settings.read_only:
            for proposal in proposals.values():
                annotate_approval(conn, proposal)
                proposal["forms"] = approval_forms(conn, proposal, include_edit=False)
        jobs = _latest_jobs(conn)
    return templates.TemplateResponse(
        request,
        "backlog.html",
        {
            "metrics": metrics,
            "rows": rows,
            "proposals": proposals,
            "jobs": jobs,
            "active": "more",
            "read_only": settings.read_only,
            "brand": "finn",
            "default_limit": backlog_jobs.DEFAULT_LIMIT,
            "list_limit": DEFAULT_BACKLOG_LIST_LIMIT,
        },
    )


async def _check_suggestion_form(request: Request) -> None:
    # A JSON body would otherwise silently enqueue the form defaults.
    media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media not in {"application/x-www-form-urlencoded", "multipart/form-data"}:
        raise HTTPException(415, "Send a backlog form.")
    form = await request.form()
    if (request.query_params or set(form) - {"limit", "include_closed"}
            or len(form.multi_items()) != len(form) or form.get("include_closed") not in (None, "0", "1")):
        raise HTTPException(422, "Invalid or repeated backlog form fields.")


@router.post("/backlog/suggest", response_class=HTMLResponse, dependencies=[Depends(_check_suggestion_form)])
def suggest_backlog(request: Request, limit: str = Form(str(backlog_jobs.DEFAULT_LIMIT)),
                    include_closed: str | None = Form(None)):
    try:
        job = backlog_jobs.enqueue(limit=_parse_limit(limit), include_closed=include_closed == "1")
    except backlog_jobs.ReadOnly as exc:
        raise HTTPException(400, str(exc)) from None
    with engine.read_conn(get_settings().db_path) as conn:
        jobs = _latest_jobs(conn)
    return templates.TemplateResponse(
        request,
        "_backlog_job.html",
        {"job_id": job.job_id, "batch": job.batch, "limit": job.limit, "jobs": jobs},
    )


@router.get("/backlog/status", response_class=HTMLResponse)
def backlog_status(request: Request):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        jobs = _latest_jobs(conn)
    return templates.TemplateResponse(
        request,
        "_backlog_job.html",
        {"job_id": None, "batch": "", "limit": None, "jobs": jobs},
    )
