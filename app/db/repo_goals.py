"""Deterministic goals, payoff math, and monthly close helpers.

Monthly close rows are history. Fresh closes snapshot the then-current plan;
corrective re-closes only recompute the available underspend/actual side for
existing applied underspend rows and keep stored ``planned_cents`` frozen. An
applied non-underspend row for a goal-month is treated as manual history and is
not rewritten by close. Completion is recomputed only for goals participating in
that close; users who want an under-target auto-funded goal to stay completed
should pause or cancel it.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import date
from typing import Any

from ..config import get_settings
from . import repo_period_policy, repo_statement_expectations, views

MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
PAYOFF_TOLERANCE_CENTS = 1


def _validate_month(month: str) -> str:
    if not MONTH_RE.match(month):
        raise ValueError("invalid month")
    year_text, month_text = month.split("-", 1)
    month_number = int(month_text)
    if month_number < 1 or month_number > 12:
        raise ValueError("invalid month")
    return f"{int(year_text):04d}-{month_number:02d}"


def _today_month() -> str:
    return date.today().strftime("%Y-%m")


def review_month(month: str) -> str:
    """Require an explicit, non-future month at the HTTP boundary."""
    if _validate_month(month) != month or month.startswith("0000-"):
        raise ValueError("invalid month")
    if month > _today_month():
        raise ValueError("month cannot be in the future")
    return month


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def add_months(month: str, months: int) -> str:
    """Return ``month`` shifted by ``months`` calendar months."""
    month = _validate_month(month)
    year, month_number = (int(part) for part in month.split("-", 1))
    absolute = year * 12 + (month_number - 1) + months
    new_year, zero_based_month = divmod(absolute, 12)
    return f"{new_year:04d}-{zero_based_month + 1:02d}"


def diff_months(start_month: str, end_month: str) -> int:
    """Return ``end_month - start_month`` in whole calendar months."""
    start_month = _validate_month(start_month)
    end_month = _validate_month(end_month)
    start_year, start_number = (int(part) for part in start_month.split("-", 1))
    end_year, end_number = (int(part) for part in end_month.split("-", 1))
    return (end_year - start_year) * 12 + (end_number - start_number)


def elapsed_months(start_month: str, as_of_month: str) -> int:
    """Inclusive months from start through as-of; zero when as-of is before start."""
    elapsed = diff_months(start_month, as_of_month) + 1
    return max(0, elapsed)


def planned_total_months(
    start_month: str,
    target_month: str | None,
    *,
    target_cents: int | None = None,
    monthly_contribution_cents: int | None = None,
) -> int:
    """Inclusive planned duration.

    When a goal has no explicit target month, infer the duration from the target
    and current monthly contribution. A zero monthly contribution cannot define a
    useful schedule, so the conservative fallback is one month.
    """
    _validate_month(start_month)
    if target_month:
        return max(1, elapsed_months(start_month, target_month))
    target = int(target_cents or 0)
    monthly = int(monthly_contribution_cents or 0)
    if target > 0 and monthly > 0:
        return max(1, _ceil_div(target, monthly))
    return 1


def payoff_status(
    *,
    target_cents: int,
    contributed_cents: int,
    monthly_contribution_cents: int,
    start_month: str,
    target_month: str | None,
    as_of_month: str,
    as_of_funded: bool = True,
) -> dict[str, Any]:
    """Return deterministic payoff progress and re-plan math for a goal."""
    target_cents = max(0, int(target_cents))
    contributed_cents = max(0, int(contributed_cents))
    monthly_contribution_cents = max(0, int(monthly_contribution_cents))
    as_of_month = _validate_month(as_of_month)
    start_month = _validate_month(start_month)
    if target_month:
        target_month = _validate_month(target_month)

    remaining_cents = max(0, target_cents - contributed_cents)
    total_months = planned_total_months(
        start_month,
        target_month,
        target_cents=target_cents,
        monthly_contribution_cents=monthly_contribution_cents,
    )
    raw_elapsed = elapsed_months(start_month, as_of_month)
    effective_elapsed = raw_elapsed if as_of_funded else max(0, raw_elapsed - 1)
    if effective_elapsed <= 0 or target_cents <= 0:
        expected_by_now_cents = 0
    else:
        expected_months = min(effective_elapsed, total_months)
        expected_by_now_cents = min(
            target_cents,
            math.ceil(target_cents * expected_months / total_months),
        )

    months_remaining = max(1, total_months - effective_elapsed)
    required_monthly_cents = _ceil_div(remaining_cents, months_remaining)
    ahead_behind_cents = contributed_cents - expected_by_now_cents

    if contributed_cents >= target_cents and target_cents > 0:
        state = "completed"
    elif contributed_cents < expected_by_now_cents - PAYOFF_TOLERANCE_CENTS:
        state = "behind"
    elif contributed_cents > expected_by_now_cents + PAYOFF_TOLERANCE_CENTS:
        state = "ahead"
    else:
        state = "on_track"

    if remaining_cents <= 0:
        projected_target_month = as_of_month
    elif monthly_contribution_cents <= 0:
        projected_target_month = None
    else:
        months_needed = _ceil_div(remaining_cents, monthly_contribution_cents)
        if raw_elapsed == 0:
            projected_target_month = add_months(add_months(start_month, -1), months_needed)
        elif as_of_funded:
            projected_target_month = add_months(as_of_month, months_needed)
        else:
            projected_target_month = add_months(as_of_month, months_needed - 1)

    return {
        "remaining_cents": remaining_cents,
        "expected_by_now_cents": expected_by_now_cents,
        "state": state,
        "required_monthly_cents": required_monthly_cents,
        "projected_target_month": projected_target_month,
        "months_remaining": months_remaining,
        "ahead_behind_cents": ahead_behind_cents,
        "elapsed_months": effective_elapsed,
        "planned_total_months": total_months,
    }


class GoalChanged(ValueError):
    """A reviewed goal or linked transaction no longer matches."""


def goal_definition(conn: sqlite3.Connection, goal_id: int) -> dict[str, Any]:
    row = conn.execute(
        """SELECT g.id, g.status, g.name, g.kind, g.target_cents, g.start_month, g.target_month,
                  g.monthly_contribution_cents, g.linked_transaction_id, life.incarnation linked_incarnation,
                  g.linked_category_id, g.auto_fund, g.priority, g.brand_owner, g.color, g.notes,
                  rev.revision AS goal_revision
           FROM goals g JOIN goal_revisions rev ON rev.goal_id=g.id
           LEFT JOIN activity_subject_incarnations life ON life.transaction_id=g.linked_transaction_id
           WHERE g.id=?""", (goal_id,),
    ).fetchone()
    if row is None:
        raise LookupError("goal not found")
    fields = dict(row)
    revision = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    fields.pop("goal_revision")
    fields["auto_fund"] = bool(fields["auto_fund"])
    return {"goal_id": fields.pop("id"), "status": fields.pop("status"), "revision": revision,
            "definition": fields}


def save_definition(conn: sqlite3.Connection, fields: dict[str, Any], *, goal_id: int | None = None,
                    revision: str | None = None) -> dict[str, Any]:
    """Save one validated definition under the write lock, without touching status or funding."""
    current_category = None
    if goal_id is not None:
        current = goal_definition(conn, goal_id)
        if revision is not None and current["revision"] != revision:
            raise GoalChanged("goal changed; review again")
        current_category = current["definition"]["linked_category_id"]
    fields = {**fields, "name": fields["name"].strip()}
    if not fields["name"]:
        raise ValueError("goal name is required")
    for month in (fields["start_month"], fields["target_month"]):
        if month is not None and (_validate_month(month) != month or month.startswith("0000-")):
            raise ValueError("invalid month")
    if fields["target_month"] and fields["target_month"] < fields["start_month"]:
        raise ValueError("target month must be on or after start month")
    if fields["linked_transaction_id"] is not None:
        linked = conn.execute(
            """SELECT life.incarnation FROM transactions t
               LEFT JOIN activity_subject_incarnations life ON life.transaction_id=t.id WHERE t.id=?""",
            (fields["linked_transaction_id"],),
        ).fetchone()
        if linked is None:
            raise ValueError("linked transaction not found")
        if not linked["incarnation"] or linked["incarnation"] != fields.get("linked_incarnation"):
            raise GoalChanged("linked transaction changed; review again")
    # An old form may omit the preference. Only an explicit blank clears it.
    category = fields.setdefault("linked_category_id", current_category)
    if category is not None and category != current_category and not conn.execute(
        "SELECT 1 FROM categories WHERE id=? AND kind='expense'", (category,),
    ).fetchone():
        raise ValueError("choose an expense category")
    if goal_id is None:
        cursor = conn.execute(
            """INSERT INTO goals(name, kind, target_cents, start_month, target_month,
                   monthly_contribution_cents, linked_transaction_id, linked_category_id,
                   auto_fund, priority, brand_owner, color, notes)
               VALUES (:name, :kind, :target_cents, :start_month, :target_month,
                   :monthly_contribution_cents, :linked_transaction_id, :linked_category_id,
                   :auto_fund, :priority, :brand_owner, :color, :notes)""", fields,
        )
        goal_id = cursor.lastrowid
        assert goal_id is not None
    else:
        conn.execute(
            """UPDATE goals SET name=:name, kind=:kind, target_cents=:target_cents,
                   start_month=:start_month, target_month=:target_month,
                   monthly_contribution_cents=:monthly_contribution_cents,
                   linked_transaction_id=:linked_transaction_id, linked_category_id=:linked_category_id,
                   auto_fund=:auto_fund, priority=:priority, brand_owner=:brand_owner, color=:color, notes=:notes
               WHERE id=:id""", {**fields, "id": goal_id},
        )
    return goal_definition(conn, goal_id)


def _goal_row(conn: sqlite3.Connection, goal_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
    if row is None:
        raise LookupError("goal not found")
    return row


def _contributed_through(conn: sqlite3.Connection, goal_id: int, as_of_month: str) -> int:
    as_of_month = _validate_month(as_of_month)
    row = conn.execute(
        """
        SELECT COALESCE(SUM(actual_cents), 0) AS contributed_cents
        FROM goal_ledger
        WHERE goal_id = ?
          AND status = 'applied'
          AND month <= ?
        """,
        (goal_id, as_of_month),
    ).fetchone()
    return int(row["contributed_cents"] or 0)


def _contributed_other(conn: sqlite3.Connection, goal_id: int, month: str) -> int:
    month = _validate_month(month)
    row = conn.execute(
        """
        SELECT COALESCE(SUM(actual_cents), 0) AS contributed_cents
        FROM goal_ledger
        WHERE goal_id = ?
          AND status = 'applied'
          AND month != ?
        """,
        (goal_id, month),
    ).fetchone()
    return int(row["contributed_cents"] or 0)


def _has_applied_row(conn: sqlite3.Connection, goal_id: int, month: str) -> bool:
    month = _validate_month(month)
    row = conn.execute(
        """
        SELECT 1
        FROM goal_ledger
        WHERE goal_id = ?
          AND month = ?
          AND status = 'applied'
        """,
        (goal_id, month),
    ).fetchone()
    return row is not None


def _payoff_for_goal(conn: sqlite3.Connection, goal: sqlite3.Row, as_of_month: str) -> dict[str, Any]:
    return payoff_status(
        target_cents=goal["target_cents"],
        contributed_cents=_contributed_through(conn, int(goal["id"]), as_of_month),
        monthly_contribution_cents=goal["monthly_contribution_cents"],
        start_month=goal["start_month"],
        target_month=goal["target_month"],
        as_of_month=as_of_month,
        as_of_funded=_has_applied_row(conn, int(goal["id"]), as_of_month),
    )


def _implied_target_month(goal: sqlite3.Row) -> str:
    total_months = planned_total_months(
        goal["start_month"],
        None,
        target_cents=goal["target_cents"],
        monthly_contribution_cents=goal["monthly_contribution_cents"],
    )
    return add_months(goal["start_month"], total_months - 1)


def catch_up(conn: sqlite3.Connection, goal_id: int, as_of_month: str) -> dict[str, Any]:
    """Raise/lower monthly contribution to hit the existing target month."""
    goal = _goal_row(conn, goal_id)
    status = _payoff_for_goal(conn, goal, as_of_month)
    if goal["status"] == "completed" or int(status["remaining_cents"]) <= 0:
        return status
    target_month = goal["target_month"]
    if target_month is None:
        target_month = _implied_target_month(goal)
        conn.execute("UPDATE goals SET target_month=? WHERE id=?", (target_month, goal_id))
        goal = _goal_row(conn, goal_id)
        status = _payoff_for_goal(conn, goal, as_of_month)
    conn.execute(
        "UPDATE goals SET monthly_contribution_cents=? WHERE id=?",
        (status["required_monthly_cents"], goal_id),
    )
    return status


def extend(conn: sqlite3.Connection, goal_id: int, as_of_month: str) -> dict[str, Any]:
    """Push the target month out to the projected completion month at current monthly pace."""
    goal = _goal_row(conn, goal_id)
    status = _payoff_for_goal(conn, goal, as_of_month)
    if int(status["remaining_cents"]) <= 0:
        status["target_month"] = goal["target_month"]
        return status
    projected = status["projected_target_month"]
    if not projected:
        raise ValueError("monthly contribution must be positive to extend")
    current_target = goal["target_month"]
    new_target = projected
    if current_target and projected <= current_target:
        new_target = current_target
    conn.execute("UPDATE goals SET target_month=? WHERE id=?", (new_target, goal_id))
    status["target_month"] = new_target
    return status


def _compact_note(note: dict[str, Any]) -> str:
    return json.dumps(note, separators=(",", ":"))


def _parse_note(raw: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"sources": []}
    sources = parsed.get("sources") if isinstance(parsed, dict) else None
    if not isinstance(sources, list) or not all(
        isinstance(s, dict) and type(s.get("category_id")) is int
        and isinstance(s.get("category_name"), str)
        and type(s.get("cents")) is int and s["cents"] > 0
        for s in sources
    ):
        return {"sources": []}
    return parsed


def _pool_buckets(
    conn: sqlite3.Connection, month: str, currency: str, applied_ids: set[int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # A zero-budget source with only review splits has no budget view row.
    # Check its currency without treating it as available underspend.
    rows = conn.execute(
        """WITH currencies AS (
             SELECT d.category_id, MIN(a.currency) AS first_currency, MAX(a.currency) AS last_currency
             FROM v_split_detail d JOIN transactions t ON t.id=d.transaction_id
             JOIN accounts a ON a.id=t.account_id
             WHERE d.month=:month AND d.category_kind IN ('expense','review') GROUP BY d.category_id
           )
           SELECT cat.id AS category_id, cat.name AS category_name,
                  COALESCE(b.remaining_cents, 0) AS remaining_cents,
                  c.first_currency, c.last_currency
           FROM categories cat
           LEFT JOIN v_budget_vs_actual b ON b.category_id=cat.id AND b.month=:month
           LEFT JOIN currencies c ON c.category_id=cat.id
           WHERE b.budget_cents > 0 OR cat.id IN (SELECT value FROM json_each(:applied_ids))
           ORDER BY remaining_cents DESC, cat.id""",
        {"month": month, "applied_ids": json.dumps(sorted(applied_ids))},
    )
    pool, excluded = [], []
    for row in rows:
        category = {"category_id": row["category_id"], "category_name": row["category_name"]}
        first = row["first_currency"]
        if first != row["last_currency"]:
            excluded.append({**category, "reason": "mixed_currency"})
        elif first is not None and not re.fullmatch("[A-Z]{3}", first):
            excluded.append({**category, "reason": "unknown_currency"})
        elif first is not None and first != currency:
            excluded.append({**category, "reason": "non_home_currency"})
        elif row["remaining_cents"] > 0:
            pool.append({**category, "remaining_cents": row["remaining_cents"]})
    return pool, excluded


def _reserve_sources(
    applied: list[dict[str, Any]], buckets: dict[int, dict[str, Any]], excluded_ids: set[int],
) -> str | None:
    """A retained allocation owns its original cents, not a substitute category."""
    for goal in applied:
        sources = goal["note_json"]["sources"]
        if sum(s["cents"] for s in sources) != goal["actual_cents"]:
            return f"{goal['name']}: applied sources are missing or do not match the recorded amount."
        for source in sources:
            category = source["category_id"]
            if category in excluded_ids:
                return f"{goal['name']} used an excluded category. Review the currency of {source['category_name']}."
            if not goal["participates"]:
                bucket = buckets.get(category)
                if bucket is None or bucket["remaining_cents"] < source["cents"]:
                    return f"{source['category_name']} no longer covers the amount reserved for {goal['name']}."
                bucket["remaining_cents"] -= source["cents"]
    return None


class FundingBlocked(ValueError):
    pass


class FundingPreviewChanged(ValueError):
    pass


def funding_preview(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    """Project the complete replacement amounts for the month, without writes."""
    month = _validate_month(month)
    rows = close_review_rows(conn, month, include_history=True)
    applied = [r for r in rows if r["ledger_status"] == "applied" and r["source"] == "underspend"]
    applied_ids = {s["category_id"] for r in applied for s in r["note_json"]["sources"]}
    currency = get_settings().home_currency
    if not re.fullmatch("[A-Z]{3}", currency):
        currency = ""
    pool, excluded = _pool_buckets(conn, month, currency, applied_ids) if currency else ([], [])
    buckets = [bucket.copy() for bucket in pool]
    bucket_by_category = {bucket["category_id"]: bucket for bucket in buckets}
    available = sum(bucket["remaining_cents"] for bucket in pool)
    reserved = sum(r["actual_cents"] for r in applied if not r["participates"])
    blocker = _reserve_sources(applied, bucket_by_category, {c["category_id"] for c in excluded})
    if not currency:
        blocker = "The household currency is unknown."
    elif not blocker and excluded and not pool:
        blocker = "No eligible underspend remains. Review the excluded currencies."
    distributable = remaining_pool = 0 if blocker else sum(b["remaining_cents"] for b in buckets)
    for goal in rows:
        goal["allocation"] = None
        goal["changes"] = False
        manual = goal["ledger_status"] == "applied" and goal["source"] != "underspend"
        if blocker or not goal["participates"] or manual:
            continue
        pool_before = remaining_pool
        planned_cents = goal["planned_cents"]
        remaining_to_target = max(0, goal["target_cents"] - goal["contributed_other"])
        alloc_cents = min(planned_cents, remaining_pool, remaining_to_target)
        alloc_remaining = alloc_cents
        sources: list[dict[str, Any]] = []

        def draw(bucket: dict[str, Any]) -> None:
            nonlocal alloc_remaining, remaining_pool
            if alloc_remaining <= 0 or bucket["remaining_cents"] <= 0:
                return
            take = min(int(bucket["remaining_cents"]), alloc_remaining)
            bucket["remaining_cents"] -= take
            alloc_remaining -= take
            remaining_pool -= take
            sources.append(
                {
                    "category_id": bucket["category_id"],
                    "category_name": bucket["category_name"],
                    "cents": take,
                }
            )

        linked_category_id = goal["linked_category_id"]
        if linked_category_id is not None:
            preferred = bucket_by_category.get(int(linked_category_id))
            if preferred is not None:
                draw(preferred)
        for bucket in buckets:
            draw(bucket)
            if alloc_remaining <= 0:
                break

        allocation = {
            "pool_before_cents": pool_before,
            "planned_cents": planned_cents,
            "alloc_cents": alloc_cents,
            "sources": sources,
        }
        goal["allocation"] = allocation
        goal["complete_after"] = goal["contributed_other"] + alloc_cents >= goal["target_cents"]
        goal["changes"] = (
            goal["ledger_status"] != "applied" or alloc_cents != goal["actual_cents"]
            or goal["note_json"] != allocation or (goal["status"] == "completed") != goal["complete_after"]
        )
    # These are caution signals, not alternative sources or a new close policy.
    review_needed = conn.execute(
        """SELECT EXISTS(SELECT 1 FROM v_expense_resolution_monthly_control
                         WHERE month=:month AND unresolved_split_count > 0)
               OR EXISTS(SELECT 1 FROM transactions t JOIN v_transaction_flow_status f
                         ON f.transaction_id=t.id WHERE f.semantic_status <> 'complete'
                         AND t.posted_on >= :start AND t.posted_on < date(:start, '+1 month'))""",
        {"month": month, "start": f"{month}-01"},
    ).fetchone()[0]
    preview = {
        "month": month, "pool": pool, "available_cents": available, "rows": rows,
        "home_currency": currency, "excluded_categories": excluded, "funding_blocker": blocker,
        "reserved_cents": reserved, "distributable_cents": distributable,
        "allocated_cents": distributable - remaining_pool,
        "changes": any(row.get("changes") for row in rows),
        "review_needed": bool(review_needed),
        "has_applied": any(row["ledger_status"] == "applied" for row in rows),
        "statement_blockers": len(repo_statement_expectations.signoff_blockers(conn, month)),
    }
    preview["fingerprint"] = hashlib.sha256(_compact_note(preview).encode()).hexdigest()
    return preview


def close_month(
    conn: sqlite3.Connection, month: str, *, expected_preview: str,
) -> list[dict[str, Any]]:
    """Recalculate under the caller's write lock before persisting any allocation."""
    repo_period_policy.guard_months(conn, [month])
    preview = funding_preview(conn, month)
    if expected_preview != preview["fingerprint"]:
        raise FundingPreviewChanged
    if preview["funding_blocker"]:
        raise FundingBlocked(preview["funding_blocker"])
    summaries = []
    for goal in preview["rows"]:
        allocation = goal["allocation"]
        if allocation is None:
            continue
        actual = allocation["alloc_cents"]
        if goal["changes"]:
            conn.execute(
                """INSERT INTO goal_ledger(goal_id, month, planned_cents, actual_cents, source, status, note)
                   VALUES (?, ?, ?, ?, 'underspend', 'applied', ?)
                   ON CONFLICT(goal_id, month) DO UPDATE SET
                     planned_cents=excluded.planned_cents, actual_cents=excluded.actual_cents,
                     source=excluded.source, status=excluded.status, note=excluded.note""",
                (goal["id"], month, goal["planned_cents"], actual, _compact_note(allocation)),
            )
            if goal["complete_after"]:
                conn.execute("UPDATE goals SET status='completed' WHERE id=?", (goal["id"],))
            elif goal["status"] == "completed":
                conn.execute("UPDATE goals SET status='active' WHERE id=?", (goal["id"],))
        summaries.append({
            "goal_id": goal["id"], "name": goal["name"], "planned_cents": goal["planned_cents"],
            "actual_cents": actual, "pool_before_cents": allocation["pool_before_cents"],
            "sources": allocation["sources"],
            "remaining_to_target_cents": max(0, goal["target_cents"] - goal["contributed_other"] - actual),
        })
    return summaries


