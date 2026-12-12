"""Manual transaction routes: add / edit / delete a single transaction (+ its one split)."""
from __future__ import annotations

import sqlite3
from datetime import date
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...accounting import flows
from ...accounting.contract import FlowKind
from ...api.authority import is_api_request
from ...api.finance import transaction_edit_pin
from ...config import get_settings
from ...db import engine, repo_captures, repo_close, repo_embeddings, repo_goals, repo_ledger
from ..forms import dollars_to_cents
from ..templating import templates


def _guard_ledger_write(request: Request) -> None:
    if request.method == "POST" and get_settings().read_only:
        raise HTTPException(403, "transactions are read-only")


router = APIRouter(dependencies=[Depends(_guard_ledger_write)])


def _parse_date(raw: str) -> str:
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, "invalid date") from None
    return raw


def _get_category(conn: sqlite3.Connection, category_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "unknown category")
    return row


def _get_account(conn: sqlite3.Connection, account_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "unknown account")
    return row


def _signed_cents(
    category_kind: str,
    cents: int,
    flow_kind: FlowKind | str = FlowKind.UNKNOWN,
) -> int:
    """Sign new or changed amounts without conflating purpose and flow.

    A known flow supplies the intrinsic direction. Unknown preserves the legacy
    category-based sign until a reviewer identifies the movement. Transfer-like
    and reversal flows honour the sign entered because direction is contextual.
    """
    try:
        flow = flows.normalize_flow_kind(flow_kind)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if flow in (FlowKind.PURCHASE, FlowKind.FEE):
        return -abs(cents)
    if flow in (
        FlowKind.INCOME,
        FlowKind.INTEREST,
        FlowKind.REFUND,
        FlowKind.REIMBURSEMENT,
    ):
        return abs(cents)
    if flow != FlowKind.UNKNOWN:
        return cents
    if category_kind == "expense":
        return -abs(cents)
    if category_kind == "income":
        return abs(cents)
    return cents


def _form_context(conn: sqlite3.Connection, *, txn=None, splits=(),
                  lock_error: str = "") -> dict:
    capture_provenance = (
        repo_captures.provenance_for_document(
            conn, int(txn["source_document_id"])
        )
        if txn is not None and txn["source_document_id"] is not None
        else []
    )
    ctx = {
        "active": "activity",
        "brand": "finn",
        "read_only": get_settings().read_only,
        "txn": txn,
        "capture_provenance": capture_provenance,
    }
    if ctx["read_only"]:
        if txn is not None:
            ctx["account"] = _get_account(conn, txn["account_id"])
            ctx["splits"] = splits
            ctx["category_names"] = dict(conn.execute("SELECT id, name FROM categories"))
        return ctx
    return {
        **ctx,
        "accounts": conn.execute("SELECT * FROM accounts WHERE is_active=1 ORDER BY name").fetchall(),
        "categories": conn.execute("SELECT * FROM categories ORDER BY kind, name").fetchall(),
        "split": splits[0] if len(splits) == 1 else None,
        "multi_split": len(splits) > 1,
        "lock_error": lock_error,
        "today": date.today().isoformat(),
        "flow_kinds": list(FlowKind),
    }


def _goal_context(request: Request, conn: sqlite3.Connection, txn_id: int) -> dict[str, str]:
    """Preserve a verified goal link, never a caller-supplied return URL."""
    params = request.query_params
    if "goal_id" not in params and "incarnation" not in params:
        return {}
    try:
        goal_id = int(params["goal_id"])
        if not 0 < goal_id < 2**63:
            raise ValueError
        month = repo_goals.review_month(params["month"])
        incarnation = params["incarnation"]
    except (KeyError, ValueError):
        raise HTTPException(400, "invalid goal context") from None
    if get_settings().read_only:
        raise HTTPException(403, "transactions are read-only")
    txn = repo_goals.linked_transaction(conn, goal_id, txn_id, incarnation)
    if txn is None:
        raise HTTPException(404, "linked transaction unavailable")
    if txn["locked"]:
        raise HTTPException(409, "posting month is closed")
    query = urlencode({"month": month, "incarnation": incarnation})
    return {"edit_query": f"?goal_id={goal_id}&{query}",
            "goal_return": f"/goals/{goal_id}/transactions/{txn_id}?{query}",
            "goal_card": f"/goals?month={month}#goal-{goal_id}"}


def _edit_target(request: Request, conn: sqlite3.Connection, txn_id: int,
                 form_pins: list[str] | None = None) -> tuple[sqlite3.Row, list[sqlite3.Row], dict[str, str]]:
    """Resolve the GET snapshot or recheck it inside the POST's BEGIN IMMEDIATE."""
    context = _goal_context(request, conn, txn_id)
    txn = conn.execute("SELECT * FROM transactions WHERE id=?", (txn_id,)).fetchone()
    if txn is None:
        raise HTTPException(404, "unknown transaction")
    splits = conn.execute(
        "SELECT * FROM transaction_splits WHERE transaction_id=? ORDER BY id", (txn_id,)
    ).fetchall()
    try:
        pin = transaction_edit_pin(conn, txn, splits)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    query_pins = request.query_params.getlist("txn_pin")
    if (query_pins and query_pins != [pin]) or (form_pins is not None and form_pins != [pin]):
        raise HTTPException(409, "Transaction changed. Reload it before editing or deleting.")
    if query_pins:
        prefix = context.get("edit_query", "")
        context["edit_query"] = f"{prefix}{'&' if prefix else '?'}txn_pin={pin}"
    context["txn_pin"] = pin
    return txn, splits, context


