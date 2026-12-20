"""Manage accounts, cards, categories, opening balances and transport settings."""
from __future__ import annotations

import sqlite3
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...accounting.contract import FlowKind
from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine, repo_card_holders
from ...db import (
    repo_captures,
    repo_close,
    repo_ledger,
    repo_statement_expectations,
)
from ..forms import dollars_to_cents, local_origin
from ..templating import templates
from .pwa import STATIC_DIR, static_assets_version


class ReadOnlyCardForm(HTTPException):
    """A previously opened card form lost write access before submission."""


def read_only_card_response(request: Request, exc: Exception):
    return templates.TemplateResponse(request, "manage.html", {
        **_context(request), "cards_open": True,
        "card_error": "Manage is now read-only. Your change was not saved.",
    }, status_code=403, headers={"Cache-Control": "no-store"})


def _trusted_card_origin(request: Request) -> bool:
    origin = local_origin(request)
    return bool(origin and request.headers.getlist("origin") == [origin]
                and request.headers.getlist("sec-fetch-site") in ([], ["same-origin"]))


def _require_writable(request: Request) -> None:
    if request.method == "POST" and get_settings().read_only:
        if (request.scope.get("endpoint") in (register_cardholder, name_cardholder)
                and not is_api_request(request) and "text/html" in request.headers.get("accept", "")
                and _trusted_card_origin(request)):
            raise ReadOnlyCardForm(403, "read_only")
        raise HTTPException(403, "read_only")


router = APIRouter(dependencies=[Depends(_require_writable)])

ACCOUNT_KINDS = {"chequing", "savings", "credit", "cash", "investment"}
CATEGORY_KINDS = {"income", "expense", "transfer"}
BRAND_OWNERS = {"finn", "nancy", "shared"}


def _ensure_opening_balance_category(conn: sqlite3.Connection) -> int:
    """Get-or-create the system 'Opening Balance' category (kind=transfer, so cashflow ignores it)."""
    row = conn.execute(
        "SELECT id FROM categories WHERE name='Opening Balance' AND kind='transfer'"
    ).fetchone()
    if row:
        return int(row["id"])
    taken = conn.execute("SELECT kind FROM categories WHERE name='Opening Balance'").fetchone()
    if taken:
        raise HTTPException(
            400,
            f"'Opening Balance' category already exists with kind={taken['kind']!r}, expected 'transfer'",
        )
    cur = conn.execute(
        "INSERT INTO categories(name, kind, brand_owner, color) "
        "VALUES ('Opening Balance','transfer','shared','#9AA5B1')"
    )
    return int(cur.lastrowid)


def _policy_options() -> dict:
    return {
        "can_edit_policy": not get_settings().read_only,
        "statement_configurations": [
            item.value for item in repo_statement_expectations.PolicyConfiguration
        ],
        "statement_requirement_modes": [
            item.value for item in repo_statement_expectations.RequirementMode
        ],
        "statement_cadences": [
            item.value for item in repo_statement_expectations.StatementCadence
        ],
    }


def editor_context(conn: sqlite3.Connection, month: str) -> dict:
    """Shared Manage inputs, separate from capture settings and runtime state."""
    accounts = conn.execute(
        "SELECT id, name, institution, kind, currency, is_active, external_ref FROM accounts ORDER BY name"
    ).fetchall()
    return {
        "accounts": accounts,
        "statement_policies": {
            account["id"]: policy
            for account in accounts
            if (policy := repo_statement_expectations.policy_for_month(conn, account["id"], month)) is not None
        },
        "latest_statement_policies": repo_statement_expectations.latest_policies(conn),
        "statement_effective_month": month,
        **_policy_options(),
        "categories": conn.execute(
            "SELECT id, name, kind, brand_owner, color FROM categories ORDER BY kind, name"
        ).fetchall(),
        "openings": {
            row["account_id"]: row for row in conn.execute(
                "SELECT id, account_id, amount_cents, posted_on FROM transactions WHERE source='opening'"
            )
        },
        "account_kinds": sorted(ACCOUNT_KINDS),
        "category_kinds": sorted(CATEGORY_KINDS),
        "brand_owners": sorted(BRAND_OWNERS),
        "card_accounts": repo_card_holders.card_accounts(conn),
        "card_roles": repo_card_holders.CARD_ROLES,
        "card_holders": repo_card_holders.listing(conn),
    }


