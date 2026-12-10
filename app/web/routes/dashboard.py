"""Portal routes: home summary, activity, budgets, insights, health."""
from __future__ import annotations

import re
import sqlite3
from datetime import date
from uuid import uuid4
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from ...config import get_settings
from ...accounting.contract import FlowKind
from ...db import repo_activity, repo_activity_views as presets
from ...db import engine, repo_budgets, repo_category_targets, repo_insight_prose, repo_jobs, repo_period_policy, views
from ...diagnostics import version_payload
from .activity_review import can_browser_review
from .activity_views import problem, unique_fields, view_read_fields
from ..forms import dollars_to_cents
from ..filters import money
from ..templating import templates

router = APIRouter()


def _projected_rows(conn, result):
    rows = result["rows"]
    views.attach_originals(conn, [row for row in rows if row["source_kind"] == "ledger"])
    return rows


def _context(tx_limit: int, month: str | None = None, mode: str = "all") -> dict:
    settings = get_settings()
    repo_activity.check_scope(mode, "", "")
    current = date.today().isoformat()[:7]
    month = current if month is None else month
    repo_activity.month_bounds(month)
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = views.dashboard_context(conn, 0, str(settings.db_path), month=month)
        summary = repo_activity.query(conn, month=month, mode=mode, limit=tx_limit, home_currency=settings.home_currency)
        ctx.update(spending=summary, months=sorted(set(repo_activity.months(conn)) | {month, current}, reverse=True),
                   transactions=_projected_rows(conn, summary), review_scope=urlencode({"month": month, "mode": mode}),
                   review_nonce=uuid4().hex, review_destination="home")
        ctx["review_count"] = conn.execute(
            "SELECT COUNT(*) FROM source_documents WHERE status='needs_review'"
        ).fetchone()[0]
        return ctx


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, month: str | None = None, mode: str = "all"):
    try:
        context = _context(6, month, mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return templates.TemplateResponse(
        request, "dashboard.html", {**context, "active": "home", "brand": "shared",
                                    "can_review_activity": can_browser_review(request)},
        headers={"Cache-Control": "no-store"},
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
    projected: bool = False,
    month: str | None = None,
    mode: str = "all",
    contributors: str = "",
    triage: str = "",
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
    fields: dict[str, object] = dict(q=q.strip(), account_id=account_id.strip(), category_id=category_id.strip(),
                  date_from=date_from.strip(), date_to=date_to.strip(), flow_kind=flow_kind.strip(),
                  semantic_review=semantic_review)
    scope = {"month": month or ""}
    private_review_return = resume_proof is not None or saved_view_id is not None
    if projected and not (report_bucket or category_resolution or semantic_review):
        settings = get_settings()
        try:
            activity = repo_activity.query(conn, **fields, cursor=cursor, month=month, mode=mode,
                contributors=contributors, triage=triage, home_currency=settings.home_currency)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        result = {"transactions": _projected_rows(conn, activity), "next_cursor": activity["next_cursor"]}
        scope = {"month": month or "", "mode": mode if mode != "all" else "",
                 "contributors": contributors, "triage": triage}
        extra = {"activity_projection": activity, "review_nonce": uuid4().hex,
                 "review_destination": "private_resume" if private_review_return else "activity"}
    else:
        if mode != "all" or contributors or triage:
            raise HTTPException(400, "Accounting review and report rows do not support this Activity selection.")
        lower, upper = date_from, date_to
        if month is not None:
            try:
                start, end = repo_activity.month_bounds(month)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            lower = max(lower.strip(), start)
            upper = min(upper.strip(), end) if upper.strip() else end
        result = views.activity_results(conn, q=q, account_id=account_id, category_id=category_id,
            date_from=lower, date_to=upper, flow_kind=flow_kind, semantic_review=semantic_review,
            report_bucket=report_bucket, category_resolution=category_resolution, cursor=cursor)
        extra = {}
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
        **scope,
    }
    active_filters = {key: value for key, value in filters.items() if value}
    # A row on a loaded continuation returns to its actual slice after a native
    # review POST; otherwise its focus anchor and Undo can be outside page one.
    review_filters = {**active_filters, "cursor": cursor} if cursor and repo_activity.parse_cursor(cursor) else active_filters
    cursor = result['next_cursor']
    continuation = resume_fields = None
    if cursor:
        if resume_proof is not None:
            resume_fields = {key: value for key, value in active_filters.items() if key in presets.FILTERS}
            resume_fields.update(confirmation=resume_proof, cursor=cursor)
            if triage or mode != "all":
                resume_fields["selection"] = triage or mode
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
        "review_scope": "" if private_review_return else urlencode(review_filters),
        **extra,
    }


def _mode_selection(selection: str, mode: str, triage: str, contributors: str) -> tuple[str, str, str]:
    if not selection:
        return mode, triage, contributors
    if selection in {"all", "confirmed"}:
        return selection, "", contributors
    if selection in {"flagged", "wrong"}:
        return "all", selection, ""
    raise HTTPException(400, "Invalid Activity selection.")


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
    month: str | None = None,
    mode: str = "all",
    contributors: str = "",
    triage: str = "",
    selection: str = "",
):
    settings = get_settings()
    mode, triage, contributors = _mode_selection(selection, mode, triage, contributors)
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = _activity_context(conn, q=q, category_id=category_id, account_id=account_id,
            date_from=date_from, date_to=date_to, flow_kind=flow_kind, semantic_review=semantic_review == '1',
            report_bucket=report_bucket, category_resolution=category_resolution, cursor=cursor, append=False,
            projected=True, month=month, mode=mode, contributors=contributors, triage=triage)
        ctx['saved_views'] = presets.list_views(conn)
        ctx['can_manage_views'] = not settings.read_only
        try:
            raw = unique_fields(request.query_params)
            raw.pop('cursor', None)  # A page position is never a saved filter.
            if any(key in raw for key in ('month', 'mode', 'contributors', 'triage', 'selection')):
                ctx['can_save_query'] = False
            else:
                presets.validated(conn, raw)
        except ValueError as exc:
            ctx['save_error'] = str(exc)
    return templates.TemplateResponse(
        request, "activity.html", {**ctx, "active": "activity", "brand": "finn",
                                   "can_review_activity": can_browser_review(request)},
        headers={"Cache-Control": "no-store"},
    )


