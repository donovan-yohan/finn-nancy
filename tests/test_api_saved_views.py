"""Generated, keyed household views. HTML is never an input to the agent."""
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine
from tests.test_activity_sources import _document
from tests.test_dashboard_drilldown import _category_contributors
from tests.test_transaction_first import _ledger, _statement


@pytest.fixture
def agent(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('API_TOKEN', 'synthetic-views-key')
    get_settings.cache_clear()
    from app.web.app import create_app

    client = TestClient(create_app(), headers={'Authorization': 'Bearer synthetic-views-key'},
                        follow_redirects=False)
    try:
        guide = client.get('/api/help').json()
        workflow = guide['workflows']['saved_views']
        assert workflow['interface'] == 'json'
        method, root = workflow['start'].split()
        assert method == 'GET' and root == '/api/activity/views'
        for op in (f'GET {root}', f'POST {root}/preview', f'POST {root}', f'GET {root}/{{view_id}}',
                   f'POST {root}/{{view_id}}/rename', f'POST {root}/{{view_id}}/delete'):
            assert workflow['operations'][op]
        yield client, root
    finally:
        client.close()


def _ok(response):
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-fn-caller'] == 'api'
    return response.json()


def _preview(client, root, filters):
    shown = _ok(client.post(root + '/preview', json={'filters': filters}))
    assert shown['scope'] == 'household'
    assert len(shown['confirmation']) == 64
    return {'filters': shown['filters'], 'confirmation': shown['confirmation']}


def test_household_lifecycle_from_help(agent, app_env, caplog):
    client, root = agent
    caplog.set_level(logging.INFO, logger='uvicorn.error.requests')
    ids = _category_contributors(app_env)
    before = _snapshot(app_env)
    index = _ok(client.get(root))
    assert index['scope'] == 'household' and index['can_manage'] and index['views'] == []
    assert 'purchase' in index['flow_kinds']
    account = next(a for a in index['accounts'] if a['id'] == 1)
    category = next(c for c in index['categories'] if c['id'] == 4)
    filters = {'q': 'Generated contributor', 'account_id': str(account['id']),
               'category_id': str(category['id']), 'category_resolution': 'accepted',
               'report_bucket': 'expense', 'flow_kind': 'purchase',
               'date_from': '2026-06-01', 'date_to': '2026-06-30'}
    shown = _ok(client.post(root + '/preview', json={'filters': filters | {'q': '  ' + filters['q']}}))
    assert shown['scope'] == 'household' and shown['filters'] == filters
    assert shown['labels'] == {'account_id': account['name'], 'category_id': category['name']}
    assert _ok(client.get(root)) == index
    create = {'name': 'Generated shared', 'filters': shown['filters'], 'confirmation': shown['confirmation']}
    saved = _ok(client.post(root, json=create))
    assert saved == {'id': saved['id'], 'name': create['name'], 'revision': 1}
    assert _ok(client.get(root))['views'] == [saved]
    url = root + '/' + saved['id']
    ui = TestClient(client.app)
    try:
        page = _ok(client.get(url))
        assert page['view'] == saved and page['filters'] == filters
        assert page['projection'] == 'accounting'
        browser = ui.get('/activity/views/' + saved['id'])
        assert browser.status_code == 200 and saved['name'] in browser.text
        context = getattr(browser, 'context')
        assert context['opened_view'] == saved['name']
        assert context['transactions'] == page['rows']
        assert context['next_cursor'] == page['next_cursor']
        assert len(page['rows']) == 50 and page['next_cursor']
        tail = _ok(client.get(url, params={'cursor': page['next_cursor']}))
        assert tail['next_cursor'] == '' and tail['filters'] == filters
        rows = page['rows'] + tail['rows']
        assert [r['id'] for r in rows] == ids[::-1]
        assert (rows[-2]['accepted_category_amount_cents'], rows[-2]['amount_cents']) == (-800, -1200)
        renamed = _ok(client.post(url + '/rename', json={'revision': 1, 'name': 'Generated renamed'}))
        assert renamed == saved | {'name': 'Generated renamed', 'revision': 2}
        assert _ok(client.get(url)) == page | {'view': renamed}
        assert getattr(ui.get('/activity/views/' + saved['id']), 'context')['opened_view'] == renamed['name']
        for action, extra in [('rename', {'name': 'Stale'}), ('delete', {})]:
            assert client.post(url + '/' + action, json={'revision': 1, **extra}).status_code == 409
        assert _ok(client.get(root))['views'] == [renamed]
        deleted = _ok(client.post(url + '/delete', json={'revision': renamed['revision']}))
        assert deleted == {'id': saved['id'], 'revision': 2, 'deleted': True}
        assert _ok(client.get(root)) == index
        assert client.get(url).status_code == ui.get('/activity/views/' + saved['id']).status_code == 404
    finally:
        ui.close()
    assert _snapshot(app_env) == before
    logs = ''.join(r.getMessage() for r in caplog.records if r.name == 'uvicorn.error.requests')
    assert logs and all(t not in logs for t in (filters['q'], saved['name'], renamed['name'], shown['confirmation']))


def _snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def test_saved_ledger_row_preserves_the_download_pin(agent, app_env):
    client, root = agent
    with engine.write_tx(app_env) as conn:
        ledger = _ledger(conn, '10', 'Generated pinned view', -325)
        original = _document(conn, Path(get_settings().data_dir), 'receipt', 'Generated.txt', 'Generated saved original')
        conn.execute('UPDATE transactions SET source_document_id=? WHERE id=?', (original, ledger.split(':')[1]))
    proof = _preview(client, root, {'q': 'Generated pinned view'})
    saved = _ok(client.post(root, json={**proof, 'name': 'Generated pin'}))
    row, = _ok(client.get(root + '/' + saved['id']))['rows']
    doc, = row['originals']
    assert doc['original_href'].startswith(f'/review/doc/{original}/file?original=')
    assert client.get(doc['original_href']).content == b'Generated saved original'


def test_live_activity_statement_cursor_and_read_only(agent, app_env, monkeypatch):
    client, root = agent
    with engine.write_tx(app_env) as conn:
        staged = [_statement(conn, '11', f'POS PURCHASE Generated orchard {i}', -250, flow='purchase')
                  for i in range(51)]
        ledger = _ledger(conn, '10', 'Generated orchard posted', -325)
        _statement(conn, '12', 'Generated unrelated', -100)
        _statement(conn, '13', 'Generated orchard outside', -100)
    filters = {'q': 'Generated orchard', 'date_to': '2026-06-12'}
    proof = _preview(client, root, filters)
    create = {**proof, 'name': 'Generated mixed'}
    saved = _ok(client.post(root, json=create))
    url = root + '/' + saved['id']
    page = _ok(client.get(url))
    assert page['projection'] == 'activity' and page['filters'] == filters
    assert page['next_cursor']
    for definition, name in ((filters, 'Other activity'), ({'report_bucket': 'expense'}, 'Accounting')):
        another = _ok(client.post(root, json={**_preview(client, root, definition), 'name': name}))
        for prefix in (root, '/activity/views'):
            other = prefix + '/' + another['id']
            for invalid in (page['next_cursor'], '2026-06-11:' + staged[1]):
                assert client.get(other, params={'cursor': invalid}).status_code == 400
    assert client.get(url, params={'cursor': page['next_cursor'] + '1'}).status_code == 400
    assert page['rows'][0]['can_review']
    assert page['rows'][0]['source_refs'][0]['original_href'] is None
    tail = _ok(client.get(url, params={'cursor': page['next_cursor']}))
    assert not tail['next_cursor']
    rows = page['rows'] + tail['rows']
    assert [r['activity_id'] for r in rows] == [*reversed(staged), ledger]
    assert page['spending_cents'] == tail['spending_cents'] == 51 * 250 + 325
    assert page['contributor_count'] == len(rows)
    assert rows[-1]['amount_cents'] == -325 and rows[-1]['revision']
    for cursor, expected in [('', page), (page['next_cursor'], tail)]:
        ui = client.get('/activity/views/' + saved['id'], params={'cursor': cursor} if cursor else {})
        assert ui.status_code == 200
        context = getattr(ui, 'context')
        assert context['transactions'] == expected['rows'] and context['next_cursor'] == expected['next_cursor']
    for query in ('cursor=bad', 'cursor=', 'cursor=2026-06-11:1&cursor=2026-06-11:2', 'mode=confirmed'):
        assert client.get(url + '?' + query).status_code == 400
    with engine.write_tx(app_env) as conn:
        newest = _statement(conn, '12', 'Generated orchard new', -123, pending=1)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = _snapshot(app_env)
    assert not _ok(client.get(root))['can_manage']
    current = _ok(client.get(url))
    assert current['rows'][0]['activity_id'] == newest
    assert not any(row['can_review'] for row in current['rows'])
    assert current['spending_cents'] == page['spending_cents']
    for path, body in [(root + '/preview', {'filters': filters}), (root, create | {'name': 'Other'}),
                       (url + '/rename', {'revision': 1, 'name': 'Other'}), (url + '/delete', {'revision': 1})]:
        assert client.post(path, json=body).status_code == 403
    assert _snapshot(app_env) == before


def test_preview_and_saved_definition_do_not_rebind(agent, app_env):
    client, root = agent
    with engine.write_tx(app_env) as conn:
        category = conn.execute("INSERT INTO categories(name,kind) VALUES ('Generated twin','expense')").lastrowid
    filters = {'category_id': str(category), 'q': 'Private search'}
    proof = _preview(client, root, filters)
    create = {**proof, 'name': 'Generated twin'}
    for tamper in ({'filters': {}}, {'confirmation': '0' * 64}, {'filters': filters | {'q': 'Different'}}):
        assert client.post(root, json=create | tamper).status_code == 409
    assert not _ok(client.get(root))['views']
    saved = _ok(client.post(root, json=create))
    url = root + '/' + saved['id']
    assert _ok(client.get(url))['rows'] == []
    assert client.post(root, json=create | {'name': 'GENERATED TWIN'}).status_code == 409
    with engine.write_tx(app_env) as conn:
        conn.execute('DELETE FROM categories WHERE id=?', (category,))
        conn.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Generated twin','expense')", (category,))
    assert client.post(root, json=create | {'name': 'Different name'}).status_code == 409
    assert client.get(url).status_code == 409
    assert _ok(client.get(root))['views'] == [saved]
    current = _preview(client, root, filters)
    assert current['confirmation'] != proof['confirmation']
    assert _ok(client.post(root, json=current | {'name': 'Different name'}))['id'] != saved['id']
    assert _ok(client.post(url + '/delete', json={'revision': 1}))['deleted']


def test_key_and_narrow_inputs_required(agent, app_env):
    client, root = agent
    public = TestClient(client.app)
    try:
        assert public.get(root).status_code == 401
        assert public.post(root + '/preview', json={'filters': {}}).status_code == 401
    finally:
        public.close()
    proof = _preview(client, root, {'q': 'Private term'})
    create = {**proof, 'name': 'Private name'}
    saved = _ok(client.post(root, json=create))
    url = root + '/' + saved['id']
    before = _snapshot(app_env)
    assert client.get(url, headers={'Authorization': 'Bearer bad'}).status_code == 401
    assert client.post(root + '/preview', data={'q': 'Private term'}).status_code == 415
    for key, value in [('cursor', 'x'), ('month', '2026-06'), ('account_id', 1), ('q', None),
                       ('semantic_review', True), ('mode', 'confirmed'), ('category_id', ['1'])]:
        response = client.post(root + '/preview', json={'filters': {'q': 'Private term', key: value}})
        assert response.status_code == 422 and 'Private term' not in response.text
    for bad in ({'category_resolution': 'accepted'}, {'date_from': '2026-02-29'}, {'account_id': '999999'}):
        assert client.post(root + '/preview', json={'filters': bad}).status_code == 400
    repeated = client.post(root + '/preview', content='{"filters":{"q":"Private term","q":"other"}}',
                           headers={'Content-Type': 'application/json'})
    assert repeated.status_code == 422 and 'Private term' not in repeated.text
    for payload in ({'filters': {}, 'name': 'Missing'}, create | {'scope': 'private'}):
        assert client.post(root, json=payload).status_code == 422
    for payload in ({'revision': True}, {'revision': '1'}, {'revision': 1, 'name': 'Not a deletion'}):
        assert client.post(url + '/delete', json=payload).status_code == 422
    assert client.post(url + '/rename', json={'revision': 1, 'name': None}).status_code == 422
    assert _snapshot(app_env) == before


def test_signatures_shared_with_browser_but_not_a_new_server(agent, app_env):
    client, root = agent
    filters = {'account_id': '1', 'semantic_review': '1'}
    proof = _preview(client, root, filters)
    from app.web.app import create_app

    restarted = TestClient(create_app(), headers=client.headers)
    try:
        assert restarted.post(root, json={**proof, 'name': 'Changed key'}).status_code == 409
    finally:
        restarted.close()
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE accounts SET name='Generated changed' WHERE id=1")
    assert client.post(root, json={**proof, 'name': 'Stale label'}).status_code == 409
    assert not _ok(client.get(root))['views']
    fresh = _preview(client, root, filters)
    ui = TestClient(client.app, base_url='http://localhost', follow_redirects=False,
                    headers={'Origin': 'http://localhost'})
    try:
        response = ui.post('/activity/views', data={**filters, 'confirmation': fresh['confirmation'],
                                                   'name': 'Browser shared'})
        assert response.status_code == 303
        view_id = response.headers['location'].split('/')[-1]
        page = _ok(client.get(root + '/' + view_id))
        assert page['view'] == {'id': view_id, 'name': 'Browser shared', 'revision': 1}
        assert page['filters'] == filters and page['projection'] == 'accounting'
    finally:
        ui.close()