def _context(request: Request) -> dict:
    settings = get_settings()
    runtime = getattr(request.app.state, "telegram_runtime", None)
    runtime_snapshot = (
        runtime.snapshot()
        if runtime is not None
        else {
            "configured": bool(
                settings.telegram_bot_token and settings.telegram_chat_id
            ),
            "allowed": False,
            "running": False,
        }
    )
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        editor = editor_context(conn, date.today().strftime("%Y-%m"))
        capture_transports = repo_captures.transport_settings(
            conn,
            strict_local_mode=settings.strict_local_mode,
            configured_channels=(
                {"telegram"} if runtime_snapshot["configured"] else set()
            ),
            running_channels=(
                {"telegram"} if runtime_snapshot["running"] else set()
            ),
        )
        capture_metrics = repo_captures.capture_metrics(conn)
    eligible = {row["account_id"] for row in editor["card_accounts"]}
    return {
        **editor,
        "asset_version": f"?v={static_assets_version(STATIC_DIR)}",
        "brand": "finn",
        "active": "more",
        "read_only": settings.read_only,
        "can_edit_cards": not settings.read_only and bool(local_origin(request)),
        "has_unclassified_cards": any(card["account_id"] in eligible and card["role"] is None
                                      for card in editor["card_holders"]),
        "card_draft": {},
        "strict_local_mode": settings.strict_local_mode,
        "capture_transports": capture_transports,
        "capture_metrics": capture_metrics,
        "unnamed_card_count": sum(not card["is_named"] for card in editor["card_holders"]),
    }


def _canonical_statement_policy_fields(
    configuration_state: str,
    requirement_mode: str,
    cadence: str,
    anchor_month: str,
) -> tuple[str | None, str | None, str | None]:
    mode = requirement_mode or None
    normalized_cadence = cadence or None
    normalized_anchor = anchor_month or None
    if configuration_state == "unconfigured":
        return None, None, None
    if requirement_mode == "no_statement":
        return "no_statement", "none", None
    if requirement_mode == "required" and cadence == "monthly":
        return "required", "monthly", None
    return mode, normalized_cadence, normalized_anchor


def _account_destination(setup_month: str | None) -> str:
    # This is return navigation only. It never changes a policy's effective month.
    if setup_month is None:
        return "/manage"
    try:
        month = repo_statement_expectations.normalize_month(setup_month)
    except ValueError as exc:
        raise HTTPException(400, "Invalid setup month") from exc
    if month != setup_month:
        raise HTTPException(400, "Invalid setup month")
    return f"/manage?setup_month={month}#accounts"


@router.get("/manage", response_class=HTMLResponse)
def manage_page(request: Request, setup_month: str | None = None, section: str | None = None,
                edit_card: int | None = None, existing_card: int | None = None):
    _account_destination(setup_month)
    context = _context(request)
    if not context["can_edit_cards"] or existing_card is not None or not any(
        c["id"] == edit_card for c in context["card_holders"]
    ):
        edit_card = None
    return templates.TemplateResponse(request, "manage.html", {
        **context, "cards_open": section == "cardholders", "selected_month": setup_month,
        "edit_card": edit_card, "existing_card": existing_card,
    }, headers={"Cache-Control": "no-store"})


@router.post("/manage/capture-transports/telegram")
def record_telegram_transport_decision(
    decision: str = Form(...),
    acknowledge: str = Form(""),
):
    if decision == "consented" and acknowledge != "1":
        raise HTTPException(
            400,
            "consent requires acknowledging that Telegram receives files and replies",
        )
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_captures.record_transport_decision(
                conn,
                transport="telegram",
                decision=decision,
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse("/manage#capture-privacy", status_code=303)


@router.post("/manage/accounts")
def create_account(name: str = Form(...), institution: str = Form(""), kind: str = Form(...),
                    external_ref: str = Form(""), setup_month: str | None = Form(None)):
    destination = _account_destination(setup_month)
    if kind not in ACCOUNT_KINDS:
        raise HTTPException(400, "invalid account kind")
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO accounts(name, institution, kind, external_ref) VALUES (?,?,?,?)",
            (name, institution, kind, external_ref),
        )
    return RedirectResponse(destination, status_code=303)


