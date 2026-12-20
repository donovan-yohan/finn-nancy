"""Reconcile one household budget to a selected chequing/savings boundary."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from sqlite3 import Connection

from ..db.repo_activity import month_bounds
from . import month_balance


_TRANSFERS = {'internal_transfer', 'card_payment'}
_REQUIRED = {'internal_transfer': 'transfer_pair', 'card_payment': 'transfer_pair',
             'refund': 'refund_of', 'reimbursement': 'reimbursement_for', 'reversal': 'reversal_of'}


def _distinct(entries: list[dict]) -> list[dict]:
    """A booked source supersedes a cash-only proof even after a revision change."""
    if not any(e['meaning'] == 'unallocated' for e in entries):
        return entries
    booked = {(p['source'], p['source_id']) for e in entries if e['id'] > 0 for p in e['sources']}
    unique = {}
    for entry in entries:
        if entry['meaning'] == 'unallocated':
            proof = entry['sources'][0] if entry.get('sources') else entry
            key = proof.get('source'), proof.get('source_id')
            if key in booked:
                continue
            if key[1] is not None:
                booked.add(key)
            entry = dict(entry, source=key[0], source_id=key[1], revision=proof.get('revision'))
        unique[entry['id']] = entry
    return list(unique.values())


def _peer(entry: dict) -> tuple[int | None, dict | None]:
    kind = _REQUIRED.get(entry['meaning'])
    if not kind or entry.get('semantic_status') == 'missing_relationship':
        return None, None
    edges = [e for e in entry['relationships'] if e['status'] == 'active' and e['relationship_kind'] == kind]
    if len(edges) != 1:
        return None, None
    edge, = edges
    peer = edge['peer']
    if not peer or peer['currency'] != entry['currency']:
        return edge['id'], None
    source, target = edge['source_transaction_id'], edge['target_transaction_id']
    if kind == 'transfer_pair':
        if (peer['meaning'] != entry['meaning'] or peer['account_id'] == entry['account_id']
                or entry['amount_cents'] != -peer['amount_cents']):
            return edge['id'], None
        if entry['amount_cents'] > 0:
            source, target = target, source
    if (entry['id'], peer['id']) != (source, target):
        return edge['id'], None
    return edge['id'], peer


def _reason(entry: dict, included: bool, peer: dict | None) -> str:
    kind = entry['meaning']
    if not included:
        if entry['account_kind'] == 'credit':
            return 'card_' + kind
        return 'outside_cash_scope'
    if kind == 'internal_transfer':
        if not peer:
            return 'unpaired_transfer'
        return 'transfer_timing' if peer['posted_on'][:7] != entry['posted_on'][:7] else 'transfer_boundary'
    if kind == 'debt_payment':
        return 'debt_principal'
    if kind in {'card_payment', 'withdrawal', 'debt_draw', 'investment_transfer'}:
        return kind
    return 'unallocated'


def _row(entry: dict, selected: set[int], peers: dict) -> dict:
    txn, kind, account = entry['id'], entry['meaning'], entry['account_id']
    amount, budget = entry['amount_cents'], entry['budget_cents']
    edge, peer = peers[txn]
    included = account in selected
    cash = amount if included and kind not in {'opening', 'adjustment', 'unknown'} else 0
    eliminated = 0
    if (kind in _TRANSFERS and peer and included and peer['account_id'] in selected
            and peer['posted_on'][:7] == entry['posted_on'][:7]):
        other_edge, other_peer = peers.get(peer['id'], (None, None))
        if other_edge == edge and other_peer and other_peer['id'] == txn:
            eliminated = cash
        else:
            peer = None
    delta = cash - eliminated - budget
    reason = _reason(entry, included, peer) if delta else entry.get('invalid') or None
    split_ids = [s['id'] for s in entry.get('splits', [])]
    bridge_splits = split_ids if delta else []
    if delta and kind == 'debt_payment':
        # Only equal-sized parts need intake's principal-before-interest order.
        parts = [s['id'] for s in entry['splits'] if s['amount_cents'] == -abs(delta)]
        bridge_splits = parts[:1] if included else parts[-1:]
    return {
        'transaction_id': txn, 'account_id': account, 'posted_on': entry['posted_on'],
        'meaning': kind, 'amount_cents': amount, 'budget_cents': budget,
        'cash_cents': cash, 'eliminated_cents': eliminated, 'bridge_cents': delta,
        'adjustment_cents': amount if included and kind == 'adjustment' and not reason else 0,
        'reason': reason, 'explained': reason not in {'unallocated', 'invalid_adjustment'},
        'split_ids': split_ids, 'bridge_split_ids': bridge_splits,
        'relationship_id': edge, 'counterpart_transaction_id': peer['id'] if peer else None,
        'counterpart_account_id': peer['account_id'] if peer else None,
        'counterpart_posted_on': peer['posted_on'] if peer else None,
        'missing_relationship': kind in _REQUIRED and not peer,
        'source_changed': bool(entry.get('source_changed') or (peer and peer['source_changed'])),
        'source': entry.get('source'), 'source_id': entry.get('source_id'), 'revision': entry.get('revision'),
    }


def _bridge(rows: list[dict], movement: int | None) -> dict:
    start = sum(row['budget_cents'] for row in rows)
    components = {}
    for row in rows:
        reason = row['reason']
        if not row['bridge_cents'] or not row['explained']:
            continue
        item = components.setdefault(reason, dict(reason=reason, amount_cents=0, count=0))
        item['amount_cents'] += row['bridge_cents']
        item['count'] += 1
    explained = start + sum(c['amount_cents'] for c in components.values())
    return {
        'start_cents': start if rows or movement is not None else None, 'components': list(components.values()),
        'explained_cents': None if movement is None else explained,
        'difference_cents': None if movement is None else movement - start,
        'unexplained_cents': None if movement is None else movement - explained,
    }


def _account(conn: Connection, account: dict, opening_day: str, end: str, coverage: dict, rows: list[dict]) -> dict:
    aid, currency = account['id'], account['currency']
    opening = month_balance.boundary(conn, aid, opening_day, currency)
    closing = month_balance.boundary(conn, aid, end, currency)
    sources = [s for s in coverage['sources'] if s['account_id'] == aid]
    issues = [r for r in coverage['rows'] if r['account_id'] == aid]
    # A reconciled expectation can describe only part of the calendar month.
    spans_month = any(s['complete'] and (s['source'] == 'bank' or any(
        d['period_start_on'] and d['period_start_on'] <= coverage['start_on']
        and d['period_end_on'] and d['period_end_on'] >= end for d in s['documents']
    )) for s in sources)
    covered = spans_month and not any(s['blocking'] for s in sources + issues)
    amounts = month_balance.amounts(
        rows, opening['asserted_cents'] if opening['reason'] == 'evidenced' else None,
        closing['asserted_cents'] if closing['reason'] == 'evidenced' else None,
        consolidated=False, observed=covered or any(r['cash_cents'] for r in rows),
    )
    return {
        'account_id': aid, 'name': account['name'], 'kind': account['kind'], 'currency': currency,
        'opening': opening, 'closing': closing, **amounts, 'coverage_complete': covered,
        'reconciled': covered and amounts['residual_cents'] == 0 and all(_supported(r) for r in rows),
    }


def _supported(row: dict) -> bool:
    return (not row['missing_relationship'] and not row['source_changed'] and row['explained']
            and row['meaning'] not in {'unknown', 'unallocated', 'opening', 'adjustment'})


def _balance_sum(accounts: list[dict], key: str) -> int | None:
    if accounts and all(a[key] is not None for a in accounts):
        return sum(a[key] for a in accounts)
    return None


def cash_report(conn: Connection, *, month: str, currency: str, accounts: list[dict], entries: list[dict],
                coverage: dict, selected: tuple[int, ...] | None, corrections=None) -> dict:
    """Read on the same SQLite snapshot as the supplied canonical postings and coverage."""
    start, end = month_bounds(month)
    opening_day = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    entries = _distinct(entries)
    if corrections is None:
        corrections = month_balance.adjustments(conn, start, end, currency)
    historical = {e['account_id'] for e in entries + corrections}
    eligible, excluded = {}, []
    for account in accounts:
        aid = account['id']
        if account['kind'] not in {'chequing', 'savings'}:
            reason = 'not_cash_account'
        elif not account['is_active'] and aid not in historical:
            reason = 'inactive_account'
        elif account['currency'] != currency:
            reason = 'unsupported_currency'
        else:
            eligible[aid] = account
            continue
        excluded.append(dict(account_id=aid, currency=account['currency'], reason=reason))
    if selected is not None and (not selected or any(type(i) is not int or i not in eligible for i in selected)
                                 or len(set(selected)) != len(selected)):
        raise ValueError('Choose a nonempty subset of the available chequing and savings accounts.')
    scope = set(eligible if selected is None else selected)
    for aid in sorted(eligible.keys() - scope):
        excluded.append(dict(account_id=aid, currency=currency, reason='outside_cash_scope'))
    entries = entries + [e for e in corrections if e['account_id'] in scope]
    peers = {e['id']: _peer(e) for e in entries}
    rows = [_row(e, scope, peers) for e in entries]
    by_account = defaultdict(list)
    for row in rows:
        by_account[row['account_id']].append(row)
    balances = [_account(conn, eligible[aid], opening_day, end, coverage, by_account[aid]) for aid in sorted(scope)]
    totals = month_balance.amounts(
        rows, _balance_sum(balances, 'opening_cents'), _balance_sum(balances, 'evidenced_close_cents'),
        consolidated=True, observed=any(a['movement_cents'] is not None for a in balances),
    )
    bridge = _bridge(rows, totals['movement_cents'])
    complete = (coverage['complete'] and all(a['coverage_complete'] for a in balances)
                and not any(x['reason'] == 'unsupported_currency' for x in excluded))
    return {
        'month': month, 'currency': currency, 'opening_as_of': opening_day, 'closing_as_of': end,
        'eligible_account_ids': sorted(eligible), 'account_ids': sorted(scope), 'excluded_accounts': excluded,
        'accounts': balances, 'totals': totals, 'rows': rows, 'bridge': bridge, 'coverage_complete': complete,
        'reconciled': bool(scope) and complete and all(a['reconciled'] for a in balances)
                      and all(_supported(r) for r in rows) and bridge['unexplained_cents'] == 0,
    }
