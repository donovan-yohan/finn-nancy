"""Portal routes: home summary, activity, budgets, insights, health."""
from __future__ import annotations

import re
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from ...config import get_settings
from ...accounting.contract import FlowKind
from ...db import repo_activity_views as presets
from ...db import engine, repo_budgets, repo_category_targets, repo_insight_prose, repo_jobs, repo_period_policy, views
from ...diagnostics import version_payload
from .activity_views import problem, view_form_fields, unique_fields
from ..forms import dollars_to_cents
from ..filters import money
from ..templating import templates

router = APIRouter()


def _context(tx_limit: int, month: str | None = None) -> dict:
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        ctx = views.dashboard_context(conn, tx_limit, str(settings.db_path), month=month)
        ctx["review_count"] = conn.execute(
            "SELECT COUNT(*) FROM source_documents WHERE status='needs_review'"
        ).fetchone()[0]
        return ctx


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, month: str | None = None):
    try:
        context = _context(6, month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return templates.TemplateResponse(
        request, "dashboard.html", {**context, "active": "home", "brand": "shared"}
    )


def _activity_context(
    conn,
    *,
    q: str,
    category_id: str,
    account_id: str,
    date_from: str,
    date_to: str,
    flow_kind: str,
    semantic_review: bool,
    cursor: str,
    append: bool,
    saved_view_id: str | None = None,
    resume_proof: str | None = None,
    report_bucket: str = "",
    category_resolution: str = "",
) -> dict:
    """Assemble the filtered/paginated activity context shared by /activity and /transactions.

    ``append`` is a property of the endpoint, not of the params: only the
    ``/transactions`` fragment renders rows-only appends. ``/activity`` always
    renders the full wrapper, so a stray ``cursor`` never strips its header or
    the why-hold script.
    """
    if report_bucket not in {"", "income", "expense"}:
        raise HTTPException(400, "report_bucket must be income or expense")
    if category_resolution not in {"", "accepted"}:
        raise HTTPException(400, "category_resolution must be accepted")
    if category_resolution and views._int_or_none(category_id) is None:
        raise HTTPException(400, "accepted category contributions require category_id")
    result = views.activity_results(
        conn,
        q=q,
        account_id=account_id,
        category_id=category_id,
        date_from=date_from,
        date_to=date_to,
        flow_kind=flow_kind,
        semantic_review=semantic_review,
        report_bucket=report_bucket,
        category_resolution=category_resolution,
        cursor=cursor,
    )
    options = views.filter_options(conn)
    pending_flow_review_count = int(
        conn.execute(
            """SELECT COUNT(*) FROM v_transaction_flow_status
               WHERE semantic_status <> 'complete'"""
        ).fetchone()[0]
    )

    if category_resolution:
        for transaction in result["transactions"]:
            # Keep the original ledger amount in the shared transaction renderer.
            contribution = money(transaction["accepted_category_amount_cents"])
            currency = transaction["currency"] or "Currency unknown"
            transaction["categories"] += f" · Category contribution {contribution} {currency}"

    filters = {
        "q": q.strip(),
        "category_id": category_id.strip(),
        "account_id": account_id.strip(),
        "date_from": date_from.strip(),
        "date_to": date_to.strip(),
        "flow_kind": flow_kind.strip(),
        "report_bucket": report_bucket,
        "category_resolution": category_resolution,
        "semantic_review": "1" if semantic_review else "",
    }
    cursor = result['next_cursor']
    continuation = resume_fields = None
    if cursor:
        active_filters = {k: v for k, v in filters.items() if v}
        if resume_proof is not None:
            resume_fields = {**active_filters, 'confirmation': resume_proof, 'cursor': cursor}
        elif saved_view_id is not None:
            continuation = f'/activity/views/{saved_view_id}?' + urlencode({'cursor': cursor})
        else:
            continuation = '/transactions?' + urlencode({'cursor': cursor, **active_filters})
    return {
        **result,
        **options,
        "filters": filters,
        "continuation": continuation,
        "resume_fields": resume_fields,
        "append": append,
        "flow_kinds": [item.value for item in FlowKind],
        "pending_flow_review_count": pending_flow_review_count,
    }


@router.get("/activity", response_class=HTMLResponse)
def activity(
    request: Request,
    q: str = "",
    category_id: str = "",
    account_id: str = "",
    date_from: str = "",
    date_to: str = "",
    flow_kind: str = "",
    semantic_review: str = "",
    report_bucket: str = "",
    category_resolution: str = "",
    cursor: str = "",
):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        ctx = _activity_context(conn, q=q, category_id=category_id, account_id=account_id,
            date_from=date_from, date_to=date_to, flow_kind=flow_kind, semantic_review=semantic_review == '1',
            report_bucket=report_bucket, category_resolution=category_resolution, cursor=cursor, append=False)
        ctx['saved_views'] = presets.list_views(conn)
        ctx['can_manage_views'] = not settings.read_only
        try:
            raw = unique_fields(request.query_params)
            raw.pop('cursor', None)  # A page position is never a saved filter.
            presets.validated(conn, raw)
        except ValueError as exc:
            ctx['save_error'] = str(exc)
    return templates.TemplateResponse(
        request, "activity.html", {**ctx, "active": "activity", "brand": "finn"},
        headers={"Cache-Control": "no-store"},
    )


def _valid_cursor(cursor: object) -> bool:
    return (isinstance(cursor, str)
            and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}:[1-9][0-9]{0,18}', cursor) is not None
            and int(cursor.split(':')[1]) <= 2**63 - 1)


