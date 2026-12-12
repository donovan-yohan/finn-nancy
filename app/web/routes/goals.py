"""Goals UI and monthly close routes."""
from __future__ import annotations

import sqlite3
from datetime import date
from typing import get_args
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...api.finance_schemas import HttpId
from ...api.goal_schemas import CreateGoal, GoalKind, GoalOwner
from ...config import get_settings
from ...db import engine, repo_budgets, repo_goals, repo_period_policy
from ..forms import dollars_to_cents
from ..templating import templates

def _require_writable(request: Request) -> None:
    if request.method == "POST" and get_settings().read_only:
        raise HTTPException(403, "goals are read-only")


router = APIRouter(dependencies=[Depends(_require_writable)])


def _today_month() -> str:
    return date.today().strftime("%Y-%m")


def _optional_int(raw: str | None) -> int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(400, "invalid id") from None


def _priority(raw: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(400, "invalid priority") from None


def _month_choices(conn: sqlite3.Connection, selected_month: str | None = None) -> list[str]:
    current_month = _today_month()
    choices = {month for month in repo_budgets.available_months(conn) if month <= current_month}
    for row in conn.execute(
        """
        SELECT start_month AS month FROM goals
        UNION
        SELECT target_month AS month FROM goals WHERE target_month IS NOT NULL
        UNION
        SELECT month FROM goal_ledger
        """
    ).fetchall():
        if row["month"] and row["month"] <= current_month:
            choices.add(row["month"])
    if selected_month and selected_month <= current_month:
        choices.add(selected_month)
    if not choices:
        choices.add(current_month)
    return sorted(choices, reverse=True)


def _selected_month(conn: sqlite3.Connection, raw: str | None) -> tuple[str, list[str]]:
    try:
        month = repo_goals.review_month(raw) if raw else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    months = _month_choices(conn, month)
    return (month or months[0], months)


def _goal_context(
    conn: sqlite3.Connection,
    *,
    selected_month: str | None = None,
    edit_goal_id: int | None = None,
) -> dict:
    month, months = _selected_month(conn, selected_month)
    edit_goal = None
    if edit_goal_id is not None:
        try:
            saved = repo_goals.goal_definition(conn, edit_goal_id)
        except LookupError:
            raise HTTPException(404, "goal not found") from None
        edit_goal = {**saved["definition"], "id": edit_goal_id, "revision": saved["revision"]}
    return {
        "active": "goals",
        "brand": "nancy",
        "read_only": get_settings().read_only,
        "selected_month": month,
        "months": months,
        "goals": repo_goals.goal_progress_rows(conn, month, include_forms=not get_settings().read_only),
        "edit_goal": edit_goal,
        "kinds": get_args(GoalKind),
        "brand_owners": get_args(GoalOwner),
        **repo_goals.goal_form_options(
            conn,
            include_transaction_id=edit_goal["linked_transaction_id"] if edit_goal else None,
            include_category_id=edit_goal["linked_category_id"] if edit_goal else None,
        ),
    }


@router.get("/goals", response_class=HTMLResponse)
def goals_page(request: Request, month: str | None = None):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = _goal_context(conn, selected_month=month)
    return templates.TemplateResponse(request, "goals.html", ctx, headers={"Cache-Control": "no-store"})


@router.get("/goals/{goal_id}/transactions/{txn_id}", response_class=HTMLResponse)
def goal_transaction(request: Request, goal_id: HttpId, txn_id: HttpId, month: str,
                     incarnation: str = Query(pattern="^[0-9a-f]{32}$")):
    try:
        selected = repo_goals.review_month(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        txn = repo_goals.linked_transaction(conn, goal_id, txn_id, incarnation)
    return templates.TemplateResponse(request, "goal_transaction.html", {
        "active": "goals", "brand": "finn", "selected_month": selected,
        "goal_id": goal_id, "txn": txn, "incarnation": incarnation, "read_only": settings.read_only,
    }, status_code=200 if txn else 404, headers={"Cache-Control": "no-store"})


async def _definition_form(
    request: Request,
    name: str = Form(...),
    kind: str = Form(...),
    target: str = Form(...),
    start_month: str = Form(...),
    target_month: str = Form(""),
    monthly_contribution: str = Form("0"),
    linked_transaction_id: str = Form(""),
    linked_category_id: str = Form(""),
    priority: str = Form("100"),
    brand_owner: str = Form("nancy"),
    color: str = Form("#FF9F43"),
    notes: str = Form(""),
    auto_fund: str | None = Form(None),
    auto_fund_present: bool = Form(False),
) -> dict:
    submitted = await request.form()
    if any(len(submitted.getlist(key)) > 1 for key in ("linked_transaction_id", "linked_category_id")):
        raise HTTPException(400, "duplicate goal link")
    # Old form clients omit this field to request the create-time kind default.
    default_auto = ("goal_id" not in request.path_params and not auto_fund_present
                    and kind in {"payoff", "sinking_fund"})
    try:
        txn_id, _, incarnation = linked_transaction_id.partition(":")
        if linked_transaction_id and (not txn_id.isascii() or not txn_id.isdecimal()):
            raise ValueError("invalid transaction choice")
        return CreateGoal.model_validate({
            "name": name, "kind": kind, "target_cents": dollars_to_cents(target),
            "start_month": start_month.strip(), "target_month": target_month.strip() or None,
            "monthly_contribution_cents": dollars_to_cents(monthly_contribution.strip() or "0"),
            "linked_transaction_id": _optional_int(txn_id), "linked_incarnation": incarnation or None,
            "linked_category_id": _optional_int(linked_category_id),
            "priority": _priority(priority), "brand_owner": brand_owner,
            "auto_fund": auto_fund == "1" if auto_fund is not None else default_auto,
            "color": color.strip() or "#FF9F43", "notes": notes,
        }).model_dump(exclude={"linked_category_id"} if "linked_category_id" not in submitted else set())
    except (ValueError, ArithmeticError):
        raise HTTPException(400, "invalid goal definition") from None


def _return_path(month: str) -> str:
    if not month:
        return "/goals"
    try:
        return f"/goals?month={repo_goals.review_month(month)}"
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _save_goal(definition: dict, month: str, *, goal_id: int | None = None,
               revision: str | None = None):
    target = _return_path(month)
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            saved = repo_goals.save_definition(conn, definition, goal_id=goal_id, revision=revision)
    except LookupError:
        raise HTTPException(404, "goal not found") from None
    except repo_goals.GoalChanged as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse(f"{target}#goal-{saved['goal_id']}", status_code=303, headers={"Cache-Control": "no-store"})


@router.post("/goals")
def create_goal(definition: dict = Depends(_definition_form), month: str = Form("")):
    return _save_goal(definition, month)


def _funding_page(request: Request, month: str | None, *, notice: str = "", status_code: int = 200):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")  # Show and fingerprint one consistent read snapshot.
        selected, months = _selected_month(conn, month)
        preview = repo_goals.funding_preview(conn, selected)
        locked = repo_period_policy.is_month_locked(conn, selected)
        participants = {row["id"] for row in preview["rows"] if row["participates"]}
        pace_forms = {}
        if participants and not locked and not settings.read_only:
            pace_forms = {
                goal["goal_id"]: {action: fields for action, fields in goal["plan_forms"].items()
                                  if action in ("catch-up", "extend")}
                for goal in repo_goals.goal_progress_rows(conn, selected, include_forms=True)
                if goal["goal_id"] in participants
            }
        ctx = {
            "active": "goals", "brand": "nancy", "selected_month": selected, "months": months,
            "preview": preview, "locked": locked, "pace_forms": pace_forms,
            "read_only": settings.read_only, "notice": notice,
        }
    return templates.TemplateResponse(request, "goals_close.html", ctx, status_code=status_code)


@router.get("/goals/close", response_class=HTMLResponse)
def close_review(request: Request, month: str | None = None):
    return _funding_page(request, month)


@router.post("/goals/close")
def run_close(request: Request, month: str = Form(...), preview: str = Form("")):
    try:
        selected = repo_goals.review_month(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_goals.close_month(conn, selected, expected_preview=preview)
    except repo_goals.FundingBlocked:
        return _funding_page(request, selected, notice="Nothing applied. Review the funding warning.", status_code=409)
    except repo_goals.FundingPreviewChanged:
        return _funding_page(request, selected, notice="Nothing applied. Review the updated preview.", status_code=409)
    except repo_period_policy.PeriodLockedError:
        return _funding_page(request, selected, notice="Nothing applied. The month is closed.", status_code=409)
    return RedirectResponse(f"/goals/close?{urlencode({'month': selected})}", status_code=303)


@router.get("/goals/{goal_id}/edit", response_class=HTMLResponse)
def edit_goal_page(request: Request, goal_id: HttpId, month: str | None = None):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = _goal_context(conn, selected_month=month, edit_goal_id=goal_id)
    return templates.TemplateResponse(request, "goals.html", ctx, headers={"Cache-Control": "no-store"})


@router.post("/goals/{goal_id}")
def update_goal(goal_id: HttpId, definition: dict = Depends(_definition_form),
                month: str = Form(""), revision: str | None = Form(None)):
    return _save_goal(definition, month, goal_id=goal_id, revision=revision)


async def _plan_fields(request: Request) -> dict[str, str]:
    if request.query_params:
        raise HTTPException(400, "Use goal form fields only")
    fields = {}
    for name, value in (await request.form()).multi_items():
        if name in fields or not isinstance(value, str):
            raise HTTPException(400, "Use one value per goal form field")
        fields[name] = value
    return fields


def _apply_plan(goal_id: int, action: str, fields: dict[str, str]):
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            repo_goals.apply_plan_action(conn, goal_id, action, fields)
    except LookupError:
        raise HTTPException(404, "goal not found") from None
    except repo_goals.GoalChanged as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return RedirectResponse(f"/goals?month={fields['month']}#goal-{goal_id}", status_code=303)


@router.post("/goals/{goal_id}/status")
def set_goal_status(goal_id: HttpId, fields: dict = Depends(_plan_fields)):
    return _apply_plan(goal_id, 'status', fields)


@router.post("/goals/{goal_id}/catch-up")
def catch_up_goal(goal_id: HttpId, fields: dict = Depends(_plan_fields)):
    return _apply_plan(goal_id, 'catch-up', fields)


@router.post("/goals/{goal_id}/extend")
def extend_goal(goal_id: HttpId, fields: dict = Depends(_plan_fields)):
    return _apply_plan(goal_id, 'extend', fields)
