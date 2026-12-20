"""Monthly source evidence on the caller's read snapshot, separate from row decisions."""
from datetime import UTC, datetime
from sqlite3 import Connection, Row

from ..banking.service import CONSENT_VERSION
from ..db import repo_statement_expectations
from ..db.repo_activity import month_bounds


_STATEMENT_REASON = {
    "expected": "missing_statement",
    "received": "awaiting_review",
    "reviewed": "awaiting_reconciliation",
    "reconciled": "requirement_met",
}


def _statements(conn: Connection, month: str):
    for item in repo_statement_expectations.period_matrix(conn, month):
        if item["requirement_state"] != "required":
            continue
        documents = [dict(row) for row in conn.execute("""
            SELECT d.source_document_id, r.id AS review_id, r.review_state,
                   r.period_start_on, r.period_end_on
            FROM statement_expectation_documents d
            LEFT JOIN statement_reviews r ON r.source_document_id=d.source_document_id
            WHERE d.expectation_id=? AND d.status='active' ORDER BY d.source_document_id
        """, (item["id"],))]
        last_success = conn.execute("""
            SELECT strftime('%Y-%m-%dT%H:%M:%SZ', created_at)
            FROM statement_expectation_audit WHERE expectation_id=?
            AND event_kind='lifecycle_transition' AND new_lifecycle_state='reconciled'
            ORDER BY id DESC LIMIT 1
        """, (item["id"],)).fetchone()
        state = item["lifecycle_state"]
        yield {
            "source": "statement", "account_id": item["account_id"], "connection_id": None,
            "expectation_id": item["id"], "policy_id": item["policy_id"],
            "materialized": item["materialized"], "requirement_state": item["requirement_state"],
            "lifecycle_state": state, "status": state, "reason": _STATEMENT_REASON[state],
            "complete": not item["blocking"], "included": True, "action_href": None,
            "source_document_ids": [doc["source_document_id"] for doc in documents],
            "documents": documents, "document_count": len(documents),
            "last_success_at": last_success[0] if last_success else None,
        }


_FAILURE_REASONS = {
    "invalid_provider_transaction": "invalid_transaction",
    "removed_transaction_unknown": "unknown_removal",
    "unknown_provider_account_sync_accounts_first": "unknown_account",
}


def _bank_status(row: Row, failure: str | None, stale: bool, spans: bool) -> tuple[str, str, str | None]:
    if row["state"] not in ("active", "needs_repair"):
        return "access_interrupted", row["state"], None
    if not row["member_active"] or row["name_required"]:
        return "access_interrupted", "member_unavailable", None
    if not row["consented"]:
        return "access_interrupted", "consent_required", None
    if row["state"] == "needs_repair":
        needs_access = row["role"] == "primary" and (not spans or stale or failure is not None)
        href = f"/connections#auto-sync-{row['connection_id']}-state" if needs_access else None
        return "access_interrupted", "needs_repair", href
    if row["bank_account_id"] is None:
        return "discovery_pending", "accounts_not_loaded", None
    if row["binding_id"] is None:
        if row["closed_history"]:
            return "mapping_needed", "closed_history", None
        href = f"/connections#account-{row['connection_id']}-{row['bank_account_id']}-ledger"
        return "mapping_needed", "unmapped_account", href if row["posted_count"] else None
    if row["outcome"] == "repair":
        return "awaiting_sync", "repair_pending_sync", None
    if row["outcome"] == "not_ready":
        return "not_ready", "history_pending", None
    if row["outcome"] == "failed" or failure:
        return "sync_failed", failure or "window_failed", None
    if not row["last_success_at"]:
        return "never_synced", "no_committed_window", None
    if stale:
        return "stale", "staging_outdated", None
    if not spans:
        return "insufficient_history", "observed_range_short", None
    return "current", "observed_range", None