def _view_context(conn, definition, cursor, **scope):
    filters = dict.fromkeys(presets.FILTERS, '') | definition
    return _activity_context(conn, **(filters | {'semantic_review': filters['semantic_review'] == '1'}),
                             cursor=cursor, append=bool(cursor), **scope)


@router.post('/activity/resume', response_class=HTMLResponse)
def resume_activity(request: Request, fields: dict = Depends(view_form_fields)):
    # Cancel and its page continuations are reads: keep the verified selection
    # in POST bodies, never in a return URL, cookie or temporary saved view.
    cursor = fields.pop('cursor', None)
    if request.query_params or (cursor is not None and not _valid_cursor(cursor)):
        return problem(request, 'Invalid Activity page position.', 400)
    proof = fields.pop('confirmation', '')
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = presets.verified_preview(conn, fields, proof, request.app.state.activity_preview_key)
        except presets.StalePreview as exc:
            return problem(request, str(exc), 409)
        except ValueError as exc:
            return problem(request, str(exc), 400)
        ctx = _view_context(conn, shown.filters, cursor or '', resume_proof=shown.confirmation)
        if not cursor:
            ctx.update(saved_views=presets.list_views(conn), can_manage_views=True, resumed=True,
                       active='activity', brand='finn')
    template = 'transactions_partial.html' if cursor else 'activity.html'
    return templates.TemplateResponse(request, template, ctx, headers={'Cache-Control': 'no-store'})


@router.get('/activity/views/{view_id}', response_class=HTMLResponse)
def open_activity_view(request: Request, view_id: str):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        # Pin the definition, live references, ledger rows and split amounts
        # together for this page (not across requests).
        try:
            query = unique_fields(request.query_params)
        except ValueError as exc:
            return problem(request, str(exc), 400)
        cursor = query.get('cursor', '')
        if query and (query.keys() != {'cursor'} or not _valid_cursor(cursor)):
            return problem(request, 'Invalid saved view page position.', 400)
        conn.execute('BEGIN')
        try:
            name, definition = presets.open_view(conn, view_id)
        except LookupError as exc:
            return problem(request, str(exc), 404)
        except ValueError as exc:
            return problem(request, str(exc), 409)
        ctx = _view_context(conn, definition, cursor, saved_view_id=view_id)
        if not cursor:
            ctx.update(saved_views=presets.list_views(conn), can_manage_views=not settings.read_only,
                       opened_view=name, active='activity', brand='finn')
    template = 'transactions_partial.html' if cursor else 'activity.html'
    return templates.TemplateResponse(request, template, ctx, headers={'Cache-Control': 'no-store'})


@router.get("/categories", response_class=HTMLResponse)
def categories(request: Request):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        ctx = repo_budgets.budget_management_context(conn)
    ctx["active"] = "more"
    return templates.TemplateResponse(request, "categories.html", ctx)


def _nonnegative_cents(raw: str) -> int:
    cents = dollars_to_cents(raw.strip() or "0")
    if cents < 0:
        raise HTTPException(400, "amount must be non-negative")
    return cents


def _parse_owner_member_id(raw: str) -> int | None:
    if raw == "shared":
        return None
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(400, "invalid budget owner") from None


@router.post("/categories/{category_id}/budget")
def update_budget(
    category_id: int,
    amount: str = Form("0"),
    owner_member_id: str = Form("shared"),
    is_leisure: str | None = Form(None),
):
    cents = _nonnegative_cents(amount)
    member_id = _parse_owner_member_id(owner_member_id)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_budgets.set_category_budget(
                conn, category_id=category_id, amount_cents=cents, owner_member_id=member_id
            )
            repo_budgets.set_category_leisure(conn, category_id=category_id, is_leisure=is_leisure == "1")
    except LookupError:
        raise HTTPException(404, "expense category not found") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/categories", status_code=303)


