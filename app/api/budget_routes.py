"""Keyed readback for the usual Budget editor. Saves use the same form as the UI."""
from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import get_settings
from ..db import engine, repo_budgets
from ..db.repo_statement_expectations import normalize_month
from .auth import require_api_token
from .private_json import PrivateJSONRoute

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


def budget_month(request: Request, month: str | None = None) -> str | None:
    """Never silently substitute a different month for an explicit selection."""
    if not request.query_params:
        return None
    if month is None or month != month.strip() or len(request.query_params.multi_items()) != 1:
        raise HTTPException(400, "Supply one month in YYYY-MM format.")
    try:
        return normalize_month(month)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def required_budget_month(month: str | None = Depends(budget_month)) -> str:
    if month is None:
        raise HTTPException(400, "Supply one month in YYYY-MM format.")
    return month


@router.get("/budgets")
def usual_budgets(month: str = Depends(required_budget_month)):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        ctx = repo_budgets.budget_management_context(conn, month)
    return {
        "month": ctx["selected_month"],
        "currency": ctx["currency"],
        "read_only": settings.read_only,
        "big_ticket_threshold_cents": ctx["big_ticket_threshold_cents"],
        "owners": [{"id": m["id"], "name": m["name"]} for m in ctx["household_members"] if m["is_active"]],
        "rows": [
            {
                "category_id": row["category_id"],
                "category_name": row["category_name"],
                "usual_cents": row["budget_cents"] if row["has_usual_budget"] else None,
                "actual_cents": row["actual_cents"],
                "owner_member_id": row["owner_member_id"],
                "is_leisure": bool(row["is_leisure"]),
            }
            for row in ctx["budget_rows"]
        ],
    }
