"""Authenticated JSON for private Activity searches and household presets."""
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request

from ..accounting.contract import FlowKind
from ..config import get_settings
from ..db import engine, repo_activity_views as presets, views
from ..web.routes.dashboard import _mode_selection, _view_context
from .auth import require_api_token
from .private_json import PrivateJSONRoute
from .saved_views_schemas import (
    AccountingPage, AccountingSearchPage, ActivityPage, ActivitySearch, ActivitySearchPage,
    CreateView, DeleteView, PreviewView, RenameView,
    ViewDeleted, ViewId, ViewIndex, ViewPreview, ViewSummary,
)


async def _view_request(request: Request):
    if request.method == 'POST' and get_settings().read_only:
        raise HTTPException(403, 'This workspace is read-only.')
    if request.query_params and not (
        'view_id' in request.path_params and len(request.query_params.multi_items()) == 1
        and request.query_params.get('cursor')
    ):
        raise HTTPException(400, 'Invalid saved view page position.')


router = APIRouter(route_class=PrivateJSONRoute, dependencies=[Depends(require_api_token)])
view_router = APIRouter(prefix='/api/activity/views', tags=['saved views'], route_class=PrivateJSONRoute,
                        dependencies=[Depends(_view_request)])


def _page(context, filters, read_only):
    # Never serialize the browser context, including its continuation and review controls.
    page = {'filters': filters, 'rows': context['transactions'], 'next_cursor': context['next_cursor']}
    if 'activity_projection' not in context:
        return {**page, 'projection': 'accounting'}
    if read_only:
        for row in page['rows']:
            row['can_review'] = False
    activity = context['activity_projection']
    return {**page, 'projection': 'activity', 'spending_cents': activity['spending_cents'],
            'contributor_count': activity['contributor_count'], 'currency': activity['currency']}


@router.post('/api/activity/search', response_model=ActivitySearchPage | AccountingSearchPage)
def search_activity(request: Request, body: ActivitySearch):
    settings = get_settings()
    key = request.app.state.activity_preview_key
    mode, triage, _ = _mode_selection(body.selection, 'all', '', '')
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = presets.preview(conn, body.filters, key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        # Bind filters, labels and reference incarnations outside the saved ID namespace.
        # saved_pages checks the input against the actual projection. resume_proof
        # suppresses URL creation, leaving the next position for us to sign.
        pages = presets.SavedPages(f'search:{body.selection}:{shown.confirmation}', key)
        context = _view_context(conn, shown.filters, body.cursor, mode=mode, triage=triage,
                                saved_pages=pages, resume_proof=shown.confirmation)
        page = _page(context, shown.filters, settings.read_only)
        if page['next_cursor']:
            page['next_cursor'] = pages.sign(page['next_cursor'], page['projection'])
        return {**page, 'selection': body.selection}


def _summary(conn, view_id):
    return next(dict(row) for row in presets.list_views(conn) if row['id'] == view_id)


@view_router.get('', response_model=ViewIndex)
def list_saved_views():
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        options = views.filter_options(conn)
        return {'scope': 'household', 'can_manage': not settings.read_only,
                'views': [dict(row) for row in presets.list_views(conn)],
                'accounts': options['accounts'], 'categories': options['filter_categories'],
                'flow_kinds': list(FlowKind)}


@view_router.get('/{view_id}', response_model=ActivityPage | AccountingPage)
def open_saved_view(request: Request, view_id: ViewId, cursor: str = ''):
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute('BEGIN')
        try:
            _, filters = presets.open_view(conn, view_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        # Share both the source-aware query and its accounting-only fallback.
        # Do not serialize the UI context or build a URL from the private filters.
        pages = presets.SavedPages(view_id, request.app.state.activity_preview_key)
        context = _view_context(conn, filters, cursor, saved_pages=pages)
        return {**_page(context, filters, settings.read_only), 'view': _summary(conn, view_id)}


@view_router.post('/preview', response_model=ViewPreview)
def preview_saved_view(request: Request, body: PreviewView):
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        try:
            shown = presets.preview(conn, body.filters, request.app.state.activity_preview_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {'scope': 'household', 'filters': shown.filters, 'labels': shown.labels,
                'confirmation': shown.confirmation}


@contextmanager
def _edit():
    try:
        with engine.write_tx(get_settings().db_path) as conn:
            yield conn
    except presets.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@view_router.post('', response_model=ViewSummary)
def create_saved_view(request: Request, body: CreateView):
    with _edit() as conn:
        view_id = presets.create(conn, body.name, body.filters, body.confirmation,
                                 request.app.state.activity_preview_key)
        return _summary(conn, view_id)


@view_router.post('/{view_id}/rename', response_model=ViewSummary)
def rename_saved_view(view_id: ViewId, body: RenameView):
    with _edit() as conn:
        presets.manage(conn, view_id, body.revision, new_name=body.name)
        return _summary(conn, view_id)


@view_router.post('/{view_id}/delete', response_model=ViewDeleted)
def delete_saved_view(view_id: ViewId, body: DeleteView):
    with _edit() as conn:
        presets.manage(conn, view_id, body.revision)
    return {'id': view_id, 'revision': body.revision, 'deleted': True}


router.include_router(view_router)
