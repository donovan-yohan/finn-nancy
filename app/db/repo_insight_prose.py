"""Cached LLM prose for monthly insight summaries."""
from __future__ import annotations

import sqlite3


def get(
    conn: sqlite3.Connection,
    period_month: str,
    scope: str = "household",
    kind: str = "monthly_summary",
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT *
        FROM insight_prose
        WHERE period_month = ?
          AND scope = ?
          AND kind = ?
        """,
        (period_month, scope, kind),
    ).fetchone()


def generation_state(conn: sqlite3.Connection, ctx: dict, *, read_only: bool) -> dict:
    """Evaluate the selected Insights snapshot and its queue on the same connection."""
    month = ctx["selected_month"]
    populated = any(ctx[k] for k in (
        "budget_rows", "has_cashflow", "planning_insight_cards", "subscription_watchlist",
        "recurring", "recurring_deltas", "trends", "top_merchants",
    ))
    comparable = ctx["budget_summary"]["actual_cents"] is not None
    # A regeneration may be pending while an earlier summary is still cached.
    # Only project queue metadata for this exact form. Never return payloads or worker errors.
    job = conn.execute(
        """SELECT id, status, COUNT(*) FILTER (WHERE status IN ('pending', 'running')) OVER () AS active
           FROM jobs WHERE type='monthly_insight' AND CASE WHEN json_valid(payload_json) THEN
             json_extract(payload_json, '$.period_month') = ?
             AND json_extract(payload_json, '$.scope') = 'household'
             AND json_extract(payload_json, '$.kind') = 'monthly_summary'
           END ORDER BY id DESC LIMIT 1""", (month,),
    ).fetchone()
    active = job["active"] if job else 0
    return {
        "populated": populated,
        "comparable": comparable,
        "latest_job": {"id": job["id"], "status": job["status"]} if job else None,
        "active_jobs": active,
        "can_generate": bool(month) and populated and comparable and not read_only and not active,
    }


def upsert(
    conn: sqlite3.Connection,
    *,
    period_month: str,
    scope: str,
    kind: str,
    body: str,
    model: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO insight_prose(period_month, scope, kind, body, model)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(period_month, scope, kind) DO UPDATE SET
          body = excluded.body,
          model = excluded.model,
          created_at = CURRENT_TIMESTAMP
        RETURNING id
        """,
        (period_month, scope, kind, body, model),
    )
    return int(cur.fetchone()["id"])