def _direct_edit(request: Request) -> bool:
    """API callers and contextual links never enter the legacy override workflow."""
    return is_api_request(request) or "txn_pin" in request.query_params or "goal_id" in request.query_params


def _guard_edit(request: Request, conn: sqlite3.Connection, txn_id: int, override: str | None,
                target_month: str | None = None) -> list[str]:
    # Only the ordinary web editor can offer an audited soft-lock override.
    direct = _direct_edit(request)
    try:
        return repo_close.guard_transaction_write(
            conn, txn_id, override=override == "1" and not direct, extra_month=target_month
        )
    except repo_close.MonthLockedError as exc:
        if direct:
            raise HTTPException(409, str(exc)) from exc
        raise


def _render_edit_form(request: Request, conn: sqlite3.Connection, txn: sqlite3.Row,
                      splits: list[sqlite3.Row], context: dict[str, str], message: str = ""):
    ctx = _form_context(conn, txn=txn, splits=splits, lock_error=message)
    ctx.update(context)
    return templates.TemplateResponse(request, "txn_form.html", ctx)


@router.get("/txn/new", response_class=HTMLResponse)
def new_txn_form(request: Request):
    settings = get_settings()
    with engine.read_conn(settings.db_path, read_only=settings.read_only) as conn:
        ctx = _form_context(conn)
    return templates.TemplateResponse(request, "txn_form.html", ctx)


@router.post("/txn/new")
def create_txn(
    request: Request,
    posted_on: str = Form(...),
    description: str = Form(...),
    counterparty: str = Form(""),
    amount: str = Form(...),
    account_id: int = Form(...),
    category_id: int = Form(...),
    flow_kind: str = Form(FlowKind.UNKNOWN.value),
    notes: str = Form(""),
):
    posted_on = _parse_date(posted_on)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        _get_account(conn, account_id)
        category = _get_category(conn, category_id)
        entered = dollars_to_cents(amount)
        cents = _signed_cents(category["kind"], entered, flow_kind)
        # Legacy keyed forms can send a magnitude for a known flow, not an
        # explicit contrary sign or an unknown flow that would flip by category.
        if (is_api_request(request) and cents != entered
                and (flow_kind == FlowKind.UNKNOWN or amount.strip().startswith(("+", "-")))):
            raise HTTPException(422, "Conflicting amount sign. Review the flow and use POST /api/transactions.")
        try:
            txn_id = repo_ledger.insert_transaction(
                conn,
                account_id=account_id,
                posted_on=posted_on,
                description=description,
                counterparty=counterparty,
                amount_cents=cents,
                source="manual",
                external_id=f"manual:{uuid4().hex}",
                source_document_id=None,
                source_confidence=1.0,
                flow_kind=flow_kind,
                notes=notes,
            )
        except repo_close.MonthLockedError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if txn_id is not None:
            repo_ledger.insert_split(conn, transaction_id=txn_id, category_id=category_id, amount_cents=cents)
            repo_embeddings.enqueue_embed_transactions(conn)
    return RedirectResponse("/activity", status_code=303)


@router.get("/txn/{txn_id}/edit", response_class=HTMLResponse)
def edit_txn_form(request: Request, txn_id: int):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        return _render_edit_form(request, conn, *_edit_target(request, conn, txn_id))