@router.post("/manage/accounts/{account_id}")
def update_account(account_id: int, name: str = Form(...), institution: str = Form(""),
                    kind: str = Form(...), external_ref: str = Form(""), is_active: int = Form(...),
                    setup_month: str | None = Form(None)):
    destination = _account_destination(setup_month)
    if kind not in ACCOUNT_KINDS:
        raise HTTPException(400, "invalid account kind")
    if is_active not in (0, 1):
        raise HTTPException(400, "invalid is_active")
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        conn.execute(
            "UPDATE accounts SET name=?, institution=?, kind=?, external_ref=?, is_active=? WHERE id=?",
            (name, institution, kind, external_ref, is_active, account_id),
        )
    return RedirectResponse(destination, status_code=303)


def _validate_review_month(month: str) -> None:
    try:
        normalized = repo_statement_expectations.normalize_month(month)
    except ValueError as exc:
        raise HTTPException(400, "Invalid review month") from exc
    if month != normalized or month > date.today().strftime("%Y-%m"):
        raise HTTPException(400, "Invalid review month")


def statement_requirement(
    conn: sqlite3.Connection, account_id: int, month: str, policy: sqlite3.Row | None,
) -> tuple[str, bool]:
    prepared = conn.execute(
        "SELECT requirement_state FROM account_statement_expectations WHERE account_id=? AND period_month=?",
        (account_id, month),
    ).fetchone()
    if prepared is not None:
        return prepared["requirement_state"], True
    if policy is None:
        return "unconfigured", False
    return repo_statement_expectations.requirement_for_month(dict(policy), month), False


@router.get("/manage/accounts/{account_id}/statement-policy", response_class=HTMLResponse)
def close_statement_policy(
    request: Request, account_id: Annotated[str, Path(pattern=r"^[1-9][0-9]{0,18}$")], month: str,
):
    _validate_review_month(month)
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute("BEGIN")  # The policy and prepared requirement describe one read snapshot.
        account = conn.execute("SELECT id, name, institution, kind FROM accounts WHERE id=?", (account_id,)).fetchone()
        if account is None:
            raise HTTPException(404, "Account not found")
        policy = repo_statement_expectations.policy_for_month(conn, account["id"], month)
        requirement, prepared = statement_requirement(conn, account["id"], month, policy)
    return templates.TemplateResponse(request, "statement_policy.html", {
        "brand": "finn", "active": "more", "a": account, "month": month,
        "review_policy": policy, "requirement": requirement, "prepared": prepared,
        **_policy_options(),
    })


@router.post("/manage/accounts/{account_id}/statement-policy")
def record_statement_policy(
    account_id: int,
    effective_from_month: str = Form(...),
    configuration_state: str = Form(...),
    requirement_mode: str = Form(""),
    cadence: str = Form(""),
    anchor_month: str = Form(""),
    active_from: str = Form(""),
    active_to: str = Form(""),
    reason: str = Form(...),
    month: str | None = None,  # Close navigation context, never a policy input.
):
    settings = get_settings()
    if month is not None:
        _validate_review_month(month)
    requirement_mode, cadence, anchor_month = _canonical_statement_policy_fields(
        configuration_state,
        requirement_mode,
        cadence,
        anchor_month,
    )
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_statement_expectations.record_policy(
                conn,
                account_id=account_id,
                effective_from_month=effective_from_month,
                configuration_state=configuration_state,
                requirement_mode=requirement_mode,
                cadence=cadence,
                anchor_month=anchor_month,
                active_from=active_from or None,
                active_to=active_to or None,
                actor="web:manage",
                reason=reason,
            )
    except repo_close.MonthLockedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise HTTPException(400, str(exc)) from exc
    destination = f"/close?month={month}#policy-account-{account_id}" if month else "/manage"
    return RedirectResponse(destination, status_code=303)


