"""Private, exact-month projection of the same snapshot as the Insights page."""
from fastapi import APIRouter, Depends, HTTPException

from ..config import get_settings
from ..db import engine, repo_budgets, repo_category_targets, repo_insight_prose, repo_period_statements
from .auth import require_api_token
from .budget_routes import required_budget_month
from .private_json import PrivateJSONRoute

router = APIRouter(prefix='/api', dependencies=[Depends(require_api_token)], route_class=PrivateJSONRoute)


def _pick(row, *names):
    return {name: row[name] for name in names}


def _series(row, currencies, *id_fields):
    result = _pick(row, 'merchant', 'account_id', 'account_name', 'category_names',
                   'previous_amount_cents', 'current_amount_cents')
    result['currency'] = currencies[row['account_id']]
    for field in id_fields:
        result[field] = row[field].split(',') if row[field] else []
    return result


def _cards(conn, ctx, keys, deltas, read_only):
    cards = ctx['planning_insight_cards']
    lines = {}
    if any(card['reason_code'] == 'unmatched_statement' for card in cards):
        lines = {str(row['line_id']): _pick(row, 'source_document_id', 'line_id', 'match_status', 'month')
                 for row in repo_budgets.planning_statement_evidence_lines(conn, ctx['selected_month'])}
    # Match recurring cards through ledger evidence, not a parsed merchant or opaque card key.
    by_transaction = {txn: delta for delta in deltas for txn in delta['current_transaction_ids']}
    result = []
    for card in cards:
        review = card['reason_code'] == 'unmatched_statement'
        item = _pick(card, 'card_key', 'reason_code', 'confidence_label', 'suggested_action',
                     'current_action', 'current_action_label', 'category_ids', 'transaction_ids',
                     'statement_line_ids')
        item['actions'] = [] if read_only or review else list(repo_budgets.PLANNING_CARD_ACTIONS)
        if review:
            item['statement_evidence'] = [lines[i] for i in card['statement_line_ids']]
        else:
            item.update(_pick(card, 'title', 'body', 'evidence_notes'), currency=ctx['currency'])
            if card['reason_code'] == 'budget_overrun':
                item['category_key'] = keys[int(card['category_ids'][0])]
            if card.get('current_transaction_ids'):
                delta = by_transaction[card['current_transaction_ids'][0]]
                item.update(_pick(delta, 'account_id', 'merchant', 'currency', 'previous_month'))
        result.append(item)
    return result


def _monthly_prose(conn, ctx, read_only):
    month = ctx['selected_month']
    state = repo_insight_prose.generation_state(conn, ctx, read_only=read_only)
    comparable = state['comparable']
    cached = repo_insight_prose.get(conn, month) if comparable else None
    return {
        'cache_status': 'blocked_currency' if not comparable else 'cached' if cached else 'empty',
        'cached_at': cached['created_at'] if cached else None,
        **_pick(state, 'latest_job', 'active_jobs', 'can_generate'),
    }


@router.get('/insights/summary')
def cached_summary(month: str = Depends(required_budget_month)):
    """Read the household text separately so normal Insights reads never include model output."""
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        ctx = repo_budgets.insights_context(conn, month)
        state = repo_insight_prose.generation_state(conn, ctx, read_only=settings.read_only)
        if not state['comparable']:
            raise HTTPException(409, 'Check currency before reading a monthly summary.')
        cached = repo_insight_prose.get(conn, month)
        if cached is None:
            raise HTTPException(404, 'No cached summary for this month.')
        return {'month': month, 'cached_at': cached['created_at'], 'body': cached['body']}


@router.get('/insights')
def insights(month: str = Depends(required_budget_month)):
    """Inspect one month without running inference or changing review state."""
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        ctx = repo_budgets.insights_context(conn, month)
        keys = repo_category_targets.card_keys(conn, ctx['planning_insight_cards'], ctx['currency_reviews'])
        currencies = {}
        if ctx['recurring_deltas'] or ctx['subscription_watchlist']:
            currencies = {a['id']: a['currency'] for a in repo_period_statements.accounts(conn)}
        deltas = [
            _series(r, currencies, 'previous_transaction_ids', 'current_transaction_ids',
                    'previous_statement_line_ids', 'current_statement_line_ids')
            | _pick(r, 'month', 'previous_month', 'amount_delta_cents', 'pct_change')
            for r in ctx['recurring_deltas']
        ]
        cards = _cards(conn, ctx, keys, deltas, settings.read_only)
        prose = _monthly_prose(conn, ctx, settings.read_only)
    return {
        'month': ctx['selected_month'], 'months': ctx['months'], 'currency': ctx['currency'],
        'read_only': settings.read_only,
        'big_ticket_threshold_cents': ctx['big_ticket_threshold_cents'],
        'budget_summary': _pick(ctx['budget_summary'], 'budget_cents', 'actual_cents',
                                'remaining_cents', 'underspend_cents', 'over_cents'),
        'budget_rows': [_pick(row, 'category_id', 'category_name', 'budget_cents', 'actual_cents',
                              'net_cents', 'remaining_cents', 'budget_owner', 'owner_member_id')
                        for row in ctx['budget_rows']],
        'currency_reviews': [
            _pick(row, 'category_id', 'category_name') | {'category_key': keys[row['category_id']]}
            for row in ctx['currency_reviews']
        ],
        'planning_cards': cards,
        'monthly_prose': prose,
        'subscription_decisions': {} if settings.read_only else ctx['subscription_decisions'],
        'subscription_watchlist': [
            _series(r, currencies, 'transaction_ids', 'statement_line_ids')
            | _pick(r, 'first_month', 'last_month', 'first_seen_on', 'last_seen_on',
                    'expected_next_charge_on', 'estimated_amount_cents', 'decision', 'decision_label', 'decided_at')
            for r in ctx['subscription_watchlist']
        ],
        'recurring_deltas': deltas,
        'has_cashflow': ctx['has_cashflow'], 'foreign_history': ctx['foreign_history'],
        'runway': _pick(ctx['runway'], 'net_cents', 'cumulative_net_cents', 'runway_months')
                  if ctx['runway'] else None,
        'spending_mix': _pick(ctx['leisure'], 'leisure_cents', 'bigticket_cents', 'everyday_cents')
                        if ctx['leisure'] else None,
        'foreign_merchants': ctx['foreign_merchants'],
        'top_merchants': [_pick(m, 'merchant', 'amount_cents', 'tx_count') for m in ctx['top_merchants']],
        'excluded_trends': ctx['excluded_trends'],
        'trends': [_pick(t, 'category_id', 'category_name', 'magnitude_cents', 'magnitude_delta_cents')
                   for t in ctx['trends']],
        'recurring': [_pick(r, 'merchant', 'first_month', 'last_month', 'months_seen')
                      | {'avg_monthly_cents': int(r['avg_monthly_cents'])} for r in ctx['recurring']],
    }
