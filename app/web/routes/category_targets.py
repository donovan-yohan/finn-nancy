"""One-month planning from an exact Insights overrun; no ordinary budget editor."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine, repo_category_targets as targets, repo_period_policy as periods
from ..templating import templates

router = APIRouter(prefix='/insights')
EDITOR = '/overrun/{key}/{source}/{month}'


def _page(request, status=200, **ctx):
    return templates.TemplateResponse(request, 'category_target.html',
        {'brand': 'nancy', 'active': 'insights', **ctx}, status_code=status,
        headers={'Cache-Control': 'no-store'})


def _editor(request, key, source, month, error='', status=200):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = targets.preview(conn, key, source, month, settings.home_currency)
        except (targets.TargetUnavailable, periods.PeriodPolicyError) as exc:
            return _page(request, 409, error=str(exc))
    return _page(request, status, shown=shown, error=error, read_only=settings.read_only)


@router.get('/overrun/{key}/{source}/spending', response_class=HTMLResponse)
def spending(request: Request, key: str, source: str):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = targets.source_evidence(conn, key, source, settings.home_currency)
        except targets.TargetUnavailable as exc:
            return _page(request, 409, error=str(exc))
    return _page(request, shown=shown, inspect_only=True)


@router.get(EDITOR, response_class=HTMLResponse)
def editor(request: Request, key: str, source: str, month: str):
    return _editor(request, key, source, month)


async def _submission(request: Request):
    if get_settings().read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    origin = f'{request.url.scheme}://{request.url.netloc}'
    if not is_api_request(request) and (request.headers.getlist('origin') != [origin]
                                        or request.headers.get('sec-fetch-site') == 'cross-site'):
        raise HTTPException(403, 'Same-origin form submission required.')
    async with request.form() as form:
        if (len(form.multi_items()) != 3 or set(form) != {'amount', 'month', 'token'}
                or not all(isinstance(v, str) for v in form.values())):
            raise HTTPException(400, 'Confirm one amount and one month.')
        return dict(form)


@router.post(EDITOR)
def save(request: Request, key: str, source: str, month: str, fields: dict = Depends(_submission)):
    if fields['month'] != month:
        return _page(request, 409, error='The selected month does not match this comparison.')
    settings = get_settings()
    try:
        with engine.write_tx(settings.db_path) as conn:
            revision = targets.save(conn, key, source, month, settings.home_currency, fields['token'], fields['amount'])
    except (targets.TargetUnavailable, periods.PeriodPolicyError) as exc:
        return _editor(request, key, source, month, str(exc), 409)
    except ValueError as exc:
        return _editor(request, key, source, month, str(exc), 400)
    return RedirectResponse(f'/insights/targets/{key}/{month}?revision={revision}', status_code=303)


@router.get('/targets/{key}/{month}', response_class=HTMLResponse)
def result(request: Request, key: str, month: str, revision: int | None = None,
           list_month: str | None = Query(None, pattern=r'^[0-9]{4}-(0[1-9]|1[0-2])$')):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            observation = targets.result(conn, key, month)
        except targets.TargetUnavailable as exc:
            return _page(request, 404, error=str(exc))
    return _page(request, result=observation, list_month=list_month or observation['plan']['source_month'],
                 saved=revision == observation['plan']['revision'],
                 replaced=revision is not None and 0 < revision < observation['plan']['revision'])
