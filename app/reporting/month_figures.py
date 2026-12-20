"""Household amounts and the exact signed portions behind each displayed value."""
from __future__ import annotations

from collections import defaultdict

from .allocation import offset_cents


LABELS = {
    'posted': 'Posted activity', 'metadata': 'Purchases with missing labels',
    'income': 'Income', 'external_income': 'Other income', 'interest_earned': 'Interest earned',
    'purchases': 'Purchases', 'fees': 'Fees', 'interest_charged': 'Interest charged',
    'refunds': 'Refunds', 'reimbursements': 'Reimbursements', 'reversals': 'Reversals',
    'net_spending': 'Net spending', 'difference': 'Income less net spending',
    'unallocated': 'Bank movement without a breakdown',
    'principal': 'Loan principal', 'draws': 'Borrowing', 'withdrawals': 'Withdrawals',
    'one-off': 'One-off purchases', 'recurring': 'Recurring purchases', 'unknown': 'Frequency unknown',
}
_OFFSETS = {'refund': ('refunds', 'refund_of'), 'reimbursement': ('reimbursements', 'reimbursement_for'),
            'reversal': ('reversals', 'reversal_of')}
_SPENDING = {'purchase':'purchases', 'fee':'fees', 'interest_charge':'interest_charged'}


class Figures:
    """A row with two portions is one contributor. Evidence never becomes another portion."""

    def __init__(self):
        self.labels = LABELS.copy()
        self.parts = defaultdict(lambda: defaultdict(list))

    def add(self, key, entry, cents, component, **details):
        self.parts[key][entry['id']].append({'cents':cents, 'component':component, **details})

    def totals(self, known):
        result = {}
        for key, label in self.labels.items():
            bucket = self.parts[key]
            cents = sum(p['cents'] for portions in bucket.values() for p in portions)
            result[key] = {'key':key, 'label':label, 'count':len(bucket),
                           'cents':cents if (known or bucket) and key not in ('posted','metadata') else None}
        return result

    def page(self, metric, ordered, page, limit):
        if metric not in self.labels:
            raise ValueError('Choose a figure in this report.')
        members = self.parts[metric]
        start = (page - 1) * limit
        if start and start >= len(members):
            raise ValueError('This report has no such page.')
        rows = []
        for row in [r for r in ordered if r['id'] in members][start:start+limit]:
            parts = members[row['id']]
            detail = {**row, 'parts':parts, 'contribution_cents':sum(p['cents'] for p in parts)}
            # Keep gap membership in the report revision, not in the public row.
            detail.pop('_merchant_confirmed', None)
            rows.append(detail)
        return {'metric':metric, 'rows':rows, 'total':len(members), 'page':page, 'limit':limit,
                'next_page':page + 1 if start + limit < len(members) else None}


def _category(split, meaning):
    if meaning == 'fee':
        return 'fees', 'Fees'
    if meaning in ('interest_charge','debt_payment'):
        return 'interest', 'Interest charged'
    if split.get('display_category'):
        return str(split['display_category_id']), split['display_category']
    if split['category'] == 'Uncategorized' or split['category_kind'] != 'expense':
        return 'other', 'Other purchases'
    return str(split['category_id']), split['category']


def _offsets(entry, peers):
    """Only a linked positive offset can reduce spending, on its own posting date."""
    metric, edge = _OFFSETS[entry['meaning']]
    targets = [link['target_transaction_id'] for link in entry['relationships']
               if link['relationship_kind']==edge and link['source_transaction_id']==entry['id']]
    if len(targets) != 1 or entry['semantic_status'] != 'complete':
        return
    target = peers.get(targets[0])
    if not target or target['meaning'] not in ('purchase','fee'):
        return
    original = target['splits']
    weights = [(s['id'],s['amount_cents']) for s in original]
    for split in entry['splits']:
        if split['category_kind']=='expense' and split['category']!='Uncategorized':
            # A specifically allocated refund must not be spread over other categories.
            yield metric, split, -split['amount_cents'], _category(split, target['meaning']), None
            continue
        for source, cents in zip(original, offset_cents(split['amount_cents'], weights), strict=True):
            if cents:
                yield metric, split, -cents, _category(source, target['meaning']), source['id']


def _spending(entry, peers):
    meaning = entry['meaning']
    if meaning in _OFFSETS:
        yield from _offsets(entry, peers)
    elif meaning in _SPENDING:
        for split in entry['splits']:
            yield _SPENDING[meaning], split, -split['amount_cents'], _category(split, meaning), None
    elif meaning == 'debt_payment' and entry['interest_cents']:
        # The validated sidecar owns the component amount, even when principal equals interest.
        split = next(s for s in reversed(entry['splits']) if -s['amount_cents'] == entry['interest_cents'])
        yield 'interest_charged', split, entry['interest_cents'], _category(split, meaning), None