def _progress_width(pct_complete: float) -> str:
    if pct_complete <= 0:
        return "0%"
    return f"{min(100.0, max(3.0, pct_complete)):.1f}%"


def _plan_forms(row: sqlite3.Row, month: str, payoff: dict[str, Any]) -> dict[str, dict[str, str]]:
    forms = {}
    if row['status'] == 'active':
        if payoff['state'] == 'behind':
            forms['catch-up'] = {'month': month}
            if payoff['projected_target_month'] is not None:
                forms['extend'] = {'month': month}
        forms['status'] = {'month': month, 'status': 'paused'}
    elif row['status'] == 'paused':
        forms['status'] = {'month': month, 'status': 'active'}
    # The stored revision distinguishes identical values after an intervening change.
    for action, fields in forms.items():
        reviewed = json.dumps([dict(row), payoff, action, fields], sort_keys=True)
        fields['plan_revision'] = hashlib.sha256(reviewed.encode()).hexdigest()
    return forms


def goal_progress_rows(conn: sqlite3.Connection, as_of_month: str | None = None, *,
                       include_forms: bool = False, goal_id: int | None = None) -> list[dict[str, Any]]:
    as_of_month = _validate_month(as_of_month or _today_month())
    rows = conn.execute(
        """
        SELECT
          gp.*,
          rev.revision AS goal_revision,
          g.auto_fund,
          g.priority,
          g.linked_transaction_id,
          life.incarnation AS linked_incarnation,
          g.linked_category_id,
          g.notes
        FROM v_goal_progress gp
        JOIN goals g ON g.id = gp.goal_id
        JOIN goal_revisions rev ON rev.goal_id=g.id
        LEFT JOIN activity_subject_incarnations life ON life.transaction_id=g.linked_transaction_id
        WHERE (? IS NULL OR gp.goal_id=?)
        ORDER BY
          CASE gp.status
            WHEN 'active' THEN 0
            WHEN 'paused' THEN 1
            WHEN 'completed' THEN 2
            ELSE 3
          END,
          g.priority ASC,
          gp.goal_id ASC
        """, (goal_id, goal_id),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item.pop('goal_revision')
        item["pct_width"] = _progress_width(float(item["pct_complete"] or 0))
        contributed_as_of = _contributed_through(conn, int(item["goal_id"]), as_of_month)
        item["payoff"] = payoff_status(
            target_cents=item["target_cents"],
            contributed_cents=contributed_as_of,
            monthly_contribution_cents=item["monthly_contribution_cents"],
            start_month=item["start_month"],
            target_month=item["target_month"],
            as_of_month=as_of_month,
            as_of_funded=_has_applied_row(conn, int(item["goal_id"]), as_of_month),
        )
        if include_forms:
            item['plan_forms'] = _plan_forms(row, as_of_month, item['payoff'])
        out.append(item)
    return out


def apply_plan_action(conn: sqlite3.Connection, goal_id: int, action: str, fields: dict[str, str]) -> None:
    """Compare the exact offered form inside the same write transaction as the change."""
    month = review_month(fields.get('month', ''))
    rows = goal_progress_rows(conn, month, include_forms=True, goal_id=goal_id)
    if not rows:
        raise LookupError('goal not found')
    if rows[0]['plan_forms'].get(action) != fields:
        raise GoalChanged('Goal or available action changed. Review the goal again.')
    if action == 'status':
        conn.execute('UPDATE goals SET status=? WHERE id=?', (fields['status'], goal_id))
    elif action == 'catch-up':
        catch_up(conn, goal_id, month)
    elif action == 'extend':
        extend(conn, goal_id, month)


def linked_transaction(conn: sqlite3.Connection, goal_id: int, transaction_id: int,
                       incarnation: str) -> dict[str, Any] | None:
    """Read only this goal's current edge and the original transaction lifetime."""
    row = conn.execute(
        """SELECT g.id goal_id, g.name goal_name, t.id, t.posted_on, t.description,
                  t.counterparty, t.notes, t.source, t.flow_kind, t.amount_cents,
                  a.name account_name, a.currency, f.semantic_status, f.semantic_reason
           FROM goals g JOIN transactions t ON t.id=g.linked_transaction_id
           JOIN activity_subject_incarnations life ON life.transaction_id=t.id
           JOIN accounts a ON a.id=t.account_id
           JOIN v_transaction_flow_status f ON f.transaction_id=t.id
           WHERE g.id=? AND t.id=? AND life.incarnation=?""",
        (goal_id, transaction_id, incarnation),
    ).fetchone()
    if row is None:
        return None
    txn = dict(row)
    txn["locked"] = repo_period_policy.is_month_locked(conn, txn["posted_on"][:7])
    txn["splits"] = [dict(split) for split in conn.execute(
        """SELECT s.id, s.category_id, c.name category_name, s.amount_cents
           FROM transaction_splits s JOIN categories c ON c.id=s.category_id
           WHERE s.transaction_id=? ORDER BY s.id""", (transaction_id,),
    )]
    views.attach_originals(conn, [txn])
    txn["bank_sources"] = [dict(source) for source in conn.execute(
        """SELECT edge.subject_id, edge.observation_id,
                  (s.observation_id<>edge.observation_id OR current.id IS NOT edge.binding_id) changed
           FROM v_bank_associations edge JOIN bank_subjects s ON s.id=edge.subject_id
           JOIN bank_bindings binding ON binding.id=edge.binding_id
           LEFT JOIN v_bank_bindings current ON current.bank_account_id=binding.bank_account_id
           WHERE edge.transaction_id=? ORDER BY edge.id""", (transaction_id,),
    )]
    return txn


def goal_form_options(conn: sqlite3.Connection, *, include_transaction_id: int | None = None,
                      include_category_id: int | None = None) -> dict[str, Any]:
    transactions = conn.execute(
        """WITH recent AS (SELECT id FROM transactions ORDER BY posted_on DESC, id DESC LIMIT 80)
           SELECT t.id, t.posted_on, t.description, t.counterparty, t.amount_cents, life.incarnation
           FROM transactions t LEFT JOIN activity_subject_incarnations life ON life.transaction_id=t.id
           WHERE t.id IN (SELECT id FROM recent UNION SELECT ?)
           ORDER BY t.posted_on DESC, t.id DESC""", (include_transaction_id,),
    ).fetchall()
    return {
        "categories": conn.execute(
            """
            SELECT id, name, color
            FROM categories
            WHERE kind = 'expense' OR id = ?
            ORDER BY name
            """, (include_category_id,),
        ).fetchall(),
        "transactions": transactions,
    }


def close_review_rows(conn: sqlite3.Connection, month: str, *, include_history: bool = False) -> list[dict[str, Any]]:
    month = _validate_month(month)
    rows = conn.execute(
        """
        SELECT
          g.*,
          rev.revision AS goal_revision,
          gl.planned_cents,
          gl.actual_cents,
          gl.note, gl.source,
          (g.auto_fund = 1 AND g.start_month <= :month AND
             (g.status = 'active' OR (gl.source = 'underspend' AND gl.status = 'applied'))) AS participates,
          gl.status AS ledger_status
        FROM goals g
        JOIN goal_revisions rev ON rev.goal_id=g.id
        LEFT JOIN goal_ledger gl
          ON gl.goal_id = g.id
         AND gl.month = :month
        WHERE participates OR (:include_history AND gl.status = 'applied')
        ORDER BY g.priority ASC, g.id ASC
        """,
        {"month": month, "include_history": include_history},
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["payoff"] = payoff_status(
            target_cents=row["target_cents"],
            contributed_cents=_contributed_through(conn, int(row["id"]), month),
            monthly_contribution_cents=row["monthly_contribution_cents"],
            start_month=row["start_month"],
            target_month=row["target_month"],
            as_of_month=month,
            as_of_funded=row["ledger_status"] == "applied",
        )
        item["note_json"] = _parse_note(row["note"])
        item["contributed_other"] = _contributed_other(conn, int(row["id"]), month)
        if row["ledger_status"] != "applied":
            remaining = max(0, int(row["target_cents"]) - item["contributed_other"])
            item["planned_cents"] = min(int(row["monthly_contribution_cents"]), remaining)
            item["actual_cents"] = 0
        out.append(item)
    return out