@router.post("/categories/members")
def create_budget_member(name: str = Form(...)):
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_budgets.create_household_member(conn, name=name)
    except sqlite3.IntegrityError:
        raise HTTPException(400, "member already exists") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse("/categories", status_code=303)


@router.post("/categories/settings/big-ticket")
def update_big_ticket_threshold(amount: str = Form("0")):
    cents = _nonnegative_cents(amount)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        repo_budgets.set_big_ticket_threshold_cents(conn, cents)
    return RedirectResponse("/categories", status_code=303)


@router.get("/insights", response_class=HTMLResponse)
def insights(request: Request, month: str | None = None):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        conn.execute("BEGIN")  # Cards and their HTML destinations must describe one snapshot.
        ctx = repo_budgets.insights_context(conn, month)
        ctx["target_keys"] = repo_category_targets.card_keys(conn, ctx["planning_insight_cards"])
        ctx["target_month"] = repo_category_targets.next_month()
        ctx["category_targets"] = repo_category_targets.list_targets(conn)
        can_plan = (not settings.read_only and ctx['selected_month'] < ctx['target_month']
                           and not repo_period_policy.is_month_locked(conn, ctx['target_month']))
        ctx["plan_keys"] = {
            int(card['category_ids'][0]): ctx['target_keys'][int(card['category_ids'][0])]
            for card in ctx['planning_insight_cards']
            if can_plan and card['reason_code'] == 'budget_overrun' and card['comparable']
        }
        ctx["statement_review_navigation"] = repo_budgets.statement_review_navigation(
            conn, ctx["planning_insight_cards"]
        )
        ctx["insight_prose"] = (
            repo_insight_prose.get(conn, ctx["selected_month"], "household", "monthly_summary")
            if ctx["selected_month"]
            else None
        )
    return templates.TemplateResponse(request, "insights.html", ctx)


@router.post("/insights/prose/generate")
def generate_insight_prose(month: str = Form("")):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        ctx = repo_budgets.insights_context(conn, month or None)
    selected_month = ctx["selected_month"]
    if not selected_month:
        raise HTTPException(400, "no month available")
    payload = {
        "period_month": selected_month,
        "scope": "household",
        "kind": "monthly_summary",
    }
    with engine.write_tx(settings.db_path) as conn:
        repo_jobs.enqueue(conn, "monthly_insight", payload)
    return RedirectResponse(f"/insights?{urlencode({'month': selected_month})}", status_code=303)


@router.post("/insights/subscriptions/action")
def update_subscription_watchlist(
    merchant: str = Form(...),
    account_id: int = Form(...),
    decision: str = Form(...),
    month: str = Form(""),
):
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_budgets.set_subscription_watchlist_decision(
                conn,
                merchant=merchant,
                account_id=account_id,
                decision=decision,
            )
    except LookupError:
        raise HTTPException(404, "account not found") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    suffix = f"?{urlencode({'month': month})}" if month else ""
    return RedirectResponse(f"/insights{suffix}", status_code=303)


@router.post("/insights/cards/action")
def update_planning_insight_card_action(
    card_key: str = Form(...),
    action: str = Form(...),
    month: str = Form(""),
):
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_budgets.set_planning_insight_card_action(conn, card_key, action)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    suffix = f"?{urlencode({'month': month})}" if month else ""
    return RedirectResponse(f"/insights{suffix}", status_code=303)


@router.get("/transactions", response_class=HTMLResponse)
def transactions(
    request: Request,
    q: str = "",
    category_id: str = "",
    account_id: str = "",
    date_from: str = "",
    date_to: str = "",
    flow_kind: str = "",
    semantic_review: str = "",
    report_bucket: str = "",
    category_resolution: str = "",
    cursor: str = "",
):
    with engine.read_conn(get_settings().db_path) as conn:
        ctx = _activity_context(conn, q=q, category_id=category_id, account_id=account_id,
            date_from=date_from, date_to=date_to, flow_kind=flow_kind, semantic_review=semantic_review == '1',
            report_bucket=report_bucket, category_resolution=category_resolution, cursor=cursor,
            append=bool(views._parse_cursor(cursor)))
    return templates.TemplateResponse(request, "transactions_partial.html", ctx)


@router.get("/healthz", response_class=PlainTextResponse)
def healthz():
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=True) as conn:
        conn.execute("SELECT 1")
    return "ok\n"


@router.get("/version")
def version_info():
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=True) as conn:
        return version_payload(conn)
