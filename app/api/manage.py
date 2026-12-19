"""Private setup and Manage inspection. Writes stay with the existing handlers."""
import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Path, Request

from ..config import get_settings
from ..db import engine
from ..db.repo_statement_expectations import normalize_month
from ..setup import SetupStatus, setup_status
from ..web.routes.manage import editor_context, statement_requirement
from .auth import require_api_token
from .private_json import PrivateJSONRoute

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


def _policy(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    fields = ("id", "effective_from_month", "configuration_state", "requirement_mode", "cadence",
              "anchor_month", "active_from", "active_to")
    policy = {field: row[field] for field in fields}
    # As in Manage's policy_date, a generated baseline isn't a household choice.
    if row["effective_from_month"] == "0001-01" and row["created_by"] in ("system:account-create", "migration:030"):
        policy["effective_from_month"] = None
    return policy


def _inspection_month(request: Request, month: str | None) -> str:
    if month is None or month != month.strip() or len(request.query_params.multi_items()) != 1:
        raise HTTPException(400, "Supply one month in YYYY-MM format.")
    try:
        return normalize_month(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/setup")
def inspect_setup(request: Request, month: str) -> SetupStatus:
    """Inspect current household setup for one explicit YYYY-MM without changing it."""
    month = _inspection_month(request, month)
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        return setup_status(conn, month, read_only=settings.read_only)


@router.get("/setup/members/{member_id}")
def setup_member(request: Request, member_id: str = Path(pattern=r"^[1-9][0-9]{0,18}$")):
    """Verify an exact name even after an inactive recovery row leaves Connections."""
    if request.query_params:
        raise HTTPException(400, "Supply only the member ID in the path.")
    with engine.read_conn(get_settings().db_path) as conn:
        row = conn.execute(
            "SELECT id, name, is_active, name_required FROM household_members WHERE id=?", (member_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Member not found.")
    return {"id": row["id"], "name": row["name"], "is_active": bool(row["is_active"]),
            "needs_name": bool(row["name_required"])}


@router.get("/manage")
def manage(request: Request, month: str | None = None):
    month = _inspection_month(request, month) if request.query_params else date.today().strftime("%Y-%m")

    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = editor_context(conn, month)
        accounts = []
        for row in ctx["accounts"]:
            key = row["id"]
            opening = ctx["openings"].get(key)
            policy = ctx["statement_policies"].get(key)
            requirement, prepared = statement_requirement(conn, key, month, policy)
            accounts.append({
                "id": key, "name": row["name"], "institution": row["institution"], "kind": row["kind"],
                "currency": row["currency"], "external_ref": row["external_ref"], "is_active": row["is_active"],
                "opening": None if opening is None else {
                    "transaction_id": opening["id"], "posted_on": opening["posted_on"],
                    "amount_cents": opening["amount_cents"],
                },
                "statement_policy": _policy(policy),
                "latest_statement_policy": _policy(ctx["latest_statement_policies"].get(key)),
                "requirement": requirement, "prepared": prepared,
            })
    choices = ("account_kinds", "category_kinds", "brand_owners", "statement_configurations",
               "statement_requirement_modes", "statement_cadences", "card_roles")
    return {
        "month": month, "read_only": settings.read_only,
        "choices": {
            **{field: ctx[field] for field in choices},
            "card_accounts": [{"account_id": row["account_id"], "account_key": row["account_key"]}
                              for row in ctx["card_accounts"]],
        },
        "accounts": accounts,
        "categories": [{field: row[field] for field in ("id", "name", "kind", "brand_owner", "color")}
                       for row in ctx["categories"]],
        "cardholders": [{field: row[field] for field in ("id", "card_last4", "account_id", "display_name",
                                                        "first_seen_at", "is_named", "role")}
                        for row in ctx["card_holders"]],
    }
