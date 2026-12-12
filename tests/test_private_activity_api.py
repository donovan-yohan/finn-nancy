"""Private Activity reads through the agent and browser on generated data."""
import logging
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine
from tests.test_activity_sources import _document
from tests.test_api_saved_views import _ok, _preview, _snapshot, agent  # noqa: F401
from tests.test_dashboard_drilldown import _category_contributors
from tests.test_transaction_first import _command, _ledger, _statement


SEARCH = '/api/activity/search'


def _pages(client, filters, selection='all'):
    body = {'filters': filters, 'selection': selection}
    browser = TestClient(client.app, base_url='http://localhost', headers={'Origin': 'http://localhost'})
    try:
        ui = browser.post('/activity/filter', data={**filters, 'selection': selection})
        for _ in range(2):
            assert ui.status_code == 200
            context = getattr(ui, 'context')
            response = client.post(SEARCH, json=body)
            page = _ok(response)
            assert not response.request.url.query and 'location' not in response.headers
            assert page['filters'] == filters and page['selection'] == selection
            assert not {'view', 'confirmation', 'continuation', 'resume_fields'} & page.keys()
            assert page['rows'] == context['transactions']
            yield page
            if not page['next_cursor']:
                assert not context['next_cursor']
                return
            assert page['next_cursor'] != context['next_cursor']
            body['cursor'] = page['next_cursor']
            ui = browser.post('/activity/resume', data=context['resume_fields'])
        raise AssertionError('Expected end of generated selection')
    finally:
        browser.close()


def test_unsaved_source_pages_match_private_browser(agent, app_env, caplog):
    client, root = agent
    caplog.set_level(logging.INFO, logger='uvicorn.error.requests')
    with engine.write_tx(app_env) as conn:
        staged = [_statement(conn, '11', f'POS PURCHASE Generated maple {i}', -250, flow='purchase')
                  for i in range(51)]
        ledger = _ledger(conn, '10', 'Generated maple posted', -325)
        _statement(conn, '11', 'Generated unrelated', -125)
        _statement(conn, '12', 'Generated maple outside', -125)
        data = Path(get_settings().data_dir)
        receipt = _document(conn, data, 'receipt', 'Generated.txt', 'Generated receipt bytes')
        statement = _document(conn, data, 'statement', 'Generated.csv', 'Generated statement bytes')
        conn.execute('UPDATE transactions SET source_document_id=? WHERE id=?', (receipt, ledger.split(':')[1]))
        conn.execute('UPDATE statement_lines SET source_document_id=? WHERE id=?', (statement, staged[0].split(':')[1]))
    before = _snapshot(app_env)
    filters = {'q': 'Generated maple', 'date_to': '2026-06-11'}
    first, last = _pages(client, filters)
    assert first['projection'] == last['projection'] == 'activity'
    assert first['spending_cents'] == last['spending_cents'] == 51 * 250 + 325
    assert first['contributor_count'] == last['contributor_count'] == 52
    rows = first['rows'] + last['rows']
    assert [row['activity_id'] for row in rows] == [*reversed(staged), ledger]
    for row in rows:
        ref, = row['source_refs']
        assert f"{ref['kind']}:{ref['id']}" == row['activity_id']
        assert ref['kind'] == row['source_kind'] and ref['id'] == row['id']
    assert rows[0]['source_refs'][0]['original_href'] is None
    for doc_id, link, content in (
        (receipt, rows[-1]['originals'][0]['original_href'], b'Generated receipt bytes'),
        (statement, rows[-2]['source_refs'][0]['original_href'], b'Generated statement bytes'),
    ):
        assert link.startswith(f'/review/doc/{doc_id}/file?original=')
        assert client.get(link).content == content
    assert _ok(client.get(root))['views'] == []
    assert _snapshot(app_env) == before
    guide = client.get('/api/help').json()['workflows']['saved_views']
    assert 'next_cursor' in guide['operations'][f'POST {SEARCH}']
    logs = ''.join(r.getMessage() for r in caplog.records if r.name == 'uvicorn.error.requests')
    assert SEARCH in logs and all(t not in logs for t in (filters['q'], first['next_cursor'], 'original='))


def _refused(response, status, *private):
    assert response.status_code == status
    assert response.headers['cache-control'] == 'no-store'
    assert 'location' not in response.headers
    assert set(response.json()) == {'detail'}
    assert all(value not in response.text for value in private)


def test_private_selections_follow_current_source_reviews(agent, app_env):
    client, _ = agent
    with engine.write_tx(app_env) as conn:
        ids = [_ledger(conn, '14', f'Generated selection {i}', -110) for i in range(3)]
    filters = {'q': 'Generated selection'}
    initial = _ok(client.post(SEARCH, json={'filters': filters}))
    by_id = {row['activity_id']: row for row in initial['rows']}
    for identity, action in zip(ids, ('recognize', 'flag', 'wrong'), strict=True):
        _ok(_command(client, by_id[identity], action, f'generated:{action}', headers={}))
    before = _snapshot(app_env)
    for identity, selection in zip(ids, ('confirmed', 'flagged', 'wrong'), strict=True):
        page, = _pages(client, filters, selection)
        row, = page['rows']
        assert row['activity_id'] == identity and row[selection] and row['review_event_id']
        assert page['spending_cents'] == (0 if selection == 'wrong' else 110)
    assert _snapshot(app_env) == before