def _banks(conn: Connection, start: str, end: str, now: int):
    today = datetime.fromtimestamp(now, UTC).date().isoformat()
    through = min(end, today)
    # A finished month needs a subsequent window. For live staging use one day,
    # not the saved schedule, which says nothing about actual dispatch.
    cutoff = int(datetime.fromisoformat(end + "T23:59:59Z").timestamp()) if end < today else now - 86400
    rows = conn.execute("""
        WITH history AS (
            SELECT s.connection_id, o.provider_account_id, min(o.posted_on) AS first_on,
                   max(o.posted_on) AS last_on, sum(o.posted_on BETWEEN :start AND :through) AS posted_count
            FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id AND o.connection_id=s.connection_id
            WHERE o.kind!='removed' AND o.pending=0 AND o.posted_on<=:today AND date(o.posted_on,'+0 days')=o.posted_on
            GROUP BY s.connection_id, o.provider_account_id
        )
        SELECT c.id AS connection_id, c.state, c.generation, m.is_active AS member_active, m.name_required,
               (cs.granted AND cs.version=:version AND c.consent_version=:version) AS consented,
               ba.id AS bank_account_id, b.account_id, b.id AS binding_id, b.role,
               h.first_on, h.last_on, h.posted_count, w.generation AS staged_generation,
               CASE WHEN b.id IS NULL AND h.posted_count>0 THEN EXISTS (
                   SELECT 1 FROM bank_observations old JOIN v_period_policy_locked_months locked
                   ON locked.month=substr(old.posted_on,1,7)
                   WHERE old.connection_id=c.id AND old.provider_account_id=ba.provider_account_id
               ) END AS closed_history,
               strftime('%Y-%m-%dT%H:%M:%SZ',w.created_at) AS last_success_at,
               unixepoch(w.created_at) AS staged_at, t.outcome,
               strftime('%Y-%m-%dT%H:%M:%SZ',t.attempted_at,'unixepoch') AS attempted_at,
               strftime('%Y-%m-%dT%H:%M:%SZ',t.retry_at,'unixepoch') AS retry_at,
               f.id AS failure_id, f.generation AS failed_generation, f.reason AS failure_reason,
               date(f.posted_on) AS failure_on
        FROM bank_connections c JOIN household_members m ON m.id=c.member_id
        LEFT JOIN bank_consents cs ON cs.id=(SELECT max(id) FROM bank_consents WHERE member_id=c.member_id)
        LEFT JOIN bank_accounts ba ON ba.connection_id=c.id
        LEFT JOIN v_bank_bindings b ON b.bank_account_id=ba.id
        LEFT JOIN accounts a ON a.id=b.account_id
        LEFT JOIN history h ON h.connection_id=c.id AND h.provider_account_id=ba.provider_account_id
        LEFT JOIN bank_windows w ON w.id=(SELECT id FROM bank_windows WHERE connection_id=c.id
                                          ORDER BY generation DESC LIMIT 1)
        LEFT JOIN bank_sync_attempts t ON t.connection_id=c.id
        LEFT JOIN bank_intake_failures f ON f.id=(
            SELECT x.id FROM bank_intake_failures x WHERE x.connection_id=c.id
            AND (x.posted_on='' OR x.posted_on BETWEEN :start AND :end)
            AND (x.provider_account_id=ba.provider_account_id OR NOT EXISTS (
                SELECT 1 FROM bank_accounts known WHERE known.connection_id=c.id
                AND known.provider_account_id=x.provider_account_id)) ORDER BY x.id DESC LIMIT 1)
        WHERE (b.id IS NULL AND c.state!='removed') OR (b.included=1 AND a.is_active=1 AND a.kind!='investment')
        ORDER BY c.id, ba.id
    """, dict(start=start, end=end, today=today, through=through, version=CONSENT_VERSION))
    for row in rows:
        failed, staged = row["failed_generation"], row["staged_generation"]
        # Link repair also advances the connection generation. Only a committed window clears a rejection.
        restored = failed is not None and staged is not None and staged > failed
        failure = _FAILURE_REASONS.get(row["failure_reason"], "window_rejected") if failed is not None else None
        spans = bool(row["posted_count"] and row["first_on"] <= start and row["last_on"] >= through)
        stale = row["staged_at"] is not None and not cutoff < row["staged_at"] <= now
        status, reason, href = _bank_status(row, None if restored else failure, stale, spans)
        yield {
            "source": "bank", "account_id": row["account_id"], "connection_id": row["connection_id"],
            "bank_account_id": row["bank_account_id"], "binding_id": row["binding_id"], "role": row["role"],
            "connection_state": row["state"], "generation": row["generation"], "staged_generation": staged,
            "status": status, "reason": reason, "included": row["binding_id"] is not None,
            "complete": status == "current" and end < today, "action_href": href,
            "observed_from": row["first_on"], "observed_through": row["last_on"],
            "observed_span": spans, "staging_stale": stale,
            "last_success_at": row["last_success_at"], "attempted_at": row["attempted_at"],
            "attempt_outcome": row["outcome"], "failed_generation": failed,
            "retry_at": row["retry_at"], "failure_id": row["failure_id"], "failure_reason": failure,
            "failure_on": row["failure_on"], "restored": restored,
        }


def source_coverage(conn: Connection, month: str, *, now: int) -> list[dict]:
    """Return required statements and live bank sources on the caller's snapshot.

    Statement completion is per policy, not a calendar bridge. Bank completion
    describes the locally observed date span and post-period staging only. It
    certifies neither provider completeness nor any statement requirement.
    """
    start, end = month_bounds(month)
    scope = {"month": month, "start_on": start, "end_on": end}
    items = [*_statements(conn, month), *_banks(conn, start, end, now)]
    return [scope | item for item in items]
