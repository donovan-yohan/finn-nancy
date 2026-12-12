"""Reconciliation review UI: confirm/promote/ignore staged statement lines, resolve
account-less statement documents, and manage already-reconciled statement documents.

The apply-side mutators (confirm_match/promote_line/ignore_line/unreconcile_document) are
owned by a parallel builder at app.reconcile.apply; import is best-effort so this module
still loads (and its own logic stays testable) before that file lands.
"""
from __future__ import annotations

import sqlite3
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from rapidfuzz import fuzz

from ...accounting.contract import FlowKind, currency_review_reason
from ...accounting.flows import validate_flow_amount
from ...actions.category_state import state_digest
from ...api.finance import transaction_edit_pin
from ...api.finance_schemas import HttpId
from ...config import get_settings
from ...db import (
    engine,
    repo_actions,
    repo_budgets,
    repo_close,
    repo_documents,
    repo_jobs,
    repo_period_policy,
    repo_recon_coverage,
    repo_statement_expectations,
    repo_statement_reviews,
    repo_statements,
)
from ...ingest.normalize import norm_merchant
from ...reconcile import adjust, positive_flows
from ..match_review import MatchReviewRequired
from ..templating import templates

try:
    from ...reconcile import apply
except ImportError:  # pragma: no cover — see module docstring
    apply = None  # tests monkeypatch this attribute with a fake exposing the same functions


def _require_writable_reconciliation(request: Request) -> None:
    """Fence recon commands before write/queue admission; keep reads available."""
    if request.method not in {"GET", "HEAD", "OPTIONS"} and get_settings().read_only:
        raise HTTPException(403, "read_only")


router = APIRouter(dependencies=[Depends(_require_writable_reconciliation)])


def match_candidates(conn: sqlite3.Connection, line: sqlite3.Row) -> list[dict]:
    """Uncleared txns on the line's account with equal amount within -7/+1 days of posted_on."""
    rows = conn.execute(
        """SELECT t.*, a.name AS account_name, a.currency AS currency FROM transactions t
           JOIN accounts a ON a.id = t.account_id
           WHERE t.recon_status='uncleared' AND t.amount_cents=? AND t.account_id IS ?
             AND t.posted_on BETWEEN date(?, '-7 days') AND date(?, '+1 days')
           ORDER BY t.posted_on""",
        (line["amount_cents"], line["account_id"], line["posted_on"], line["posted_on"]),
    ).fetchall()
    out = []
    for t in rows:
        score = fuzz.token_set_ratio(line["norm_merchant"], norm_merchant(t["description"]))
        out.append({"txn": t, "score": round(score)})
    out.sort(key=lambda c: -c["score"])
    return out


def _confirmation_fields(
    conn: sqlite3.Connection, line: sqlite3.Row, month: str, txn: sqlite3.Row,
) -> dict | None:
    """Bind this line's decision to one ledger lifetime, revision and ordered splits."""
    splits = conn.execute(
        "SELECT * FROM transaction_splits WHERE transaction_id=? ORDER BY id", (txn["id"],)
    )
    try:
        ledger_pin = transaction_edit_pin(conn, txn, splits)
    except LookupError:
        return None  # No lifetime identity, no confirm action.
    fields = {"month": month, "expected_revision": line["review_revision"], "transaction_id": txn["id"]}
    pin = state_digest({"line_id": line["id"], **fields, "ledger_pin": ledger_pin})
    return {**fields, "candidate_pin": pin}


class DecisionScope:
    """Project the same eligible decisions into the page and keyed reads."""

    def __init__(self, conn: sqlite3.Connection, month: str):
        self.conn = conn
        self.month = month
        self.settings = get_settings()
        self.locks: dict[str, bool] = {}
        self.locked = bool(month) and self._locked(month)

    def _locked(self, month: str) -> bool:
        if month not in self.locks:
            try:
                self.locks[month] = repo_period_policy.is_month_locked(self.conn, month)
            except repo_period_policy.PeriodPolicyError:
                return True
        return self.locks[month]

    def writable(self, *months: str) -> bool:
        return not (self.settings.read_only or self.locked or any(map(self._locked, months)))

    def line_item(self, line: sqlite3.Row, account_currency: str | None) -> dict:
        writable = line_available(line, self.month) and self.writable(line["posted_on"][:7])
        bookable = writable and _bookable(line, account_currency)
        candidates = match_candidates(self.conn, line) if line["match_status"] == "needs_review" else []
        for candidate in candidates:
            txn = candidate["txn"]
            candidate["confirm_fields"] = (
                _confirmation_fields(self.conn, line, self.month, txn)
                if bookable and self.writable(txn["posted_on"][:7]) else None
            )
        return {
            "line": line, "candidates": candidates,
            "can_ignore": writable and line["amount_cents"] <= 0,
            "flow_kinds": _flow_choices(line["amount_cents"]) if bookable else [],
        }


