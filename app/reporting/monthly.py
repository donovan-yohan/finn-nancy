"""One read snapshot for the live, posted household report and its contributors."""
from __future__ import annotations

import time
from datetime import date

from ..actions.category_state import state_digest
from ..config import get_settings
from ..db import engine, repo_activity, views
from ..db.repo_activity import month_bounds
from . import enrichment, intake_coverage, month_balance, month_cash, month_evidence, month_figures, posted


class ChangedReport(ValueError):
    """Do not combine contributors from different report revisions."""


def read(*, month=None, cash_account=None, metric='posted', page=1, limit=25, revision=None):
    settings = get_settings()
    currency = settings.home_currency
    month = date.today().isoformat()[:7] if month is None else month
    start, end = month_bounds(month)
    if month in ('0001-01','9999-12'):
        raise ValueError('Choose a month with a preceding and following period.')
    if page > 1 and not revision:
        raise ValueError('Use the revision from the first page.')
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        accounts = month_evidence.accounts(conn, currency)
        selected = None if cash_account is None else tuple(int(x) for x in cash_account.split(','))
        raw = posted.entries(conn, start, end, currency)
        coverage = intake_coverage.coverage(conn, month, currency, now=int(time.time()), entries=raw)
        entries = [r for r in raw if not r['invalid']]
        disputed = {r['transaction_id'] for r in coverage['rows'] if r['reason'] == 'disputed_relationship'}
        peers = month_evidence.attach(conn, entries, currency, disputed)
        enrichment.apply_labels(conn, list(peers.values()))
        figures = month_figures.household(entries, peers)
        known = bool(entries) or coverage['complete']
        for movement in month_evidence.unallocated(conn, coverage, accounts):
            figures.add('unallocated', movement, movement['amount_cents'], 'unallocated')
            entries.append(movement)
        corrections = month_balance.adjustments(conn, start, end, currency)
        cash = month_cash.cash_report(conn, month=month, currency=currency, accounts=accounts,
                                     entries=entries, coverage=coverage, selected=selected, corrections=corrections)
        entries.extend(r for r in corrections if r['account_id'] in cash['account_ids'])
        month_figures.cash_contributors(figures, entries, cash)
        totals = figures.totals(known)
        for cash_metric, key in (('cash_change','movement_cents'), ('cash_in','posted_in_cents'),
                                 ('cash_out','posted_out_cents'), ('adjustments','adjustments_cents')):
            totals[cash_metric]['cents'] = cash['totals'][key]
            for account in cash['accounts']:
                prefix = 'cash' if cash_metric == 'cash_change' else cash_metric
                totals[f"{prefix}_{account['account_id']}"]['cents'] = account[key]
        for direction in ('gross_in', 'gross_out'):
            totals[direction]['cents'] = cash['totals'][direction + '_cents']
        totals['bridge']['cents'] = cash['bridge']['difference_cents']
        totals['bridge_unexplained']['cents'] = cash['bridge']['unexplained_cents']

        originals = month_evidence.statement_originals(conn, coverage, cash)
        # A new receipt on a previous page changes the report even without a card number.
        for offset in range(0, len(entries), 400):
            views.attach_originals(conn, entries[offset:offset+400], include_names=False)
        version = state_digest({'originals':originals, 'month':month, 'currency':currency, 'accounts':accounts, 'cash':cash,
                                'sources':coverage['sources'], 'issues':coverage['rows'], 'figures':totals,
                                'entries':entries, 'parts':figures.parts})
        if revision and version != revision:
            raise ChangedReport('The report changed. Open the current month again.')
        entries.sort(key=lambda r:(r['posted_on'],r['id']), reverse=True)
        detail = figures.page(metric, entries, page, limit)
        verified = max((r['verified_at'] for r in entries if r['verified_at']), default=None)
        months = sorted(set(repo_activity.months(conn)) | {month,date.today().isoformat()[:7]}, reverse=True)
        return {'months':months, 'month':month, 'start_on':start, 'end_on':end, 'currency':currency,
                'originals':originals, 'accounts':accounts, 'cash_accounts':cash['account_ids'], 'cash':cash, 'coverage':coverage,
                'last_verified_at':verified, 'figures':totals, 'revision':version, **detail}
