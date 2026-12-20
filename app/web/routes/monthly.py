"""Household view of the same monthly snapshot served to agents."""
from __future__ import annotations

import sqlite3
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ...api.finance_schemas import MonthQuery
from ...reporting import monthly
from ..templating import templates

router = APIRouter()


def _filters(request):
    query = request.query_params
    params = dict(query)
    for key in params:
        if key != 'cash_id' and len(query.getlist(key)) != 1:
            raise ValueError('Duplicate filter')
    if params.get('show') == 'balances':
        params.pop('show')
    if 'cash_id' in params:
        if 'cash_account' in params:
            raise ValueError('Duplicate selection')
        params.pop('cash_id')
        params['cash_account'] = ','.join(query.getlist('cash_id'))
    return MonthQuery.model_validate(params)


def _coverage_note(sources, accounts, report):
    notes = []
    for source in sources[:2]:
        key = source['account_id']
        account = accounts[key]['name'] if key in accounts else 'Unassigned account'
        reason = source['reason']
        text = reason.replace('_', ' ')
        if reason == 'missing_statement':
            text = date.fromisoformat(report['start_on']).strftime('%B statement missing')
        elif reason == 'partial_period':
            text = 'statement covers only part of the month'
        elif reason == 'observed_range_short':
            last = source['observed_through']
            if last and report['start_on'] <= last < report['end_on']:
                text = 'bank activity seen through ' + date.fromisoformat(last).strftime('%b %d')
            else:
                text = 'bank activity doesn’t cover the month'
        notes.append(text if notes and key == sources[0]['account_id'] else f'{account}: {text}')
    return '; '.join(notes) + ('. See Accounts and coverage for other gaps' if len(sources) > 2 else '')


@router.get('/month', response_class=HTMLResponse)
def report(request: Request):
    def render(status=200, **values):
        return templates.TemplateResponse(
            request, 'monthly.html', {'active':'home', 'brand':'shared', **values},
            status_code=status, headers={'Cache-Control':'no-store'},
        )

    try:
        filters = _filters(request)
        selection = filters.model_dump(include={'month', 'cash_account'}, exclude_none=True)
        base = '/month?' + urlencode(selection) if selection else '/month'
        if request.query_params.get('show') == 'balances' and not filters.cash_account:
            return render(400, error='Choose at least one cash account.', retry=base)
        result = monthly.read(**filters.model_dump())
    except monthly.ChangedReport:
        return render(409, error='The figures changed since you opened this report.', retry=base)
    except ValueError:
        return render(400, error='That period or selection isn’t available.', retry='/month')
    except sqlite3.OperationalError:
        return render(503, transient=True, error='The report is temporarily unavailable.', retry='/month?' + urlencode(request.query_params.multi_items()))

    def link(metric, page=1):
        query = {'month':result['month'], 'metric':metric, 'revision':result['revision']}
        if filters.cash_account:
            query['cash_account'] = filters.cash_account
        if page > 1:
            query['page'] = page
        if filters.limit != 25:
            query['limit'] = filters.limit
        return '/month?' + urlencode(query) + '#contributors'

    accounts = {a['id']:a for a in result['accounts']}
    sources = [s for s in result['coverage']['sources'] if s['blocking']]
    return render(r=result, link=link, accounts=accounts, months=result['months'],
                  show_balances='cash_id' in request.query_params or 'show' in request.query_params,
                  selected_month=result['month'], period_action='/month', period_cash_account=filters.cash_account,
                  coverage_note=_coverage_note(sources, accounts, result),
                  short_start=date.fromisoformat(result['start_on']).strftime('%b 1'),
                  short_end=date.fromisoformat(result['end_on']).strftime('%d, %Y'))
