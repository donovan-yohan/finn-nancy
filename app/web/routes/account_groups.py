"""Saved group management and read-only statement-backed balances."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine, repo_account_groups as groups
from ...reporting import account_groups as balances
from ..templating import templates

ROOT = '/statements/account-groups'
router = APIRouter(prefix=ROOT)
_FORM_LIMIT = 16_384
_REVISION = re.compile(r'[1-9][0-9]{0,17}')


def _page(request, mode, *, status=200, **context):
    return templates.TemplateResponse(request, 'account_groups.html', {
        'active': 'more', 'brand': 'finn', 'root': ROOT, 'mode': mode,
        'read_only': get_settings().read_only, **context,
    }, status_code=status, headers={'Cache-Control': 'no-store'})


def _group(conn, group_id):
    group = groups.get_group(conn, group_id)
    if group is None:
        raise HTTPException(404, 'Account group not found.')
    return group


def _cutoff(through):
    if not through:
        return date.today()
    try:
        value = date.fromisoformat(through)
        if value.isoformat() != through or value > date.today():
            raise ValueError
        return value
    except ValueError:
        raise HTTPException(400, 'Choose a valid date on or before today.') from None


def _url(group_id, through=None):
    return f'{ROOT}/{group_id}' + (f'?through={through}' if through else '')


async def _form(request: Request) -> list[tuple[str, str]]:
    if get_settings().read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    origin = f'{request.url.scheme}://{request.url.netloc}'
    if not is_api_request(request) and (
        request.headers.getlist('origin') != [origin] or
        'cross-site' in request.headers.getlist('sec-fetch-site')
    ):
        raise HTTPException(403, 'Same-origin form submission required.')
    if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/x-www-form-urlencoded':
        raise HTTPException(415, 'Submit an account group form.')
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _FORM_LIMIT:
            raise HTTPException(413, 'The account group form is too large.')
        body.extend(chunk)
    try:
        return parse_qsl(body.decode(), keep_blank_values=True, strict_parsing=True,
                         errors='strict', max_num_fields=110)
    except (UnicodeError, ValueError):
        raise HTTPException(400, 'The account group form is invalid.') from None


def _fields(form, *, editing=False, removing=False):
    values = {}
    members = []
    expected = {'revision'} if removing else {'name', 'revision'} if editing else {'name'}
    for key, value in form:
        if key == 'member' and not removing:
            members.append(value)
        elif key in expected and key not in values:
            values[key] = value
        else:
            raise HTTPException(400, 'The account group form has an unexpected field.')
    if values.keys() != expected or ('revision' in expected and not _REVISION.fullmatch(values['revision'])):
        raise HTTPException(400, 'Reopen the account group and try again.')
    return values, members


def _editor(request, *, group_id=None, through=None, draft=None, error=None, status=200, revision=None):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        group = _group(conn, group_id) if group_id else None
        available = groups.list_accounts(conn)
    if group is not None and revision is not None and group.revision != revision:
        return _page(request, 'conflict', status=409, back=_url(group_id, through),
                     error='This group changed. Open it again before saving.')
    selected = (tuple(member.key for member in group.members) if group else ()) if draft is None else draft[1]
    name = (group.name if group else '') if draft is None else draft[0]
    keys = {account.key for account in available}
    choices = [*available, *(member for member in (group.members if group else ()) if member.key not in keys)]
    return _page(request, 'edit', status=status, group=group, choices=choices,
                 selected=selected, name=name, through=through, error=error,
                 submit_url=_url(group_id, through) if group_id else ROOT)


@router.get('', response_class=HTMLResponse)
def index(request: Request):
    with engine.read_conn(get_settings().db_path) as conn:
        group_list = groups.list_groups(conn)
    return _page(request, 'index', group_list=group_list)


@router.get('/new', response_class=HTMLResponse)
def new_group(request: Request):
    return _editor(request)


@router.post('')
def create_group(request: Request, form=Depends(_form)):
    fields, members = _fields(form)
    args = fields['name'], members
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            group_id = groups.create(conn, *args)
    except groups.Conflict as exc:
        return _editor(request, draft=args, error=str(exc), status=409)
    except ValueError as exc:
        return _editor(request, draft=args, error=str(exc), status=400)
    return RedirectResponse(_url(group_id), status_code=303)


@router.get('/{group_id}', response_class=HTMLResponse)
def detail(request: Request, group_id: str, through: str | None = None):
    cutoff = _cutoff(through)
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        group = _group(conn, group_id)
        report = balances.report(conn, group, through=cutoff, home_currency=settings.home_currency)
    return _page(request, 'detail', group=group, report=report,
                 through=through, today=date.today().isoformat())


@router.get('/{group_id}/edit', response_class=HTMLResponse)
def edit_group(request: Request, group_id: str, through: str | None = None):
    _cutoff(through)
    return _editor(request, group_id=group_id, through=through)


@router.post('/{group_id}')
def update_group(request: Request, group_id: str, through: str | None = None, form=Depends(_form)):
    _cutoff(through)
    fields, members = _fields(form, editing=True)
    args = fields['name'], members
    revision = int(fields['revision'])
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            _group(conn, group_id)
            groups.update(conn, group_id, revision, *args)
    except groups.NameConflict as exc:
        return _editor(request, group_id=group_id, through=through, draft=args, error=str(exc),
                       status=409, revision=revision)
    except groups.Conflict as exc:
        # Don't rebase a losing draft onto another save's revision implicitly.
        return _page(request, 'conflict', status=409, error=str(exc), back=_url(group_id, through))
    except ValueError as exc:
        return _editor(request, group_id=group_id, through=through, draft=args, error=str(exc),
                       status=400, revision=revision)
    return RedirectResponse(_url(group_id, through), status_code=303)


@router.get('/{group_id}/remove', response_class=HTMLResponse)
def confirm_remove(request: Request, group_id: str, through: str | None = None):
    _cutoff(through)
    with engine.read_conn(get_settings().db_path) as conn:
        group = _group(conn, group_id)
    return _page(request, 'remove', group=group, through=through)


@router.post('/{group_id}/remove')
def remove_group(request: Request, group_id: str, through: str | None = None, form=Depends(_form)):
    _cutoff(through)
    fields, _ = _fields(form, removing=True)
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            _group(conn, group_id)
            groups.remove(conn, group_id, int(fields['revision']))
    except groups.Conflict as exc:
        return _page(request, 'conflict', status=409, error=str(exc), back=_url(group_id, through))
    return RedirectResponse(ROOT, status_code=303)