def household(entries, peers):
    figures = Figures()
    for row in entries:
        meaning = row['meaning']
        row['budget_cents'] = 0
        figures.add('posted', row, row['amount_cents'], meaning)
        if meaning == 'purchase':
            row['metadata_href'] = f"/api/finance/transactions/{row['id']}/metadata"
            has_merchant = row.get('_merchant_confirmed') or bool(row.get('display_merchant'))
            if not has_merchant or any(_category(s, meaning)[0]=='other' for s in row['splits']):
                figures.add('metadata', row, row['amount_cents'], meaning)
        if meaning in ('income','interest'):
            metric = 'interest_earned' if meaning == 'interest' else 'external_income'
            for split in row['splits']:
                for key in ('income',metric,'difference'):
                    figures.add(key, row, split['amount_cents'], metric, split_id=split['id'])
                row['budget_cents'] += split['amount_cents']
        if meaning in ('debt_draw','withdrawal'):
            key = 'draws' if meaning == 'debt_draw' else 'withdrawals'
            figures.add(key, row, abs(row['amount_cents']), key)
        if meaning == 'debt_payment' and row['principal_cents']:
            principal = next(s for s in row['splits'] if -s['amount_cents'] == row['principal_cents'])
            figures.add('principal', row, row['principal_cents'], 'principal', split_id=principal['id'])
        for metric, split, cents, (suffix, label), original in _spending(row, peers):
            detail = {'split_id':split['id'], 'original_split_id':original, 'category':label}
            figures.add(metric, row, abs(cents), metric, **detail)
            figures.add('net_spending', row, cents, metric, **detail)
            figures.add('difference', row, -cents, metric, **detail)
            figures.labels['net_'+suffix] = label
            figures.add('net_'+suffix, row, cents, metric, **detail)
            row['budget_cents'] -= cents
            if metric == 'purchases':
                figures.labels['category_'+suffix] = label
                figures.add('category_'+suffix, row, cents, metric, **detail)
                figures.add(row['frequency'], row, cents, metric, **detail)
    return figures


BRIDGE_LABELS = {
    'card_purchase': 'Card purchases', 'card_payment': 'Card payments', 'card_refund': 'Refunds credited to cards',
    'card_reimbursement': 'Reimbursements on cards', 'card_reversal': 'Reversals on cards',
    'card_fee': 'Card fees', 'card_interest_charge': 'Card interest', 'card_interest': 'Interest earned on cards',
    'debt_principal': 'Loan principal', 'debt_draw': 'Borrowing', 'withdrawal': 'Withdrawals',
    'transfer_boundary': 'Transfers across the selected accounts', 'outside_cash_scope': 'Outside these accounts',
    'transfer_timing': 'Transfers between months', 'unpaired_transfer': 'Transfer without a counterpart',
    'investment_transfer': 'Investment transfers', 'unexplained': 'Unexplained difference',
}


def cash_contributors(figures, entries, cash):
    """Index the same cash legs for account, consolidated and difference views."""
    rows = {r['transaction_id']: r for r in cash.pop('rows')}
    figures.labels.update(cash_change='Cash change', cash_in='Posted in', cash_out='Posted out',
                          gross_in='Gross in', gross_out='Gross out',
                          eliminated='Transfers within these accounts', adjustments='Adjustments',
                          bridge='Cash change less household result', bridge_unexplained='Unexplained difference')
    for account in cash['accounts']:
        aid, name = account['account_id'], account['name']
        figures.labels[f'cash_{aid}'] = name
        for key in ('cash_in', 'cash_out', 'adjustments'):
            figures.labels[f'{key}_{aid}'] = f'{name} · {figures.labels[key]}'
    for entry in entries:
        leg = rows[entry['id']]
        entry['cash'] = leg
        cents, aid = leg['cash_cents'], leg['account_id']
        details = {'split_ids':leg['split_ids']}
        if cents:
            direction = 'in' if cents > 0 else 'out'
            figures.add(f'cash_{aid}', entry, cents, leg['meaning'], **details)
            for key in (f'cash_{direction}_{aid}', f'gross_{direction}'):
                figures.add(key, entry, abs(cents), leg['meaning'], **details)
            if leg['eliminated_cents']:
                figures.add('eliminated', entry, cents, 'internal_transfer', **details)
            else:
                figures.add('cash_change', entry, cents, leg['meaning'], **details)
                figures.add('cash_' + direction, entry, abs(cents), leg['meaning'], **details)
        elif aid not in cash['account_ids']:
            key = f'outside_{aid}'
            figures.labels[key] = entry['account_name'] + ' · outside cash change'
            figures.add(key, entry, entry['amount_cents'], leg['meaning'], **details)
        if leg['adjustment_cents']:
            for key in ('adjustments', f'adjustments_{aid}'):
                figures.add(key, entry, leg['adjustment_cents'], 'adjustment', **details)
        if leg['bridge_cents']:
            reason = leg['reason'] if leg['explained'] else 'unexplained'
            key = 'bridge_' + reason
            figures.labels[key] = BRIDGE_LABELS.get(reason, reason.replace('_', ' ').capitalize())
            for metric in ('bridge', key):
                figures.add(metric, entry, leg['bridge_cents'], reason, split_ids=leg['bridge_split_ids'])
