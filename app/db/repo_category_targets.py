"""Planning-only one-month experiments. No budget, ledger, or close writes."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any
from datetime import date, timedelta

from . import repo_budgets, repo_period_policy as periods


class TargetUnavailable(ValueError):
    pass


def next_month() -> str:
    first = date.today().replace(day=1)
    return (first + timedelta(days=32)).strftime('%Y-%m')


def parse_amount(text: str) -> int:
    if not re.fullmatch(r'[0-9]{1,17}(?:\.[0-9]{1,2})?', text):
        raise ValueError('Enter a non-negative amount with at most two decimal places.')
    whole, _, fraction = text.partition('.')
    cents = int(whole) * 100 + int(fraction.ljust(2, '0'))
    if cents > 2**63 - 1:
        raise ValueError('That amount is too large.')
    return cents


def card_keys(conn: sqlite3.Connection, cards: list[dict], reviews: list[dict]) -> dict[int, str]:
    ids = [int(c['category_ids'][0]) for c in cards if c['reason_code'] == 'budget_overrun']
    ids.extend(r['category_id'] for r in reviews)
    if not ids:
        return {}
    return dict(conn.execute('SELECT category_id, identity FROM planning_categories '
                             'WHERE category_id IN (SELECT value FROM json_each(?))', (json.dumps(ids),)))


def list_targets(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("""SELECT t.category_key, t.target_month, t.amount_cents, t.currency, c.name, t.revision FROM category_targets t
        JOIN planning_categories p ON p.identity=t.category_key JOIN categories c ON c.id=p.category_id
        ORDER BY target_month DESC, c.name""").fetchall()


def _splits(conn: sqlite3.Connection, category_id: int, month: str) -> list[dict]:
    # The Nancy metric selects expense-classified transactions from v_split_detail.
    # Resolve the original split IDs (including repeated splits in one category).
    return [dict(row) for row in conn.execute("""SELECT s.id AS split_id, s.transaction_id, t.posted_on,
            -s.amount_cents AS net_cents, a.currency, t.description, t.flow_kind
        FROM transaction_splits s JOIN transactions t ON t.id=s.transaction_id
        JOIN accounts a ON a.id=t.account_id
        WHERE s.category_id=? AND s.transaction_id IN (
            SELECT transaction_id FROM v_split_detail WHERE category_id=? AND month=? AND category_kind='expense')
        ORDER BY t.posted_on, s.transaction_id, s.id""", (category_id, category_id, month))]


def _category(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute("""SELECT c.id, c.name, c.kind FROM categories c
        JOIN planning_categories p ON p.category_id=c.id WHERE p.identity=?""", (key,)).fetchone()
    if row is None or row['kind'] != 'expense':
        raise TargetUnavailable('This expense category is no longer available.')
    return row


def _plan(conn: sqlite3.Connection, key: str, month: str) -> sqlite3.Row | None:
    return conn.execute('SELECT * FROM category_targets WHERE category_key=? AND target_month=?',
                        (key, month)).fetchone()


def source_evidence(conn: sqlite3.Connection, key: str, source: str, currency: str) -> dict[str, Any]:
    cat = _category(conn, key)
    rows = repo_budgets.budget_overrun_rows(conn, source, include_reviews=True)
    card = next((c for c in rows if c['category_id'] == cat['id']), None)
    if not card:
        raise TargetUnavailable('There is no longer a budget overrun for this category and month.')
    splits = _splits(conn, cat['id'], source)
    comparable = repo_budgets.overrun_comparable(card, currency)
    return dict(key=key, category_id=cat['id'], name=cat['name'], source=source, currency=currency,
                source_budget=card['budget_cents'], source_actual=card['actual_cents'] if comparable else None, splits=splits,
                source_state=periods.current_state(conn, source))


def preview(conn: sqlite3.Connection, key: str, source: str, month: str, currency: str) -> dict[str, Any]:
    if month != next_month() or month <= source:
        raise TargetUnavailable('This is no longer an eligible upcoming month. Return to Insights.')
    try:
        periods.guard_months(conn, [month])
    except periods.PeriodLockedError:
        raise TargetUnavailable(f'{month} is closed. No target can be saved.') from None
    context = source_evidence(conn, key, source, currency)
    if context['source_actual'] is None:
        raise TargetUnavailable('Source spending is not all in the household currency.')
    budgets = dict(conn.execute('SELECT period_month, amount_cents FROM budgets WHERE category_id=? '
                                "AND period_month IN ('', ?)", (context['category_id'], month)))
    plan = _plan(conn, key, month)
    target_state = periods.get_state(conn, month)
    context.update(month=month, standing=budgets.get(''), monthly=budgets.get(month),
                   existing=plan['amount_cents'] if plan else None,
                   existing_currency=plan['currency'] if plan else None,
                   revision=plan['revision'] if plan else 0,
                   period_event=target_state['event_id'] if target_state else None)
    context['token'] = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    return context


def save(conn: sqlite3.Connection, key: str, source: str, month: str, currency: str,
         token: str, amount: str) -> int:
    # Caller owns BEGIN IMMEDIATE, from evidence revalidation through commit.
    cents = parse_amount(amount)
    previous = _plan(conn, key, month)
    if (previous and previous['source_month'] == source and previous['currency'] == currency
            and previous['reviewed_token'] == token and previous['amount_cents'] == cents):
        _category(conn, key)  # Still the same expense-category lifetime.
        return previous['revision']  # Receipt recovery, not permission to write.
    current = preview(conn, key, source, month, currency)
    if token != current['token']:
        raise TargetUnavailable('The comparison changed. Review the current figures before saving.')
    if next_month() != month:
        raise TargetUnavailable('The upcoming month changed. Return to Insights.')
    row = conn.execute("""INSERT INTO category_targets(category_key,source_month,target_month,currency,amount_cents,
            source_observed_cents,revision,reviewed_token) VALUES (?,?,?,?,?,?,1,?)
        ON CONFLICT(category_key,target_month) DO UPDATE SET source_month=excluded.source_month,
            currency=excluded.currency, amount_cents=excluded.amount_cents,
            source_observed_cents=excluded.source_observed_cents, revision=category_targets.revision+1,
            reviewed_token=excluded.reviewed_token RETURNING revision""",
        (key, source, month, currency, cents, current['source_actual'], token)).fetchone()
    return row['revision']


def result(conn: sqlite3.Connection, key: str, month: str) -> dict[str, Any]:
    plan = _plan(conn, key, month)
    if not plan:
        raise TargetUnavailable('This one-month target is no longer available.')
    cat = _category(conn, key)
    state = periods.current_state(conn, month)
    splits = _splits(conn, cat['id'], month)
    compatible = all(s['currency'] == plan['currency'] for s in splits)
    actual = sum(s['net_cents'] for s in splits) if splits and compatible else None
    return dict(plan=dict(plan), name=cat['name'], month=month, state=state, splits=splits,
                compatible=compatible, actual=actual,
                delta=None if actual is None else actual - plan['amount_cents'])