@router.post("/manage/categories")
def create_category(name: str = Form(...), kind: str = Form(...), brand_owner: str = Form("finn"),
                     color: str = Form("#4EA1FF")):
    if kind not in CATEGORY_KINDS:
        raise HTTPException(400, "invalid category kind")
    if brand_owner not in BRAND_OWNERS:
        raise HTTPException(400, "invalid brand_owner")
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            conn.execute(
                "INSERT INTO categories(name, kind, brand_owner, color) VALUES (?,?,?,?)",
                (name, kind, brand_owner, color),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(400, "category name already exists") from None
    return RedirectResponse("/manage", status_code=303)


@router.post("/manage/categories/{category_id}")
def update_category(category_id: int, name: str = Form(...), brand_owner: str = Form(...),
                     color: str = Form(...)):
    if brand_owner not in BRAND_OWNERS:
        raise HTTPException(400, "invalid brand_owner")
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            row = conn.execute("SELECT name FROM categories WHERE id=?", (category_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "category not found")
            if row["name"] == "Uncategorized" and name != "Uncategorized":
                raise HTTPException(400, "cannot rename Uncategorized")
            conn.execute(
                "UPDATE categories SET name=?, brand_owner=?, color=? WHERE id=?",
                (name, brand_owner, color, category_id),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(400, "category name already exists") from None
    return RedirectResponse("/manage", status_code=303)


@router.post("/manage/accounts/{account_id}/opening")
def set_opening_balance(account_id: int, amount: str = Form(...), posted_on: str = Form("")):
    cents = dollars_to_cents(amount)
    if posted_on:
        try:
            posted_on = date.fromisoformat(posted_on).isoformat()
        except ValueError:
            raise HTTPException(400, "invalid date")
    else:
        posted_on = date.today().isoformat()

    external_id = f"open:{account_id}"
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        category_id = _ensure_opening_balance_category(conn)
        existing = conn.execute(
            "SELECT id FROM transactions WHERE source='opening' AND external_id=?", (external_id,)
        ).fetchone()
        if existing:
            txn_id = int(existing["id"])
            try:
                repo_close.guard_transaction_write(
                    conn,
                    txn_id,
                    extra_month=posted_on[:7],
                )
            except repo_close.MonthLockedError as exc:
                raise HTTPException(409, str(exc)) from exc
            conn.execute(
                "UPDATE transactions SET amount_cents=?, posted_on=? WHERE id=?",
                (cents, posted_on, txn_id),
            )
            conn.execute(
                "UPDATE transaction_splits SET amount_cents=? WHERE transaction_id=?",
                (cents, txn_id),
            )
        else:
            try:
                txn_id = repo_ledger.insert_transaction(
                    conn, account_id=account_id, posted_on=posted_on,
                    description="Opening balance", counterparty="",
                    amount_cents=cents, source="opening", external_id=external_id,
                    source_document_id=None, source_confidence=1.0,
                    flow_kind=FlowKind.OPENING,
                )
            except repo_close.MonthLockedError as exc:
                raise HTTPException(409, str(exc)) from exc
            if txn_id is not None:
                repo_ledger.insert_split(conn, transaction_id=txn_id, category_id=category_id,
                                         amount_cents=cents)
    return RedirectResponse("/manage", status_code=303)


async def _check_cardholder_form(request: Request) -> str | None:
    if not is_api_request(request) and not _trusted_card_origin(request):
        raise HTTPException(403, "Trusted origin required.")
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Submit a cardholder form.")
    form = await request.form()
    if request.url.query or len(form.multi_items()) != len(form):
        raise HTTPException(400, "Submit each field once in the form only.")
    if "card_last4" not in request.path_params:
        if set(form) != {"account_key", "card_last4", "role"}:
            raise HTTPException(400, "Submit one account, the last four digits and a role.")
        return None
    scoped = {"display_name", "cardholder_id", "account_id"}
    if (not is_api_request(request) and set(form) == scoped | {"expected_name", "name_encoding"}
            and form["name_encoding"] == "hex" and form["cardholder_id"]):
        return "hex"
    if (set(form) not in ({"display_name"}, scoped, scoped | {"expected_name"})
            or ("cardholder_id" in form and not form["cardholder_id"])):
        raise HTTPException(400, "Submit one cardholder and account with the name.")
    # FastAPI's Form defaults collapse an explicitly empty name and an omitted check.
    return "plain" if "expected_name" in form else None


def _card_error(request: Request, error: ValueError, **draft: str):
    status = 409 if isinstance(error, repo_card_holders.CardConflict) else 400
    if is_api_request(request):
        raise HTTPException(status, str(error), headers={"Cache-Control": "no-store"}) from None
    return templates.TemplateResponse(request, "manage.html", {
        **_context(request), "cards_open": True, "card_error": str(error), "card_draft": draft,
    }, status_code=status, headers={"Cache-Control": "no-store"})


def _card_saved(request: Request, holder_id: int, *, already_registered: bool = False) -> RedirectResponse:
    destination = "/manage"
    if not is_api_request(request):
        notice = f"&existing_card={holder_id}" if already_registered else ""
        destination = f"/manage?section=cardholders{notice}#cardholder-{holder_id}"
    return RedirectResponse(destination, status_code=303)


@router.post("/manage/cardholders", dependencies=[Depends(_check_cardholder_form)])
def register_cardholder(
    request: Request, account_key: str = Form(""), card_last4: str = Form(""), role: str = Form(""),
):
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            result = repo_card_holders.register(conn, account_key=account_key, card_last4=card_last4, role=role)
    except ValueError as exc:
        # Never reflect a pasted full number or truncate it to a valid suffix.
        return _card_error(request, exc, account_key=account_key,
                           card_last4=card_last4 if len(card_last4) <= 4 else "", role=role)
    return _card_saved(request, result.holder_id, already_registered=result.already_registered)


@router.post("/manage/cardholders/{card_last4}")
def name_cardholder(
    request: Request, card_last4: str, display_name: str = Form(""),
    cardholder_id: str = Form(""), account_id: str = Form(""),
    expected_name: str = Form(""), prior_format: str | None = Depends(_check_cardholder_form),
):
    """Name the person who spends on a card.

    Naming is never required: an unnamed card keeps reporting under its
    placeholder rather than blocking a statement or a close.
    """
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            # set_name is an upsert. Resolve the observed scope under the writer lock
            # so a stale form cannot create a new mapping or rename another card.
            rows = conn.execute(
                """SELECT h.id, h.account_id, h.display_name, r.role
                   FROM card_holders h LEFT JOIN card_roles r ON r.cardholder_id = h.id
                   WHERE h.card_last4=?""", (card_last4,)
            ).fetchall()
            if cardholder_id:
                rows = [row for row in rows if str(row["id"]) == cardholder_id]
            # Legacy name-only forms are safe only for a lone household default.
            scope = rows[0]["account_id"] if len(rows) == 1 else None
            if len(rows) != 1 or account_id != ("" if scope is None else str(scope)):
                raise repo_card_holders.CardConflict("Cardholder selection changed. Check the account and card again.")
            # Older clients only knew about observed cards without a role.
            if prior_format is None and rows[0]["role"] is not None:
                raise repo_card_holders.CardConflict("Check the current name before saving a registered card.")
            # Native forms normalize line breaks. Compare legacy CR, LF and CRLF losslessly.
            current_name = rows[0]["display_name"]
            if prior_format == "hex":
                current_name = current_name.encode("utf-8").hex()
            if prior_format is not None and current_name != expected_name:
                raise repo_card_holders.CardConflict("This name changed. Review the current name before editing again.")
            repo_card_holders.set_name(conn, card_last4, display_name, account_id=scope)
    except ValueError as exc:
        return _card_error(request, exc, display_name=display_name)
    return _card_saved(request, rows[0]["id"])
