"""Private Manage inspection. The browser forms remain the only write path."""
import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import get_settings
from ..db import engine
from ..db.repo_statement_expectations import normalize_month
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


@router.get("/manage")
def manage(request: Request, month: str | None = None):
    if not request.query_params:
        month = date.today().strftime("%Y-%m")
    elif month is None or month != month.strip() or len(request.query_params.multi_items()) != 1:
        raise HTTPException(400, "Supply one month in YYYY-MM format.")
    try:
        month = normalize_month(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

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
               "statement_requirement_modes", "statement_cadences")
    return {
        "month": month, "read_only": settings.read_only,
        "choices": {field: ctx[field] for field in choices},
        "accounts": accounts,
        "categories": [{field: row[field] for field in ("id", "name", "kind", "brand_owner", "color")}
                       for row in ctx["categories"]],
        "cardholders": [{field: row[field] for field in ("id", "card_last4", "account_id", "display_name",
                                                        "first_seen_at", "is_named")}
                        for row in ctx["card_holders"]],
    }
