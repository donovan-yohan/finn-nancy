"""Household saved-view management; manual reads stay in the Activity query path."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine, repo_activity_views as presets
from ..templating import templates

router = APIRouter()


def _page(request, status=200, **context):
    return templates.TemplateResponse(request, 'activity_view.html',
        {'active': 'activity', 'brand': 'finn', **context}, status_code=status,
        headers={'Cache-Control': 'no-store'})


def _filter_labels(conn, filters):
    labels = {}
    for key, table in [('account_id', 'accounts'), ('category_id', 'categories')]:
        if filters.get(key):
            row = conn.execute(f'SELECT name FROM {table} WHERE id=?', (filters[key],)).fetchone()
            labels[key] = row['name'] if row else 'Unavailable'
    return labels


def problem(request, message, status):
    return _page(request, status, error=message)


def unique_fields(fields):
    values = dict(fields)
    if len(values) != len(fields.multi_items()) or not all(isinstance(v, str) for v in values.values()):
        raise ValueError('This view contains a repeated or invalid field.')
    return values


async def _write_fields(request: Request):
    if get_settings().read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    origin = f'{request.url.scheme}://{request.url.netloc}'
    same_origin = request.headers.getlist('origin') == [origin] and request.headers.get('sec-fetch-site') != 'cross-site'
    if not is_api_request(request) and not same_origin:
        raise HTTPException(403, 'Same-origin form submission required.')
    try:
        async with request.form() as form:
            return unique_fields(form)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get('/activity/save-view', response_class=HTMLResponse)
def prepare_view(request: Request):
    settings = get_settings()
    if settings.read_only:
        return problem(request, 'This workspace is read-only.', 403)
    with engine.read_conn(settings.db_path) as conn:
        try:
            filters = presets.validated(conn, unique_fields(request.query_params))
        except ValueError as exc:
            return problem(request, str(exc), 400)
        labels = _filter_labels(conn, filters)
    return _page(request, filters=filters, filter_labels=labels)


@router.post('/activity/views')
def create_view(request: Request, fields: dict = Depends(_write_fields)):
    name = fields.pop('name', '')
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            view_id = presets.create(conn, name, fields)
    except presets.Conflict as exc:
        with engine.read_conn(get_settings().db_path) as conn:
            labels = _filter_labels(conn, fields)
        return _page(request, 409, filters=fields, filter_labels=labels, name=name, error=str(exc))
    except ValueError as exc:
        return problem(request, str(exc), 400)
    return RedirectResponse(f'/activity/views/{view_id}', status_code=303)


def _manage(request, view_id, fields, *, rename):
    required = {'revision', 'name'} if rename else {'revision'}
    if fields.keys() != required:
        return problem(request, 'This action has missing or unsupported fields.', 400)
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            presets.manage(conn, view_id, fields['revision'], new_name=fields.get('name'))
    except presets.Conflict as exc:
        return problem(request, str(exc), 409)
    except ValueError as exc:
        return problem(request, str(exc), 400)
    return RedirectResponse('/activity#saved-views', status_code=303)


@router.post('/activity/views/{view_id}/rename')
def rename_view(request: Request, view_id: str, fields: dict = Depends(_write_fields)):
    return _manage(request, view_id, fields, rename=True)


@router.post('/activity/views/{view_id}/delete')
def delete_view(request: Request, view_id: str, fields: dict = Depends(_write_fields)):
    return _manage(request, view_id, fields, rename=False)
