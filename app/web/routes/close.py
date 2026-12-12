"""Truthful month-close workspace backed by the immutable FN-147 policy.

The page deliberately keeps three concepts separate:

* live readiness signals and typed exceptions;
* the current lifecycle state (open, clean closed, exception closed, reopened);
* immutable snapshot history, where a reopened snapshot remains historical.

Acknowledging an exception only records that a person reviewed it.  It never
resolves the item or upgrades an exception close into a clean close.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Annotated
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...close import checklist, period_exceptions
from ...api.finance_schemas import HttpId
from ...config import get_settings
from ...db import (
    engine,
    repo_assertions,
    repo_budgets,
    repo_close,
    repo_close_inbox,
    repo_period_policy,
    repo_statement_expectations,
)
from ...reconcile import adjust, assertions
from ...reporting.period_statements import (
    build_period_statement,
    period_statement_snapshot_payload,
)
from ..templating import templates
from .recon import adjustment_fields


def _require_writable_close(request: Request) -> None:
    if request.method not in {"GET", "HEAD", "OPTIONS"} and get_settings().read_only:
        raise HTTPException(403, "read_only")


router = APIRouter(dependencies=[Depends(_require_writable_close)])

_CLOSED_STATES = frozenset({"clean_closed", "closed_with_exceptions"})


def _today_month() -> str:
    return date.today().strftime("%Y-%m")


def _valid_month(raw: str | None) -> str | None:
    try:
        return repo_statement_expectations.normalize_month(raw or "")
    except ValueError:
        return None


def _month_choices(conn: sqlite3.Connection, selected: str | None) -> list[str]:
    current = _today_month()
    choices = {m for m in repo_budgets.reconciliation_months(conn) if m <= current}
    choices.update(
        month
        for month in repo_statement_expectations.reconciliation_months(conn)
        if month <= current
    )
    if selected and selected <= current:
        choices.add(selected)
    if not choices:
        choices.add(current)
    return sorted(choices, reverse=True)


def _json_mapping(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _statement_fallbacks(
    conn: sqlite3.Connection, month: str, exceptions: list[dict]
) -> dict[int, sqlite3.Row]:
    """Find evidence when Reconcile cannot render the saved line anchor.

    The decision queue uses statement month. Planning evidence also requires
    the posted line to be in that month's cards and its document to be linked.
    """
    line_ids = [
        item["affected_ids"]["statement_line_id"] for item in exceptions
        if "statement_line_id" in item["affected_ids"]
    ]
    if not line_ids:
        return {}
    rows = conn.execute(
        """SELECT line.id, COALESCE(exp.period_month, line.statement_period) AS statement_period,
                  exp.period_month AS linked_month, review.source_document_id AS review_doc,
                  CASE WHEN line.review_disposition='active' THEN doc.id END AS summary_doc
           FROM statement_lines line
           LEFT JOIN source_documents doc ON doc.id=line.source_document_id AND doc.kind='statement'
           LEFT JOIN statement_reviews review ON review.source_document_id=doc.id
           LEFT JOIN statement_expectation_documents link
             ON link.source_document_id=line.source_document_id AND link.status='active'
           LEFT JOIN account_statement_expectations exp ON exp.id=link.expectation_id
           WHERE line.id IN (SELECT value FROM json_each(?))
             AND (COALESCE(exp.period_month, line.statement_period, '')<>?
                  OR line.review_disposition<>'active' OR line.match_status<>'needs_review')""",
        (json.dumps(line_ids), month),
    )
    fallbacks = {row["id"]: row for row in rows}
    linked = {key for key, row in fallbacks.items() if row["linked_month"] == month}
    if linked:
        for line in repo_budgets.planning_statement_evidence_lines(conn, month):
            if line["line_id"] in linked:
                del fallbacks[line["line_id"]]
    return fallbacks


def _exception_actions(item: dict, *, locked: bool, prepared: bool) -> dict[str, str]:
    if locked:
        if not item.get("id"):
            return {}
        base = f"/close/exception/{item['id']}"
        if item["is_acknowledged"]:
            return {"withdraw": f"{base}/acknowledgement/{item['acknowledgement_id']}/withdraw"}
        return {"acknowledge": f"{base}/acknowledge"}
    if item["is_acknowledged"]:
        return {"withdraw": f"/close/preclose-acknowledgement/{item['acknowledgement_id']}/withdraw"}
    if prepared and item.get("exception_token"):
        return {"acknowledge": f"/close/preclose-exception/{item['exception_token']}/acknowledge"}
    return {}


def _statement_actions(row: dict) -> dict[str, str]:
    if not row["materialized"]:
        return {}
    if row["requirement_state"] == "waived":
        return {"restore": f"/close/statement/{row['id']}/restore"}
    if (row["requirement_state"] == "required" and row["lifecycle_state"] == "expected"
            and not row["document_count"]):
        return {"waive": f"/close/statement/{row['id']}/waive"}
    return {}


def _policy_href(account_id: int, month: str) -> str:
    return f"/manage/accounts/{account_id}/statement-policy?month={month}#policy-review"


def _evidence_link(item: dict, month: str, fallback: sqlite3.Row | None) -> tuple[str | None, str | None]:
    href = item.get("resolution_href") or None
    if fallback is None:
        if item["exception_type"] == "unresolved_line" and item["evidence"].get("match_status") == "unmatched":
            return href, "View statement row"
        return href, None
    if doc := fallback["review_doc"]:
        if not fallback["statement_period"]:
            return f"/review/statement/{doc}#statement-metadata-title", "Review statement metadata"
        return f"/review/statement/{doc}#statement-line-{fallback['id']}", "Review statement row"
    if fallback["summary_doc"] and fallback["statement_period"] == month:
        return f"/recon?month={month}#statement-doc-{fallback['summary_doc']}", "View statement summary"
    return None, None


def read_close(raw_month: str | None, *, exact: bool = False) -> dict:
    """Read one consistent workspace. Only the page may default its selection."""
    month = _valid_month(raw_month)
    if month and month > _today_month():
        month = None
    if exact and (month is None or month != raw_month):
        raise HTTPException(400, "Supply a non-future month in YYYY-MM format.")
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        months = _month_choices(conn, month)
        return _context(conn, month or months[0], months, read_only=settings.read_only)


def _context(conn: sqlite3.Connection, month: str, months: list[str], *, read_only: bool) -> dict:
    check = checklist.build_checklist(conn, month)
    state = repo_period_policy.current_state(conn, month)
    period = repo_close.get_period(conn, month)  # compatibility projection only
    locked = state in _CLOSED_STATES
    statement_matrix = repo_statement_expectations.period_matrix(conn, month)
    statement_setup_required = any(
        not bool(row["materialized"]) for row in statement_matrix
    )

    history = [
        {**dict(row), "snapshot": _json_mapping(row["snapshot_json"])}
        for row in repo_period_policy.list_snapshot_history(conn, month)
    ]
    current_snapshot = next(
        (row for row in history if bool(row["is_current"])),
        None,
    )
    latest_snapshot = history[0] if history else None
    inbox = repo_close_inbox.build_inbox(conn, month)

    exceptions: list[dict]
    locked_assertions = []
    if locked and current_snapshot is not None:
        for item in inbox:
            if item.source == "assertion":
                row = repo_assertions.get_assertion_by_account_date(conn, item.account_id, item.posted_on)
                balance = assertions.check_assertion(conn, row)
                locked_assertions.append((item, adjust.review_adjustment(conn, balance)))
        exceptions = repo_period_policy.list_current_exceptions(conn, month)
    elif locked:
        # A post-migration legacy writer cannot prove clean criteria.  Surface
        # the evidence gap rather than silently presenting an empty list.
        exceptions = [
            {
                "id": None,
                "exception_type": "evidence_gap",
                "subject_kind": "legacy_close",
                "subject_id": month,
                "reason": "No verified report for this older close",
                "resolution_href": f"/close?month={month}",
                "amount_cents": 0,
                "affected_ids": {"period_month": month},
                "evidence": {},
                "is_acknowledged": False,
            }
        ]
    else:
        exceptions = repo_period_policy.apply_preclose_acknowledgements(
            conn,
            month,
            period_exceptions.collect_period_exceptions(conn, month),
        )
    exception_count = len(exceptions)
    acknowledgement_count = sum(
        bool(item.get("is_acknowledged")) for item in exceptions
    )
    unacknowledged_exception_count = (
        exception_count - acknowledgement_count
    )
    snapshot_preview = (
        current_snapshot["snapshot"]
        if current_snapshot is not None
        else period_exceptions.build_close_snapshot(conn, month, exceptions)
    )
    snapshot_id = (
        int(current_snapshot["snapshot_id"])
        if current_snapshot is not None
        else None
    )
    statement_blockers = [row for row in statement_matrix if row["blocking"]]
    # Presentation only. Neither links nor offered forms change the evidence token.
    inbox_by_ident = {item.ident: item for item in inbox}
    fallbacks = _statement_fallbacks(conn, month, exceptions)
    policy_blockers = {}
    for item in exceptions:
        fallback = fallbacks.get(item["affected_ids"].get("statement_line_id"))
        item["missing_period"] = fallback is not None and not fallback["statement_period"]
        item["evidence_href"], item["evidence_label"] = _evidence_link(item, month, fallback)
        if item["exception_type"] == "unclassified_positive_flow" and item["subject_kind"] == "statement_line":
            # The live inbox follows the statement credit from intake to its
            # booked transaction. The saved resolution_href belongs to the token.
            credit = inbox_by_ident.get(f"positive-flow-{item['subject_id']}")
            if credit is not None:
                item["display_title"] = credit.title
                item["evidence_href"], item["evidence_label"] = credit.href, None
        if (item["exception_type"] == "missing_statement" and item["subject_kind"] == "account_period"
                and item["evidence"].get("requirement_state") == "unconfigured"):
            account_id = item["affected_ids"]["account_id"]
            policy_blockers[item["subject_id"]] = account_id
            item["evidence_href"] = _policy_href(account_id, month)
        item["allowed_actions"] = {} if read_only else _exception_actions(
            item, locked=locked, prepared=not statement_setup_required,
        )
    for row in statement_matrix:
        row["policy_href"] = _policy_href(row["account_id"], month)
        row["allowed_actions"] = {} if read_only or locked else _statement_actions(row)
    actions = {}
    if not read_only:
        if locked:
            actions["reopen"] = "/close/reopen"
        elif statement_setup_required:
            actions["prepare"] = "/close/prepare"
        elif not unacknowledged_exception_count and not check["has_blocking_bank_feed"]:
            actions["signoff"] = "/close/signoff"
    return {
        "active": "more",
        "brand": "finn",
        "selected_month": month,
        "months": months,
        "checklist": check,
        "period": period,
        "close_state": state,
        "locked": locked,
        "read_only": read_only,
        "allowed_actions": actions,
        "summary": snapshot_preview,
        "current_snapshot": current_snapshot,
        "current_snapshot_id": snapshot_id,
        "snapshot_reference_id": (
            int(latest_snapshot["snapshot_id"])
            if latest_snapshot is not None
            else None
        ),
        "snapshot_history": history,
        "snapshot_current": current_snapshot is not None,
        "policy_blockers": policy_blockers,
        "exceptions": exceptions,
        "exception_count": exception_count,
        "acknowledgement_count": acknowledgement_count,
        "unacknowledged_exception_count": unacknowledged_exception_count,
        "statement_setup_required": statement_setup_required,
        "operation_nonce": uuid4().hex,
        "audit": repo_close.list_audit(conn, month),
        "inbox": inbox,
        "inbox_count": len(inbox),
        "locked_assertions": locked_assertions,
        "statement_matrix": statement_matrix,
        "statement_blockers": statement_blockers,
        "statement_blocker_count": len(statement_blockers),
    }


def _required_form_text(
    value: str,
    *,
    field: str,
    maximum: int,
) -> str:
    text = value.strip()
    if not text:
        raise HTTPException(400, f"{field} is required")
    if len(text) > maximum:
        raise HTTPException(400, f"{field} exceeds {maximum} characters")
    return text


def _web_operation_key(raw: str, *, action: str, month: str) -> str:
    value = raw.strip() or f"close:web:{action}:{month}:{uuid4().hex}"
    if len(value) > 180:
        raise HTTPException(400, "operation key exceeds 180 characters")
    return value


@router.get("/close", response_class=HTMLResponse)
def close_page(request: Request, month: str | None = None, notice: str | None = None):
    ctx = read_close(month)
    # Inline notice from a POST-redirect-GET (e.g. a refused/failed reconciliation
    # adjustment); rendered as a warn banner, autoescaped by Jinja.
    ctx["notice"] = notice
    return templates.TemplateResponse(request, "close.html", ctx)


@router.post("/close/signoff")
def sign_off(
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    confirm_close: str | None = Form(None),
    operation_key: str = Form(""),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    if selected > _today_month():
        raise HTTPException(400, "month cannot be in the future")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    if confirm_close != "1":
        raise HTTPException(400, "close confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action="signoff",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if repo_period_policy.current_state(conn, selected) in _CLOSED_STATES:
                raise HTTPException(400, "month is already closed")
            if any(
                not bool(row["materialized"])
                for row in repo_statement_expectations.period_matrix(
                    conn,
                    selected,
                )
            ):
                raise HTTPException(
                    400,
                    "prepare the audited statement matrix before close review",
                )
            legacy_period = repo_close.get_period(conn, selected)
            legacy_from_state = (
                "open" if legacy_period is None else str(legacy_period["status"])
            )
            repo_statement_expectations.prepare_period(
                conn,
                month=selected,
                actor=actor,
                reason=reason,
            )
            exceptions = period_exceptions.collect_period_exceptions(conn, selected)
            exceptions = repo_period_policy.apply_preclose_acknowledgements(
                conn,
                selected,
                exceptions,
            )
            unacknowledged_count = sum(
                not bool(item.get("is_acknowledged")) for item in exceptions
            )
            if unacknowledged_count:
                raise HTTPException(
                    400,
                    "acknowledge every active exception before exception close",
                )
            snapshot = period_exceptions.build_close_snapshot(
                conn,
                selected,
                exceptions,
            )
            report = build_period_statement(
                conn,
                month=selected,
                home_currency=settings.home_currency,
            )
            close_state = (
                "clean_closed"
                if not exceptions
                else "closed_with_exceptions"
            )
            snapshot.update(
                period_statement_snapshot_payload(
                    report,
                    close_state=close_state,
                    exception_types=(
                        str(item["exception_type"]) for item in exceptions
                    ),
                )
            )
            close_snapshot = repo_period_policy.close_period(
                conn,
                selected,
                snapshot=snapshot,
                exceptions=exceptions,
                actor=actor,
                reason=reason,
                operation_key=operation_key,
            )

            # Keep the old append-only audit readable while the immutable
            # FN-147 event/snapshot tables remain the lifecycle authority.
            compatibility_period = repo_close.get_period(conn, selected)
            repo_close.record_audit(
                conn,
                month=selected,
                entity="period",
                entity_id=(
                    None
                    if compatibility_period is None
                    else int(compatibility_period["id"])
                ),
                field="status",
                old_value=legacy_from_state,
                new_value="closed",
                reason=reason,
            )
    except HTTPException:
        raise
    except repo_period_policy.PeriodTransitionError as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    return RedirectResponse(f"/close?{urlencode({'month': selected})}", status_code=303)


@router.post("/close/prepare")
def prepare_statement_matrix(
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    confirm_prepare: str | None = Form(None),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    if confirm_prepare != "1":
        raise HTTPException(400, "statement matrix confirmation is required")
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            repo_statement_expectations.prepare_period(
                conn,
                month=selected,
                actor=actor,
                reason=reason,
            )
    except (ValueError, repo_close.MonthLockedError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(
        f"/close?{urlencode({'month': selected})}", status_code=303
    )


@router.post("/close/assertion/adjust")
def adjust_locked_balance_assertion(
    account_id: Annotated[HttpId, Form()],
    review: dict = Depends(adjustment_fields(on_close=True)),
    month: str = Form(...),
    asof_date: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    confirm_adjustment: str | None = Form(None),
    operation_key: str = Form(""),
):
    """Reopen through an audited override before booking one balance adjustment."""
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    try:
        assertion_date = date.fromisoformat(asof_date.strip())
    except ValueError as exc:
        raise HTTPException(400, "invalid assertion date") from exc
    if review and (asof_date != assertion_date.isoformat() or selected != month):
        raise HTTPException(422, "send the reviewed month and date unchanged")
    if assertion_date.strftime("%Y-%m") != selected:
        raise HTTPException(
            400,
            "assertion date is outside the selected month",
        )
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    if confirm_adjustment != "1":
        raise HTTPException(400, "adjustment confirmation is required")
    operation_key = _required_form_text(
        operation_key,
        field="operation key",
        maximum=180,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if not repo_close.is_month_locked(conn, selected):
                raise HTTPException(
                    409,
                    "month is no longer closed; review live evidence before adjusting",
                )
            if repo_period_policy.get_state(conn, selected) is None:
                raise HTTPException(409, "reopen this older close before adjusting the balance")
            if not review:
                adjust.require_standalone_assertion(conn, account_id, assertion_date.isoformat())
            result = adjust.create_adjustment(
                conn,
                account_id=int(account_id),
                asof_date=assertion_date.isoformat(),
                override=True,
                **review,
                actor=actor,
                override_reason=reason,
                operation_key=operation_key,
            )
    except HTTPException:
        raise
    except (
        repo_period_policy.PeriodOperationConflict,
        repo_period_policy.PeriodTransitionError,
    ) as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except repo_close.MonthLockedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if result.status == "no_assertion":
        raise HTTPException(404, "no balance assertion for that account and date")
    if result.status == "tie":
        notice = "Balance already matches; no adjustment or override was needed."
    elif result.status == "exists":
        notice = (
            "The period was reopened with an audited override, but the "
            "reconciliation adjustment could not be booked. Review the live evidence."
        )
    else:
        notice = (
            "Period reopened with an audited override and reconciliation "
            "adjustment booked. The prior snapshot remains immutable and historical."
        )
    return RedirectResponse(
        f"/close?{urlencode({'month': selected, 'notice': notice})}",
        status_code=303,
    )


@router.post("/close/statement/{expectation_id}/waive")
def waive_statement(
    expectation_id: int,
    month: str = Form(...),
    actor: str = Form(...),
    reason: str = Form(...),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            row = repo_statement_expectations.expectation(conn, expectation_id)
            if row["period_month"] != selected:
                raise ValueError("statement expectation is outside the selected month")
            repo_statement_expectations.waive(
                conn,
                expectation_id,
                actor=actor,
                reason=reason,
            )
    except repo_close.MonthLockedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse(
        f"/close?{urlencode({'month': selected})}", status_code=303
    )


@router.post("/close/statement/{expectation_id}/restore")
def restore_statement_waiver(
    expectation_id: int,
    month: str = Form(...),
    actor: str = Form(...),
    reason: str = Form(...),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            row = repo_statement_expectations.expectation(conn, expectation_id)
            if row["period_month"] != selected:
                raise ValueError("statement expectation is outside the selected month")
            repo_statement_expectations.restore_waiver(
                conn,
                expectation_id,
                actor=actor,
                reason=reason,
            )
    except repo_close.MonthLockedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse(
        f"/close?{urlencode({'month': selected})}", status_code=303
    )


@router.post("/close/reopen")
def reopen(
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    evidence_note: str = Form(""),
    confirm_reopen: str | None = Form(None),
    operation_key: str = Form(""),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    if confirm_reopen != "1":
        raise HTTPException(400, "reopen confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action="reopen",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            state_row = repo_period_policy.get_state(conn, selected)
            period = repo_close.get_period(conn, selected)
            if state_row is None:
                # Compatibility for a legacy close created by an old caller
                # after migration.  It has no immutable snapshot to invalidate.
                if period is None or str(period["status"]) != "closed":
                    raise HTTPException(400, "month is not closed")
                repo_close.reopen(conn, selected, reason=reason)
            else:
                if str(state_row["state"]) not in _CLOSED_STATES:
                    raise HTTPException(400, "month is not closed")
                repo_period_policy.reopen_period(
                    conn,
                    selected,
                    actor=actor,
                    reason=reason,
                    operation_key=operation_key,
                    affected_ids={"period_month": selected},
                    evidence=(
                        {"operator_note": evidence_note.strip()}
                        if evidence_note.strip()
                        else None
                    ),
                )
                compatibility_period = repo_close.get_period(conn, selected)
                repo_close.record_audit(
                    conn,
                    month=selected,
                    entity="period",
                    entity_id=(
                        None
                        if compatibility_period is None
                        else int(compatibility_period["id"])
                    ),
                    field="status",
                    old_value=str(state_row["state"]),
                    new_value="reopened",
                    reason=reason,
                )
    except HTTPException:
        raise
    except repo_period_policy.PeriodTransitionError as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc

    return RedirectResponse(f"/close?{urlencode({'month': selected})}", status_code=303)


@router.post("/close/exception/{exception_id}/acknowledge")
def acknowledge_close_exception(
    exception_id: int,
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    evidence_note: str = Form(""),
    confirm_acknowledgement: str | None = Form(None),
    operation_key: str = Form(""),
):
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    evidence_note = _required_form_text(
        evidence_note,
        field="evidence note",
        maximum=500,
    )
    if confirm_acknowledgement != "1":
        raise HTTPException(400, "acknowledgement confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action=f"ack:{int(exception_id)}",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if repo_period_policy.current_state(conn, selected) != (
                "closed_with_exceptions"
            ):
                raise HTTPException(
                    409,
                    "exceptions can only be acknowledged on a locked exception close",
                )
            current = repo_period_policy.list_current_exceptions(conn, selected)
            item = next(
                (row for row in current if int(row["id"]) == int(exception_id)),
                None,
            )
            if item is None:
                raise HTTPException(
                    404,
                    "exception is not current for the selected month",
                )
            if bool(item.get("is_acknowledged")):
                raise HTTPException(409, "exception is already acknowledged")
            repo_period_policy.acknowledge_exception(
                conn,
                int(exception_id),
                actor=actor,
                reason=reason,
                operation_key=operation_key,
                evidence={"operator_note": evidence_note},
            )
    except HTTPException:
        raise
    except repo_period_policy.PeriodOperationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc

    query = urlencode(
        {
            "month": selected,
            "notice": (
                f"Exception #{int(exception_id)} acknowledged; "
                "it remains unresolved."
            ),
        }
    )
    return RedirectResponse(f"/close?{query}", status_code=303)


@router.post("/close/preclose-exception/{exception_token}/acknowledge")
def acknowledge_preclose_exception(
    exception_token: str,
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    evidence_note: str = Form(""),
    confirm_acknowledgement: str | None = Form(None),
    operation_key: str = Form(""),
):
    """Record durable review before an exception close is allowed."""
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    token = _required_form_text(
        exception_token,
        field="exception token",
        maximum=240,
    )
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    evidence_note = _required_form_text(
        evidence_note,
        field="evidence note",
        maximum=500,
    )
    if confirm_acknowledgement != "1":
        raise HTTPException(400, "acknowledgement confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action=f"preclose-ack:{token}",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if repo_period_policy.current_state(conn, selected) not in {
                "open",
                "reopened",
            }:
                raise HTTPException(
                    409,
                    "pre-close review is only available while the month is open",
                )
            current = repo_period_policy.apply_preclose_acknowledgements(
                conn,
                selected,
                period_exceptions.collect_period_exceptions(conn, selected),
            )
            item = next(
                (
                    row
                    for row in current
                    if str(row.get("exception_token")) == token
                ),
                None,
            )
            if item is None:
                raise HTTPException(
                    404,
                    "exception is no longer active for the selected month",
                )
            if bool(item.get("is_acknowledged")):
                raise HTTPException(409, "exception is already acknowledged")
            repo_period_policy.acknowledge_preclose_exception(
                conn,
                selected,
                item,
                actor=actor,
                reason=reason,
                operation_key=operation_key,
                evidence={"operator_note": evidence_note},
            )
    except HTTPException:
        raise
    except repo_period_policy.PeriodOperationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc

    query = urlencode(
        {
            "month": selected,
            "notice": (
                "Exception acknowledged for close review; "
                "it remains unresolved."
            ),
        }
    )
    return RedirectResponse(f"/close?{query}", status_code=303)


@router.post(
    "/close/preclose-acknowledgement/{acknowledgement_id}/withdraw"
)
def withdraw_preclose_exception_acknowledgement(
    acknowledgement_id: int,
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    evidence_note: str = Form(""),
    confirm_withdrawal: str | None = Form(None),
    operation_key: str = Form(""),
):
    """Append a reversal while keeping the prospective exception unresolved."""
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    evidence_note = _required_form_text(
        evidence_note,
        field="evidence note",
        maximum=500,
    )
    if confirm_withdrawal != "1":
        raise HTTPException(400, "withdrawal confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action=f"preclose-ack-withdrawal:{int(acknowledgement_id)}",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if repo_period_policy.current_state(conn, selected) not in {
                "open",
                "reopened",
            }:
                raise HTTPException(
                    409,
                    "pre-close review is only available while the month is open",
                )
            current = repo_period_policy.apply_preclose_acknowledgements(
                conn,
                selected,
                period_exceptions.collect_period_exceptions(conn, selected),
            )
            item = next(
                (
                    row
                    for row in current
                    if row.get("acknowledgement_id") is not None
                    and int(row["acknowledgement_id"])
                    == int(acknowledgement_id)
                ),
                None,
            )
            if item is None:
                raise HTTPException(
                    409,
                    "acknowledgement is no longer current for an active exception",
                )
            repo_period_policy.withdraw_preclose_acknowledgement(
                conn,
                int(acknowledgement_id),
                actor=actor,
                reason=reason,
                operation_key=operation_key,
                evidence={"operator_note": evidence_note},
            )
    except HTTPException:
        raise
    except (
        repo_period_policy.PeriodOperationConflict,
        repo_period_policy.PeriodTransitionError,
    ) as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc

    query = urlencode(
        {
            "month": selected,
            "notice": (
                "Pre-close acknowledgement withdrawn; "
                "the exception remains unresolved."
            ),
        }
    )
    return RedirectResponse(f"/close?{query}", status_code=303)


@router.post(
    "/close/exception/{exception_id}/acknowledgement/"
    "{acknowledgement_id}/withdraw"
)
def withdraw_close_exception_acknowledgement(
    exception_id: int,
    acknowledgement_id: int,
    month: str = Form(...),
    actor: str = Form(""),
    reason: str = Form(""),
    evidence_note: str = Form(""),
    confirm_withdrawal: str | None = Form(None),
    operation_key: str = Form(""),
):
    """Append a withdrawal for the current per-exception acknowledgement."""
    selected = _valid_month(month)
    if selected is None:
        raise HTTPException(400, "invalid month")
    actor = _required_form_text(actor, field="actor", maximum=160)
    reason = _required_form_text(reason, field="reason", maximum=500)
    evidence_note = _required_form_text(
        evidence_note,
        field="evidence note",
        maximum=500,
    )
    if confirm_withdrawal != "1":
        raise HTTPException(400, "withdrawal confirmation is required")
    operation_key = _web_operation_key(
        operation_key,
        action=f"ack-withdrawal:{int(acknowledgement_id)}",
        month=selected,
    )

    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            if repo_period_policy.current_state(conn, selected) != (
                "closed_with_exceptions"
            ):
                raise HTTPException(
                    409,
                    "acknowledgements can only be withdrawn on a locked "
                    "exception close",
                )
            current = repo_period_policy.list_current_exceptions(conn, selected)
            item = next(
                (row for row in current if int(row["id"]) == int(exception_id)),
                None,
            )
            if item is None:
                raise HTTPException(
                    404,
                    "exception is not current for the selected month",
                )
            current_acknowledgement_id = item.get("acknowledgement_id")
            if current_acknowledgement_id is None:
                raise HTTPException(409, "exception is not acknowledged")
            if int(current_acknowledgement_id) != int(acknowledgement_id):
                raise HTTPException(
                    409,
                    "acknowledgement is no longer current for this exception",
                )
            repo_period_policy.withdraw_acknowledgement(
                conn,
                int(acknowledgement_id),
                actor=actor,
                reason=reason,
                operation_key=operation_key,
                evidence={"operator_note": evidence_note},
            )
    except HTTPException:
        raise
    except (
        repo_period_policy.PeriodOperationConflict,
        repo_period_policy.PeriodTransitionError,
    ) as exc:
        raise HTTPException(409, str(exc)) from exc
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(400, str(exc)) from exc

    query = urlencode(
        {
            "month": selected,
            "notice": (
                f"Acknowledgement for exception #{int(exception_id)} withdrawn; "
                "the exception remains unresolved."
            ),
        }
    )
    return RedirectResponse(f"/close?{query}", status_code=303)