@router.post("/txn/{txn_id}/edit")
def update_txn(
    request: Request,
    txn_id: int,
    posted_on: str = Form(...),
    description: str = Form(...),
    counterparty: str = Form(""),
    notes: str = Form(""),
    amount: str | None = Form(None),
    category_id: int | None = Form(None),
    flow_kind: str | None = Form(None),
    override: str | None = Form(None),
    txn_pin: list[str] | None = Form(None),
):
    posted_on = _parse_date(posted_on)
    entered_amount = dollars_to_cents(amount) if amount is not None else None
    if entered_amount == 0:
        raise HTTPException(400, "amount_cents must be non-zero")
    target_month = posted_on[:7]
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        txn, splits, context = _edit_target(request, conn, txn_id, txn_pin)
        if txn["source"] == "opening" and (amount is not None or category_id is not None):
            # Opening-balance txns are system-generated transfers; reclassifying the
            # amount/category here would corrupt the account's starting balance.
            raise HTTPException(400, "opening balance amount/category cannot be edited")
        old_amount = int(txn["amount_cents"])
        old_category_id = int(splits[0]["category_id"]) if len(splits) == 1 else None
        old_posted_on = txn["posted_on"]
        old_description = txn["description"]
        old_counterparty = txn["counterparty"]
        old_notes = txn["notes"]
        old_flow_kind = txn["flow_kind"]
        new_amount = old_amount
        new_category_id = old_category_id
        if amount is not None or category_id is not None:
            if amount is None or entered_amount is None or category_id is None or len(splits) != 1:
                raise HTTPException(400, "amount and category require a single split and must be supplied together")
            category = _get_category(conn, category_id)
            new_category_id = category_id
            new_amount = entered_amount
            # Legacy unkeyed clients sent an unsigned debit magnitude without a flow.
            # Current forms and keyed edits submit signed values, not magnitudes.
            if (flow_kind is None and txn_pin is None and not _direct_edit(request)
                    and old_amount < 0 and not amount.strip().startswith(("+", "-"))):
                new_amount = _signed_cents(category["kind"], new_amount, old_flow_kind)
        if amount is not None or flow_kind is not None:
            try:
                flows.validate_flow_amount(flow_kind if flow_kind is not None else old_flow_kind, new_amount)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

        try:
            locked_months = _guard_edit(request, conn, txn_id, override, target_month)
        except repo_close.MonthLockedError as exc:
            return _render_edit_form(
                request, conn, txn, splits, context,
                f"{exc.month} is closed. Tick “override the lock” to edit it — the change is audited.",
            )
        conn.execute(
            "UPDATE transactions SET posted_on=?, description=?, counterparty=?, notes=? WHERE id=?",
            (posted_on, description, counterparty, notes, txn_id),
        )
        if new_amount != old_amount:
            conn.execute("UPDATE transactions SET amount_cents=? WHERE id=?", (new_amount, txn_id))
        if new_amount != old_amount or new_category_id != old_category_id:
            conn.execute(
                "UPDATE transaction_splits SET category_id=?, amount_cents=? WHERE id=?",
                (new_category_id, new_amount, splits[0]["id"]),
            )
        new_flow_kind = old_flow_kind
        if flow_kind is not None and txn["source"] != "opening":
            try:
                flows.set_flow_kind(
                    conn,
                    txn_id,
                    flow_kind,
                    actor="web:ledger",
                    reason="manual transaction edit",
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            new_flow_kind = flow_kind
        for month in locked_months:
            field, old_value, new_value = _edit_audit_change(
                old_category_id=old_category_id, new_category_id=new_category_id,
                old_amount=old_amount, new_amount=new_amount,
                old_flow_kind=old_flow_kind, new_flow_kind=new_flow_kind,
                old_posted_on=old_posted_on, new_posted_on=posted_on,
                old_description=old_description, new_description=description,
                old_counterparty=old_counterparty, new_counterparty=counterparty,
                old_notes=old_notes, new_notes=notes,
            )
            repo_close.record_audit(
                conn, month=month, entity="transaction", entity_id=txn_id,
                field=field, old_value=old_value, new_value=new_value,
                reason="override edit via ledger",
            )
        repo_embeddings.enqueue_embed_transactions(conn)
    return RedirectResponse(context.get("goal_return", "/activity"), status_code=303)


def _edit_audit_change(*, old_category_id, new_category_id, old_amount, new_amount,
                       old_flow_kind, new_flow_kind,
                       old_posted_on, new_posted_on, old_description, new_description,
                       old_counterparty, new_counterparty, old_notes, new_notes):
    """Pick the single most meaningful field changed by an override edit for the audit row.

    Priority reflects financial impact: category/amount first, then a date move (which
    can cross a closed-month boundary), then the free-text fields. Reporting the field
    that actually changed keeps the close audit trail truthful.
    """
    if old_category_id != new_category_id:
        return ("category_id", old_category_id, new_category_id)
    if old_amount != new_amount:
        return ("amount_cents", old_amount, new_amount)
    if old_flow_kind != new_flow_kind:
        return ("flow_kind", old_flow_kind, new_flow_kind)
    if old_posted_on != new_posted_on:
        return ("posted_on", old_posted_on, new_posted_on)
    for field, old_value, new_value in (
        ("description", old_description, new_description),
        ("counterparty", old_counterparty, new_counterparty),
        ("notes", old_notes, new_notes),
    ):
        if old_value != new_value:
            return (field, old_value, new_value)
    return ("fields", None, None)


@router.post("/txn/{txn_id}/delete")
def delete_txn(request: Request, txn_id: int, override: str | None = Form(None),
               txn_pin: list[str] | None = Form(None)):
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        row, splits, context = _edit_target(request, conn, txn_id, txn_pin)
        try:
            locked_months = _guard_edit(request, conn, txn_id, override)
        except repo_close.MonthLockedError as exc:
            return _render_edit_form(
                request, conn, row, splits, context,
                f"{exc.month} is closed. Tick “override the lock” to delete this "
                "transaction — the deletion is audited.",
            )
        for month in locked_months:
            repo_close.record_audit(
                conn, month=month, entity="transaction", entity_id=txn_id,
                field="deleted", old_value=int(row["amount_cents"]), new_value=None,
                reason="override delete via ledger",
            )
        conn.execute("DELETE FROM transactions WHERE id=?", (txn_id,))  # splits cascade
    return RedirectResponse(context.get("goal_card", "/activity"), status_code=303)