def _flow_choices(amount: int) -> list[str]:
    choices = []
    for flow in ([FlowKind.UNKNOWN] if amount > 0 else FlowKind):
        try:
            choices.append(validate_flow_amount(flow, amount).value)
        except ValueError:
            continue
    return choices


def _bookable(line: sqlite3.Row, account_currency: str | None) -> bool:
    home = get_settings().home_currency
    return (not line["is_pending"] and line["account_id"] is not None
            and not currency_review_reason(line["currency"], home)
            and not currency_review_reason(account_currency, home))


def _unresolved_docs(
    conn: sqlite3.Connection, month: str
) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT DISTINCT sd.* FROM source_documents sd
           JOIN statement_lines sl ON sl.source_document_id = sd.id
           LEFT JOIN statement_expectation_documents link
             ON link.source_document_id=sd.id AND link.status='active'
           LEFT JOIN account_statement_expectations expectation
             ON expectation.id=link.expectation_id
           WHERE sd.kind='statement' AND sd.status='needs_review' AND sl.account_id IS NULL
             AND sl.review_disposition='active'
             AND COALESCE(expectation.period_month, sl.statement_period)=?
           ORDER BY sd.created_at DESC, sd.id DESC"""
        ,
        (month,),
    ).fetchall()


def _doc_summaries(conn: sqlite3.Connection, month: str) -> list[dict]:
    """Statement docs with line counts grouped by match_status."""
    rows = conn.execute(
        """SELECT sd.id, sd.original_name, sd.status, sl.match_status, COUNT(*) AS n
           FROM source_documents sd JOIN statement_lines sl ON sl.source_document_id = sd.id
           LEFT JOIN statement_expectation_documents link
             ON link.source_document_id=sd.id AND link.status='active'
           LEFT JOIN account_statement_expectations expectation
             ON expectation.id=link.expectation_id
           WHERE sd.kind='statement'
             AND sl.review_disposition='active'
             AND COALESCE(expectation.period_month, sl.statement_period)=?
           GROUP BY sd.id, sl.match_status
           ORDER BY sd.created_at DESC, sd.id DESC""",
        (month,),
    ).fetchall()
    docs: dict[int, dict] = {}
    for r in rows:
        entry = docs.setdefault(
            r["id"], {"id": r["id"], "original_name": r["original_name"], "status": r["status"], "counts": {}}
        )
        entry["counts"][r["match_status"]] = r["n"]
    return list(docs.values())


def _maybe_finalize_doc(conn: sqlite3.Connection, doc_id: int) -> None:
    """Flip a statement doc to 'matched' once its queue of needs_review lines empties."""
    remaining = conn.execute(
        """SELECT COUNT(*) FROM statement_lines
           WHERE source_document_id=? AND match_status='needs_review'
             AND review_disposition='active'""",
        (doc_id,),
    ).fetchone()[0]
    if remaining == 0:
        repo_documents.set_status(conn, doc_id, "matched")
    repo_statement_expectations.sync_document_reconciliation(
        conn,
        doc_id,
        actor="reconcile:operator",
        reason="reconciliation line disposition changed",
    )


def scoped_line(
    conn: sqlite3.Connection, line_id: int, month: str
) -> sqlite3.Row:
    row = conn.execute(
        """SELECT line.*, sd.original_name, account.currency AS account_currency,
                  sd.status AS document_status,
                  COALESCE(expectation.period_month, line.statement_period) AS period_month
           FROM statement_lines line
           JOIN source_documents sd ON sd.id=line.source_document_id
           LEFT JOIN accounts account ON account.id=line.account_id AND account.is_active=1
           LEFT JOIN statement_expectation_documents link
             ON link.source_document_id=line.source_document_id
            AND link.status='active'
           LEFT JOIN account_statement_expectations expectation
             ON expectation.id=link.expectation_id
           WHERE line.id=? AND line.review_disposition='active'""",
        (line_id,),
    ).fetchone()
    if row is None or row["period_month"] != month:
        raise HTTPException(404, "statement line not found")
    return row


def line_available(line: sqlite3.Row, month: str) -> bool:
    return (line["match_status"] == "needs_review" and line["matched_transaction_id"] is None
            and (not line["statement_period"] or line["statement_period"] == month))


# A legacy form without a revision can only address the initial revision, never
# whatever version happens to be current when the request arrives.
_INITIAL_REVISION = 1


def _decision_line(
    conn: sqlite3.Connection, line_id: int, month: str, expected_revision: int | None,
    *, booking: bool, transaction_id: int | None = None, candidate_pin: str | None = None,
) -> sqlite3.Row:
    line = scoped_line(conn, line_id, month)
    if not line_available(line, month) or line["review_revision"] != expected_revision:
        raise HTTPException(409, "statement line changed; review again")
    if booking and not _bookable(line, line["account_currency"]):
        raise HTTPException(409, "statement line is not available for booking")
    months = {month, line["posted_on"][:7]}

    if transaction_id is not None:
        def review_line(status: int, detail: str) -> MatchReviewRequired:
            return MatchReviewRequired(
                status, detail, href=f"/recon?month={month}#line-{line_id}", label="Review statement line",
                message="The selected purchase changed or is no longer available. No match was made.",
            )

        candidate = next((c["txn"] for c in match_candidates(conn, line)
                          if c["txn"]["id"] == transaction_id), None)
        if candidate is None:
            raise review_line(400, "transaction is not a current candidate")
        current = _confirmation_fields(conn, line, month, candidate)
        if current is None or current["candidate_pin"] != candidate_pin:
            raise review_line(409, "Match candidate changed. Reload Reconcile and review again.")
        months.add(candidate["posted_on"][:7])
    _guard_months(conn, months)
    return line


def _guard_months(conn: sqlite3.Connection, months: set[str] | list[str]) -> None:
    try:
        repo_period_policy.guard_months(conn, months)
    except repo_period_policy.PeriodPolicyError as exc:
        raise HTTPException(409, "period unavailable for reconciliation") from exc


def document_scope(conn: sqlite3.Connection, doc_id: int) -> dict:
    """Month selects a document, never a subset of the lines a command affects."""
    rows = conn.execute('''
        SELECT line.id, line.account_id, line.statement_period, line.match_status, line.matched_transaction_id,
               COALESCE(expectation.period_month, line.statement_period) AS month,
               substr(line.posted_on,1,7) AS posting, substr(t.posted_on,1,7) AS ledger
        FROM statement_lines line
        LEFT JOIN statement_expectation_documents link
          ON link.source_document_id=line.source_document_id AND link.status='active'
        LEFT JOIN account_statement_expectations expectation ON expectation.id=link.expectation_id
        LEFT JOIN transactions t ON t.id=line.matched_transaction_id
        WHERE line.source_document_id=? AND line.review_disposition='active'
        ORDER BY line.posted_on, line.id''', (doc_id,)).fetchall()
    months = {r['month'] for r in rows}
    postings = {r['posting'] for r in rows} | {r['ledger'] for r in rows if r['ledger']}
    declared = {r['statement_period'][:7] for r in rows if r['statement_period']}
    return {"rows": rows, "months": sorted(months), "posting_months": sorted(postings),
            "affected_months": sorted(months | postings | declared)}


def _assignment_review(
    conn: sqlite3.Connection, doc_id: int, rows: list[sqlite3.Row],
) -> sqlite3.Row | None:
    """Reconcile can fill a missing account, never replace an existing one."""
    if not rows or any(row["account_id"] is not None or row["match_status"] != "unmatched"
                       or row["matched_transaction_id"] is not None for row in rows):
        return None
    return conn.execute(
        """SELECT r.id, r.revision, p.page_number FROM statement_reviews r
           JOIN source_documents d ON d.id=r.source_document_id
           JOIN statement_review_pages p ON p.statement_review_id=r.id
           WHERE r.source_document_id=? AND r.account_id IS NULL
             AND d.kind='statement' AND d.status='needs_review'
           ORDER BY p.page_number LIMIT 1""", (doc_id,),
    ).fetchone()


def _require_doc(conn: sqlite3.Connection, doc_id: int, month: str) -> dict:
    if repo_documents.get_document(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    scope = document_scope(conn, doc_id)
    if month not in scope["months"]:
        raise HTTPException(404, "document not found for selected month")
    _guard_months(conn, scope["affected_months"])
    return scope


def _selected_month(
    conn: sqlite3.Connection, raw_month: str | None
) -> tuple[str, list[str]]:
    try:
        selected = (
            repo_statement_expectations.normalize_month(raw_month)
            if raw_month
            else None
        )
    except ValueError:
        selected = None
    months = repo_statement_expectations.reconciliation_months(conn)
    if selected is not None and selected not in months:
        months.append(selected)
        months.sort(reverse=True)
    if selected is None:
        selected = months[0] if months else ""
    return selected, months


def _recon_redirect(month: str, notice: str = "") -> RedirectResponse:
    try:
        selected = repo_statement_expectations.normalize_month(month)
    except ValueError:
        return RedirectResponse("/recon", status_code=303)
    query = {"month": selected}
    if notice:
        query["notice"] = notice
    return RedirectResponse(f"/recon?{urlencode(query)}", status_code=303)


def _required_form_month(raw_month: str) -> str:
    try:
        return repo_statement_expectations.normalize_month(raw_month)
    except ValueError as exc:
        raise HTTPException(400, "month must be YYYY-MM") from exc


def _required_form_text(value: str, *, field: str, maximum: int) -> str:
    text = value.strip()
    if not text:
        raise HTTPException(400, f"{field} is required")
    if len(text) > maximum:
        raise HTTPException(400, f"{field} exceeds {maximum} characters")
    return text


def decision_context(view: DecisionScope) -> dict:
    """The same review inputs for the page and the keyed projection."""
    conn, month = view.conn, view.month
    accounts = conn.execute(
        "SELECT id, name, kind, currency FROM accounts WHERE is_active=1 ORDER BY name"
    ).fetchall()
    currencies = {row["id"]: row["currency"] for row in accounts}
    unresolved = [dict(doc) for doc in _unresolved_docs(conn, month)] if month else []
    for doc in unresolved:
        scope = document_scope(conn, doc["id"])
        doc["scope"] = scope
        review = _assignment_review(conn, doc["id"], scope["rows"])
        doc["assignment_revision"] = (
            review["revision"] if review and accounts and view.writable(*scope["affected_months"]) else None
        )
    return {
        "review_items": [view.line_item(line, currencies.get(line["account_id"]))
                         for line in repo_statements.review_queue(conn, month=month)] if month else [],
        "unresolved_docs": unresolved,
        "accounts": accounts,
        "doc_summaries": _doc_summaries(conn, month) if month else [],
        "positive_flow_reviews": positive_flows.list_positive_flow_reviews(
            conn, month, include_suppressed=True,
        ) if month else [],
        "positive_flow_intake": positive_flows.list_positive_flow_intake(conn, month) if month else [],
    }


@router.get("/recon", response_class=HTMLResponse)
def recon_review(
    request: Request,
    month: str | None = None,
    notice: str | None = None,
):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        selected_month, months = _selected_month(conn, month)
        decisions = decision_context(DecisionScope(conn, selected_month))
        balance_discrepancies = (
            adjust.scan_adjustment_reviews(conn, month=selected_month) if selected_month else []
        )
        review_items = decisions["review_items"]
        doc_summaries = decisions["doc_summaries"]
        coverage = repo_recon_coverage.coverage_dashboard(
            conn, month=selected_month or None
        )
        review_line_ids = {int(item["line"]["id"]) for item in review_items}
        scoped_document_ids = {
            int(row["source_document_id"])
            for row in conn.execute(
                """SELECT link.source_document_id
                   FROM statement_expectation_documents link
                   JOIN account_statement_expectations expectation
                     ON expectation.id=link.expectation_id
                   WHERE link.status='active'
                     AND expectation.period_month=?""",
                (selected_month,),
            ).fetchall()
        } if selected_month else set()
        planning_evidence_lines = [
            line
            for line in repo_budgets.planning_statement_evidence_lines(conn, selected_month)
            if int(line["line_id"]) not in review_line_ids
            and int(line["source_document_id"]) in scoped_document_ids
        ] if selected_month else []
        active_proposal_count = len(repo_actions.list_proposals(conn))
    return templates.TemplateResponse(
        request,
        "recon_review.html",
        {
            **decisions,
            "balance_discrepancies": balance_discrepancies,
            "balance_reasons": {
                "unproven_credit_sign": "Check whether this card balance is an amount owed or a credit.",
                "statement_evidence_changed": "The current statement no longer supports this balance.",
                "adjustment_conflict": "The adjustment no longer matches its account, date or split.",
                "reopen_required": "Reopen the month before adjusting this balance.",
                "inactive_account": "This account is inactive.",
                "ambiguous_currency": "Check the account currency.",
                "unsupported_currency": "Adjustments require the home currency.",
            },
            "unmatched_count": sum(doc["counts"].get("unmatched", 0) for doc in doc_summaries),
            "coverage": coverage,
            "months": months,
            "selected_month": selected_month,
            "planning_evidence_lines": planning_evidence_lines,
            "active_proposal_count": active_proposal_count,
            "notice": notice,
            "active": "more",
            "brand": "finn",
        },
    )


async def _unique_confirmation(request: Request) -> None:
    form = await request.form()
    allowed = {"month", "expected_revision", "transaction_id", "candidate_pin"}
    if request.query_params or len(form.multi_items()) != len(form) or set(form) - allowed:
        raise HTTPException(422, "unexpected or repeated confirmation fields")


@router.post("/recon/line/{line_id}/confirm", dependencies=[Depends(_unique_confirmation)])
def confirm_line(
    line_id: HttpId,
    transaction_id: Annotated[HttpId, Form()],
    expected_revision: Annotated[HttpId | None, Form()] = None,
    candidate_pin: str | None = Form(None),
    month: str = Form(...),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        line = _decision_line(conn, line_id, selected_month, expected_revision,
                              booking=True, transaction_id=transaction_id, candidate_pin=candidate_pin)
        try:
            apply.confirm_match(conn, line_id, transaction_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _maybe_finalize_doc(conn, line["source_document_id"])
    return _recon_redirect(selected_month)


@router.post("/recon/line/{line_id}/promote")
def promote_line_route(
    line_id: int,
    flow_kind: str = Form(FlowKind.UNKNOWN.value),
    expected_revision: int = Form(_INITIAL_REVISION),
    month: str = Form(...),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        line = _decision_line(conn, line_id, selected_month, expected_revision, booking=True)
        try:
            if (
                int(line["amount_cents"]) > 0
                and flow_kind != FlowKind.UNKNOWN.value
            ):
                raise ValueError(
                    "positive statement credits must be created as unknown, "
                    "then classified in Money in to explain"
                )
            repo_statements.set_flow_kind(conn, line_id, flow_kind)
            apply.promote_line(conn, line_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _maybe_finalize_doc(conn, line["source_document_id"])
    return _recon_redirect(selected_month)


@router.post("/recon/line/{line_id}/ignore")
def ignore_line_route(
    line_id: int, month: str = Form(...), expected_revision: int = Form(_INITIAL_REVISION),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        line = _decision_line(conn, line_id, selected_month, expected_revision, booking=False)
        if int(line["amount_cents"]) > 0:
            raise HTTPException(
                400,
                "positive statement credits cannot be ignored; create the "
                "transaction and explain its flow",
            )
        apply.ignore_line(conn, line_id)
        _maybe_finalize_doc(conn, line["source_document_id"])
    return _recon_redirect(selected_month)


def _positive_flow_failure(month: str, exc: ValueError) -> RedirectResponse:
    return _recon_redirect(month, f"No changes made: {exc}")


@router.post("/recon/positive/line/{line_id}/recover")
def recover_positive_flow_line(
    line_id: int,
    month: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator moved positive row into flow review"),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.recover_positive_line(
                conn,
                statement_line_id=line_id,
                month=selected_month,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/positive/{subject_transaction_id}/reject")
def reject_positive_flow_proposal(
    subject_transaction_id: int,
    month: str = Form(...),
    proposal_key: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator rejected this proposed match"),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.reject_proposal(
                conn,
                subject_transaction_id=subject_transaction_id,
                month=selected_month,
                proposal_key=proposal_key,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/positive/{subject_transaction_id}/restore")
def restore_positive_flow_proposal(
    subject_transaction_id: int,
    month: str = Form(...),
    proposal_key: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator restored this proposed match"),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.restore_proposal(
                conn,
                subject_transaction_id=subject_transaction_id,
                month=selected_month,
                proposal_key=proposal_key,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/positive/{subject_transaction_id}/accept-classification")
def accept_positive_flow_classification(
    subject_transaction_id: int,
    month: str = Form(...),
    flow_kind: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator confirmed positive-flow classification"),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.accept_classification(
                conn,
                subject_transaction_id=subject_transaction_id,
                month=selected_month,
                flow_kind=flow_kind,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/positive/{subject_transaction_id}/accept-pair")
def accept_positive_flow_pair(
    subject_transaction_id: int,
    month: str = Form(...),
    proposal_key: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator confirmed positive-flow pair"),
    selected_category_id: int | None = Form(None),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.accept_pair(
                conn,
                subject_transaction_id=subject_transaction_id,
                month=selected_month,
                proposal_key=proposal_key,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
                selected_category_id=selected_category_id,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/positive/acceptance/{accept_event_id}/undo")
def undo_positive_flow_acceptance(
    accept_event_id: int,
    month: str = Form(...),
    evidence_fingerprint: str = Form(...),
    operation_key: str = Form(...),
    reason: str = Form("operator undid positive-flow decision"),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            positive_flows.undo_acceptance(
                conn,
                accept_event_id=accept_event_id,
                month=selected_month,
                evidence_fingerprint=evidence_fingerprint,
                operation_key=operation_key,
                actor="reconcile:operator",
                reason=reason,
            )
    except ValueError as exc:
        return _positive_flow_failure(selected_month, exc)
    return _recon_redirect(selected_month)


@router.post("/recon/doc/{doc_id}/assign-account")
def assign_account(
    doc_id: int,
    account_id: int = Form(...),
    month: str = Form(...),
    expected_revision: int = Form(_INITIAL_REVISION),
):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        scope = _require_doc(conn, doc_id, selected_month)
        review = _assignment_review(conn, doc_id, scope["rows"])
        if review is None or not conn.execute(
            "SELECT 1 FROM accounts WHERE id=? AND is_active=1", (account_id,)
        ).fetchone():
            raise HTTPException(409, "statement or account unavailable; review again")
        try:
            repo_statement_reviews.update_metadata(
                conn,
                int(review["id"]),
                expected_revision=expected_revision,
                actor="reconcile:operator",
                reason="operator confirmed statement account identity",
                source_page=int(review["page_number"]),
                values={"account_id": account_id},
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(
        f"/review/statement/{doc_id}", status_code=303
    )


@router.post("/recon/doc/{doc_id}/unreconcile")
def unreconcile_doc(doc_id: int, month: str = Form(...)):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        _require_doc(conn, doc_id, selected_month)
        try:
            apply.unreconcile_document(conn, doc_id)
        except repo_close.MonthLockedError as exc:
            raise HTTPException(409, str(exc)) from exc
    return _recon_redirect(selected_month)


def _close_notice(month: str, notice: str) -> RedirectResponse:
    """POST-redirect-GET back to the Close Inbox carrying an inline notice for /close."""
    return RedirectResponse(
        f"/close?{urlencode({'month': month, 'notice': notice})}", status_code=303
    )


def adjustment_fields(*, on_close: bool):
    """Keep legacy forms intact, but never discard a submitted review or confirmation."""
    async def parse(request: Request, assertion_id: Annotated[HttpId | None, Form()] = None,
                    evidence_fingerprint: str | None = Form(None)) -> dict:
        form = await request.form()
        allowed = {"account_id", "asof_date", "assertion_id", "evidence_fingerprint", "confirm_adjustment"}
        if on_close:
            allowed.update({"month", "actor", "reason", "operation_key"})
        elif "override" in form:
            allowed.update({"override", "actor", "reason", "operation_key"})
        if request.query_params or len(form.multi_items()) != len(form) or set(form) - allowed:
            raise HTTPException(422, "unexpected or repeated adjustment fields")
        if not {"assertion_id", "evidence_fingerprint"}.intersection(form) and (
            on_close or form.get("override") == "1" or "confirm_adjustment" not in form
        ):
            return {}
        if not assertion_id or not evidence_fingerprint or "override" in form:
            raise HTTPException(422, "send the complete reviewed adjustment form without override")
        if form.get("confirm_adjustment") != "1":
            raise HTTPException(400, "adjustment confirmation is required")
        return {"expected_review": (assertion_id, evidence_fingerprint)}

    return parse


@router.post("/recon/assertion/adjust")
def adjust_assertion(
    account_id: Annotated[HttpId, Form()],
    review: dict = Depends(adjustment_fields(on_close=False)),
    asof_date: str = Form(...),
    override: str | None = Form(None),
    actor: str = Form(""),
    reason: str = Form(""),
    confirm_adjustment: str | None = Form(None),
    operation_key: str = Form(""),
):
    """FN-107: one-click forced reconciliation adjustment for a balance-assertion
    exception. Books (or re-books, when later drift reopened it) a tagged, reversible
    adjustment that zeroes the delta and audits it. A closed-month override requires an
    explicit actor, reason, confirmation, and stable operation key; the shared period
    policy then reopens the month and records the override before mutation. Returns to
    the Close Inbox on /close for its month; a lock refusal or a residual failure comes
    back as an inline notice instead of a raw 400 or a silent success redirect."""
    settings = get_settings()
    month = asof_date[:7]
    audited_override = override == "1"
    if audited_override:
        actor = _required_form_text(actor, field="actor", maximum=160)
        reason = _required_form_text(reason, field="reason", maximum=500)
        operation_key = _required_form_text(
            operation_key,
            field="operation key",
            maximum=180,
        )
        if confirm_adjustment != "1":
            raise HTTPException(400, "adjustment confirmation is required")
    with engine.write_tx(settings.db_path) as conn:
        try:
            if not review:
                adjust.require_standalone_assertion(conn, account_id, asof_date)
            result = adjust.create_adjustment(
                conn, account_id=account_id, asof_date=asof_date,
                override=audited_override,
                **review,
                actor=actor,
                override_reason=reason,
                operation_key=operation_key,
            )
        except repo_close.MonthLockedError as exc:
            if repo_period_policy.get_state(conn, exc.month) is None:
                return _close_notice(
                    month, f"{exc.month} is closed. Please reopen it before adjusting the balance."
                )
            return _close_notice(
                month,
                f"{exc.month} is closed — use the audited override on Close to adjust.",
            )
        except (
            repo_period_policy.PeriodOperationConflict,
            repo_period_policy.PeriodTransitionError,
        ) as exc:
            raise HTTPException(409, str(exc)) from exc
        except repo_period_policy.PeriodPolicyError as exc:
            raise HTTPException(400, str(exc)) from exc
    if result.status == "no_assertion":
        raise HTTPException(404, "no balance assertion for that account and date")
    if result.status == "exists":
        # The adjustment could not be (re)booked, so the exception is still open. Surface
        # it rather than 303'ing as though it succeeded.
        return _close_notice(
            month,
            "Could not book the reconciliation adjustment — the exception is still open. "
            "Please try again.",
        )
    return RedirectResponse(f"/close?month={month}", status_code=303)


@router.post("/recon/doc/{doc_id}/rerun")
def rerun_doc(doc_id: int, month: str = Form(...)):
    selected_month = _required_form_month(month)
    settings = get_settings()
    with engine.write_tx(settings.db_path) as conn:
        _require_doc(conn, doc_id, selected_month)
        repo_jobs.enqueue(conn, "reconcile_document", {"source_document_id": doc_id},
                          source_document_id=doc_id)
    return _recon_redirect(selected_month)
