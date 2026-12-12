"""Keyed Goals inspection and explicit funding, sharing the web allocator."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..db import engine, repo_goals, repo_period_policy
from .auth import require_api_token
from .finance import transaction_edit_pin
from .finance_schemas import HttpId
from .goal_schemas import CreateGoal, ReplaceGoal
from .private_json import PrivateJSONRoute


router = APIRouter(prefix="/api/goals", tags=["goals"], dependencies=[Depends(require_api_token)],
                   route_class=PrivateJSONRoute)


class ApplyFunding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    month: str
    fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


def _month(month: str) -> str:
    try:
        return repo_goals.review_month(month)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
def goals(month: str):
    month = _month(month)
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        rows = repo_goals.goal_progress_rows(conn, month, include_forms=not settings.read_only)
    return {"month": month, "goals": [{
        "goal_id": g["goal_id"], "name": g["name"], "status": g["status"], "payoff": g["payoff"],
        "definition_href": f"/api/goals/{g['goal_id']}",
        "plan_forms": g.get("plan_forms", {}),
        "linked_transaction_id": g["linked_transaction_id"],
        "transaction_href": (
            f"/api/goals/{g['goal_id']}/transactions/{g['linked_transaction_id']}"
            f"?month={month}&incarnation={g['linked_incarnation']}" if g["linked_incarnation"] else None
        ),
    } for g in rows]}


@router.get("/options")
def goal_options():
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        options = repo_goals.goal_form_options(conn)
    return {"read_only": settings.read_only,
            "categories": [dict(row) for row in options["categories"]],
            "transactions": [dict(row) for row in options["transactions"]]}


@router.get("/{goal_id}")
def goal(goal_id: HttpId):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        try:
            return {**repo_goals.goal_definition(conn, goal_id), "read_only": settings.read_only}
        except LookupError:
            raise HTTPException(404, "goal not found") from None


def _save_goal(body: CreateGoal, goal_id: int | None = None):
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, "goals are read-only")
    fields = body.model_dump()
    revision = fields.pop("revision", None)
    try:
        with engine.write_tx(settings.db_path) as conn:
            saved = repo_goals.save_definition(conn, fields, goal_id=goal_id, revision=revision)
    except LookupError:
        raise HTTPException(404, "goal not found") from None
    except repo_goals.GoalChanged as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {**saved, "read_only": settings.read_only}


@router.post("")
def create_goal(body: CreateGoal):
    return _save_goal(body)


@router.post("/{goal_id}")
def replace_goal(goal_id: HttpId, body: ReplaceGoal):
    return _save_goal(body, goal_id)


@router.get("/{goal_id}/transactions/{txn_id}")
def transaction(goal_id: HttpId, txn_id: HttpId, month: str, incarnation: str = Query(pattern="^[0-9a-f]{32}$")):
    month = _month(month)
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        txn = repo_goals.linked_transaction(conn, goal_id, txn_id, incarnation)
        if txn is None:
            raise HTTPException(404, "linked transaction unavailable")
        edit_href = None
        if not (settings.read_only or txn["locked"]):
            # Pin the full ledger rows in this snapshot, not the Goals display projection.
            row = conn.execute("SELECT * FROM transactions WHERE id=?", (txn_id,)).fetchone()
            splits = conn.execute("SELECT * FROM transaction_splits WHERE transaction_id=? ORDER BY id", (txn_id,))
            pin = transaction_edit_pin(conn, row, splits)
            edit_href = f"/txn/{txn_id}/edit?goal_id={goal_id}&month={month}&incarnation={incarnation}&txn_pin={pin}"
    return {"month": month, "transaction": txn, "can_edit": edit_href is not None, "edit_href": edit_href}


def _preview(conn, month: str, read_only: bool) -> dict:
    preview = repo_goals.funding_preview(conn, month)
    locked = repo_period_policy.is_month_locked(conn, month)
    # Keep goal notes and raw ledger metadata out of this funding projection.
    fields = ("id", "name", "kind", "status", "priority", "linked_category_id", "planned_cents",
              "actual_cents", "ledger_status", "source", "allocation", "changes", "payoff")
    return {
        **preview, "locked": locked, "read_only": read_only,
        "can_apply": preview["changes"] and not (locked or read_only),
        "rows": [{**{key: row[key] for key in fields},
                  "applied_sources": row["note_json"]["sources"]
                  if row["ledger_status"] == "applied" and row["source"] == "underspend" else []}
                 for row in preview["rows"]],
    }


@router.get("/funding/preview")
def funding_preview(month: str):
    month = _month(month)
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        return _preview(conn, month, settings.read_only)


@router.post("/funding/apply")
def apply_funding(body: ApplyFunding):
    month = _month(body.month)
    settings = get_settings()
    if settings.read_only:
        raise HTTPException(403, "goal funding is read-only")
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_goals.close_month(conn, month, expected_preview=body.fingerprint)
            # Read the saved rows in this transaction. Respond only after commit.
            result = _preview(conn, month, settings.read_only)
    except repo_goals.FundingBlocked as exc:
        raise HTTPException(409, str(exc)) from None
    except repo_goals.FundingPreviewChanged:
        raise HTTPException(409, "funding preview changed; review again") from None
    except repo_period_policy.PeriodLockedError:
        raise HTTPException(409, "month is closed") from None
    return result
