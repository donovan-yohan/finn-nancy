"""Keyed Close inspection. Only the existing Close forms accept decisions."""
from fastapi import APIRouter, Depends, HTTPException, Request

from ..web.routes.close import read_close
from .auth import require_api_token
from .private_json import PrivateJSONRoute
from .reconciliation import assertion_evidence

router = APIRouter(prefix="/api/close", dependencies=[Depends(require_api_token)],
                   route_class=PrivateJSONRoute)

# A locked exception includes serialized columns and a live one can include
# free-text ledger notes. Neither belongs in the inspection response.
_AFFECTED = ("account_id", "period_month", "expectation_id", "statement_line_id",
             "transaction_id", "transaction_split_id", "category_id", "assertion_id",
             "asof_date", "source_document_id", "statement_review_id")
_EVIDENCE = ("requirement_state", "lifecycle_state", "document_count", "match_status",
             "match_method", "review_revision", "source_anchor_id", "match_score",
             "automation_authority", "semantic_status", "posted_on", "flow_kind",
             "review_status", "category_name", "resolution_status", "accepted_claim_count",
             "asserted_cents", "ledger_cents", "delta_cents", "statement_period",
             "period_end_on", "closing_balance_cents", "blocked_by")


def _exception(item: dict) -> dict:
    return {
        "exception_id": item.get("id"),
        "exception_token": item.get("exception_token"),
        "exception_type": item["exception_type"],
        "subject_kind": item["subject_kind"],
        "subject_id": item["subject_id"],
        "reason": item["reason"],
        "amount_cents": item["amount_cents"],
        "affected_ids": {k: item["affected_ids"][k] for k in _AFFECTED if k in item["affected_ids"]},
        "evidence": {k: item["evidence"][k] for k in _EVIDENCE if k in item["evidence"]},
        "evidence_href": item["evidence_href"],
        "missing_period": item["missing_period"],
        "is_acknowledged": item["is_acknowledged"],
        "acknowledgement_id": item.get("acknowledgement_id"),
        "acknowledgement_actor": item.get("acknowledgement_actor"),
        "acknowledgement_reason": item.get("acknowledgement_reason"),
        "acknowledged_at": item.get("acknowledged_at"),
        "allowed_actions": item["allowed_actions"],
    }


@router.get("/{month}")
def inspect_close(month: str, request: Request):
    """Inspect one closing month, with live checklist and current review actions."""
    if request.query_params:
        raise HTTPException(400, "Supply the closing month in the path only.")
    ctx = read_close(month, exact=True)
    locked_assertions = []
    for item, review in ctx["locked_assertions"]:
        row = assertion_evidence(review, read_only=ctx["read_only"], on_close=True)
        row["evidence_href"] = item.href
        row["allowed_actions"] = {name: action["path"] for name, action in row["actions"].items()}
        locked_assertions.append(row)
    return {
        "month": ctx["selected_month"],
        "close_state": ctx["close_state"],
        "locked": ctx["locked"],
        "read_only": ctx["read_only"],
        "current_snapshot_id": ctx["current_snapshot_id"],
        "snapshot_reference_id": ctx["snapshot_reference_id"],
        "allowed_actions": ctx["allowed_actions"],
        "statement_setup_required": ctx["statement_setup_required"],
        "statement_blocker_count": ctx["statement_blocker_count"],
        "statement_matrix": [{
            "expectation_id": row["id"],
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "policy_id": row["policy_id"],
            "materialized": row["materialized"],
            "requirement_state": row["requirement_state"],
            "lifecycle_state": row["lifecycle_state"],
            "document_count": row["document_count"],
            "line_count": row["line_count"],
            "unresolved_line_count": row["unresolved_line_count"],
            "blocking": row["blocking"],
            "allowed_actions": row["allowed_actions"],
        } for row in ctx["statement_matrix"]],
        "checklist": [{k: row[k] for k in ("key", "label", "count", "complete", "href")}
                      for row in ctx["checklist"]["rows"]],
        "exception_count": ctx["exception_count"],
        "acknowledgement_count": ctx["acknowledgement_count"],
        "unacknowledged_exception_count": ctx["unacknowledged_exception_count"],
        "exceptions": [_exception(item) for item in ctx["exceptions"]],
        "locked_assertions": locked_assertions,
    }