def _valid_cursor(cursor: object) -> bool:
    return isinstance(cursor, str) and repo_activity.parse_cursor(cursor) is not None


def _view_context(conn, definition, cursor, **scope):
    filters = dict.fromkeys(presets.FILTERS, '') | definition
    return _activity_context(conn, **(filters | {'semantic_review': filters['semantic_review'] == '1'}),
                             cursor=cursor, append=bool(cursor), projected=True, **scope)


def _private_controls(ctx, *, mode="all", triage="", view_id=None):
    target = '/activity/filter'
    view = {'view': view_id} if view_id else {}
    choice = triage or (mode if mode != 'all' else '')
    params = {**view, 'selection': choice} if choice else view
    ctx.update(private_filter_action=target + ('?' + urlencode(params) if params else ''),
               private_mode_action=target + ('?' + urlencode(view) if view else ''))


@router.post('/activity/filter', response_class=HTMLResponse)
def filter_private_activity(request: Request, fields: dict = Depends(view_read_fields)):
    # An explicit edit is a fresh read. Continuations must still verify their
    # old filter/reference proof on /activity/resume; do not re-sign cursors.
    try:
        state = unique_fields(request.query_params)
        view_id = state.get('view')
        if (state.keys() - {'view', 'selection'} or (view_id is not None and not re.fullmatch('[0-9a-f]{32}', view_id))
                or ('selection' in state and 'selection' in fields)):
            raise ValueError('Invalid Activity selection.')
        mode, triage, _ = _mode_selection(fields.pop('selection', state.get('selection', '')), 'all', '', '')
    except (ValueError, HTTPException) as exc:
        return problem(request, exc.detail if isinstance(exc, HTTPException) else str(exc), 400)
    settings = get_settings()
    fragment = request.headers.get('HX-Request') == 'true'
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = presets.preview(conn, fields, request.app.state.activity_preview_key)
        except ValueError as exc:
            return problem(request, str(exc), 400)
        try:
            ctx = _view_context(conn, shown.filters, '', resume_proof=shown.confirmation, mode=mode, triage=triage)
        except HTTPException as exc:
            return problem(request, exc.detail, exc.status_code)
        ctx['can_review_activity'] = can_browser_review(request)
        if not fragment:
            name = None
            if view_id:
                try:
                    saved_name, definition = presets.open_view(conn, view_id)
                except (LookupError, ValueError):
                    pass  # A private draft does not need to keep a retired saved view.
                else:
                    if definition == shown.filters:
                        name = saved_name
            _private_controls(ctx, mode=mode, triage=triage, view_id=view_id if name else None)
            ctx.update(saved_views=presets.list_views(conn), can_manage_views=not settings.read_only,
                       opened_view=name, active='activity', brand='finn')
    return templates.TemplateResponse(request, 'transactions_partial.html' if fragment else 'activity.html',
                                      ctx, headers={'Cache-Control': 'no-store'})


@router.post('/activity/resume', response_class=HTMLResponse)
def resume_activity(request: Request, fields: dict = Depends(view_read_fields)):
    # Cancel and its page continuations are reads: keep the verified selection
    # in POST bodies, never in a return URL, cookie or temporary saved view.
    cursor = fields.pop('cursor', None)
    if request.query_params or (cursor is not None and not _valid_cursor(cursor)):
        return problem(request, 'Invalid Activity page position.', 400)
    proof = fields.pop('confirmation', '')
    settings = get_settings()
    if settings.read_only and not proof:
        raise HTTPException(403, 'This workspace is read-only.')
    mode, triage, _ = _mode_selection(fields.pop('selection', ''), 'all', '', '')
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = presets.verified_preview(conn, fields, proof, request.app.state.activity_preview_key)
        except presets.StalePreview as exc:
            return problem(request, str(exc), 409)
        except ValueError as exc:
            return problem(request, str(exc), 400)
        ctx = _view_context(conn, shown.filters, cursor or '', resume_proof=shown.confirmation, mode=mode, triage=triage)
        ctx['can_review_activity'] = can_browser_review(request)
        if not cursor:
            _private_controls(ctx, mode=mode, triage=triage)
            ctx.update(saved_views=presets.list_views(conn), can_manage_views=not settings.read_only, resumed=True,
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
        ctx['can_review_activity'] = can_browser_review(request)
        if not cursor:
            _private_controls(ctx, view_id=view_id)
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
    month: str | None = None,
    mode: str = "all",
    contributors: str = "",
    triage: str = "",
):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute("BEGIN")
        ctx = _activity_context(conn, q=q, category_id=category_id, account_id=account_id,
            date_from=date_from, date_to=date_to, flow_kind=flow_kind, semantic_review=semantic_review == '1',
            report_bucket=report_bucket, category_resolution=category_resolution, cursor=cursor,
            append=bool(repo_activity.parse_cursor(cursor)), projected=True, month=month, mode=mode,
            contributors=contributors, triage=triage)
    return templates.TemplateResponse(request, "transactions_partial.html",
                                      {**ctx, "can_review_activity": can_browser_review(request)},
                                      headers={"Cache-Control": "no-store"})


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