def test_accounting_pages_and_cursor_scope(agent, app_env, monkeypatch):
    client, root = agent
    ids = _category_contributors(app_env)
    with engine.write_tx(app_env) as conn:
        receipt = _document(conn, Path(get_settings().data_dir), 'receipt', 'Generated.txt', 'Generated split')
        conn.execute('UPDATE transactions SET source_document_id=? WHERE id=?', (receipt, ids[1]))
    common = {'q': 'Generated contributor', 'category_id': '4', 'account_id': '1'}
    filters = {**common, 'report_bucket': 'expense', 'category_resolution': 'accepted'}
    saved = _ok(client.post(root, json={**_preview(client, root, filters), 'name': 'Generated existing'}))
    saved_cursor = _ok(client.get(root + '/' + saved['id']))['next_cursor']
    before = _snapshot(app_env)
    first, tail = _pages(client, filters)
    assert first['projection'] == tail['projection'] == 'accounting'
    assert 'spending_cents' not in first
    rows = first['rows'] + tail['rows']
    assert [row['id'] for row in rows] == ids[::-1]
    row = rows[-2]
    assert (row['amount_cents'], row['accepted_category_amount_cents']) == (-1200, -800)
    doc, = row['originals']
    assert doc['id'] == receipt and client.get(doc['original_href']).content == b'Generated split'
    activity = _ok(client.post(SEARCH, json={'filters': common}))
    assert activity['projection'] == 'activity'
    cursor = first['next_cursor']
    other = activity['next_cursor']
    assert cursor and other and saved_cursor
    for scope, position in (
        (common, cursor), (filters, other), (filters, saved_cursor),
        (filters, cursor.split('.')[0]), (filters, cursor + '0'),
        (filters | {'date_from': '2026-06-01'}, cursor),
        (common | {'q': common['q'].upper()}, other),
    ):
        response = client.post(SEARCH, json={'filters': scope, 'cursor': position})
        _refused(response, 400, scope['q'], position)
    for selection in ('confirmed', 'flagged', 'wrong'):
        response = client.post(SEARCH, json={'filters': common, 'selection': selection, 'cursor': other})
        _refused(response, 400, common['q'], other)
        empty, = _pages(client, common, selection)
        assert empty['rows'] == []
    _refused(client.post(SEARCH, json={'filters': filters, 'selection': 'flagged'}), 400, filters['q'])
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert not _ok(client.get(root))['can_manage']
    assert _ok(client.post(SEARCH, json={'filters': filters, 'cursor': cursor})) == tail
    assert any(row['can_review'] for row in activity['rows'])
    for position in ('', other):
        readonly = _ok(client.post(SEARCH, json={'filters': common, 'cursor': position}))
        assert readonly['rows'] and not any(row['can_review'] for row in readonly['rows'])
    assert client.post(root + '/preview', json={'filters': common}).status_code == 403
    assert _snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE accounts SET name='Generated revised' WHERE id=1")
    _refused(client.post(SEARCH, json={'filters': filters, 'cursor': cursor}), 400, cursor, filters['q'])
    fresh = _ok(client.post(SEARCH, json={'filters': filters}))['next_cursor']
    assert fresh and fresh != cursor
    from app.web.app import create_app

    restarted = TestClient(create_app(), headers=client.headers)
    try:
        _refused(restarted.post(SEARCH, json={'filters': filters, 'cursor': fresh}), 400, fresh, filters['q'])
        assert _ok(restarted.post(SEARCH, json={'filters': filters}))['next_cursor'] != fresh
    finally:
        restarted.close()


def test_queries_require_private_bounded_keyed_json(agent, app_env):
    client, _ = agent
    private = 'Generated private term'
    body = {'filters': {'q': private}}
    before = _snapshot(app_env)
    public = TestClient(client.app)
    try:
        assert public.post(SEARCH, json=body).status_code == 401
        assert public.post(SEARCH, headers={'Authorization': 'Bearer invalid'}, json=body).status_code == 401
    finally:
        public.close()
    assert client.get(SEARCH).status_code == 405
    _refused(client.post(SEARCH + '?cursor=invalid', json=body), 422, private)
    _refused(client.post(SEARCH, data={'q': private}), 415, private)
    for status, content in (
        (413, ' ' * 16384 + '{}'),
        (422, '{"filters":{"q":"Generated private term","q":"other"}}'),
        (422, '{"filters":{"q":"Generated private term"},"cursor":"a","cursor":"b"}'),
    ):
        _refused(client.post(SEARCH, content=content, headers={'Content-Type': 'application/json'}), status, private)
    for extra in ({'name': private}, {'confirmation': private}, {'selection': 'invalid'}, {'cursor': True},
                  {'filters': {'q': private, 'cursor': ''}}, {'filters': {'account_id': 1, 'q': private}}):
        _refused(client.post(SEARCH, json=body | extra), 422, private)
    for invalid in ({'date_from': '2026-02-29'}, {'category_resolution': 'accepted'}, {'category_id': '999999'}):
        _refused(client.post(SEARCH, json={'filters': {**invalid, 'q': private}}), 400, private)
    assert _ok(client.post(SEARCH, json=body))['rows'] == []
    assert _snapshot(app_env) == before
