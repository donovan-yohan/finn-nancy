"""Generated trusted-household Activity view lifecycle and filter parity."""
import json
import logging
import re
from html import unescape

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_merchant_knowledge as knowledge
from tests.test_dashboard_drilldown import _category_contributors

ROOT = '/activity/views'
BASE = 'http://household.example.invalid'
ORIGIN = {'Origin': BASE}


@pytest.fixture
def http(app_env):
    from app.web.app import create_app
    return TestClient(create_app(), base_url=BASE, headers=ORIGIN, follow_redirects=False)


def save(http, **filters):
    response = http.post(ROOT, data={'name': 'Generated view', **filters})
    assert response.status_code == 303
    return response.headers['location']


def pages(http, first):
    rows = []
    while True:
        assert first.status_code == 200
        rows.extend(re.findall(r'<details class="tx-row".*?</details>', first.text, re.S))
        more = re.search(r'class="btn btn-outline-secondary load-more"\s+hx-get="([^"]+)"', first.text)
        if not more:
            return rows
        first = http.get(unescape(more[1]))


def test_exact_live_pages_and_shared_management(http, app_env, caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error.requests')
    expected = _category_contributors(app_env)
    filters = dict(q='Generated contributor', category_id='4', account_id='1', flow_kind='purchase',
                   date_from='2026-06-01', date_to='2026-06-30', report_bucket='expense',
                   category_resolution='accepted')
    manual = pages(http, http.get('/activity', params=filters))
    assert [int(re.search(r'id="transaction-(\d+)"', r)[1]) for r in manual] == expected[::-1]
    assert '-$8.00 CAD' in manual[-2] and '-$12.00 CAD' in manual[-2]
    url = save(http, **filters)
    assert pages(http, http.get(url)) == manual
    assert http.get('/activity', params={'q': 'other'}).status_code == 200
    assert pages(http, http.get(url)) == manual
    with engine.read_conn(app_env) as db:
        initial = db.execute('SELECT definition FROM activity_views').fetchone()[0]
    assert json.loads(initial) == filters
    with engine.write_tx(app_env) as db:
        tid = db.execute("""INSERT INTO transactions(account_id,posted_on,description,amount_cents,flow_kind,source)
                         VALUES (1,'2026-06-30','Generated contributor new',-300,'purchase','manual')""").lastrowid
        sid = db.execute('INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,4,-300)', (tid,)).lastrowid
        assert tid is not None and sid is not None
        knowledge.confirm_category(db, descriptor='Generated contributor new', category_id=4,
            scope=knowledge.scope_for_transaction(db, tid), operation_key='new-contributor', actor='operator:test',
            reason='Generated approval', evidence=knowledge.Evidence(transaction_id=tid, transaction_split_id=sid))
    latest = pages(http, http.get(url))
    assert f'transaction-{tid}"' in latest[0] and latest[1:] == manual
    with engine.read_conn(app_env) as db:
        before = [line for line in db.iterdump() if 'activity_views' not in line]
    assert http.post(url+'/rename', data={'revision':'1', 'name':'Household review'}).status_code == 303
    with engine.read_conn(app_env) as db:
        assert db.execute('SELECT definition FROM activity_views').fetchone()[0] == initial
    assert pages(http, http.get(url)) == latest
    for action in ('rename', 'delete'):
        data = {'revision':'1'} | ({'name':'Stale'} if action == 'rename' else {})
        assert http.post(url+'/'+action, data=data).status_code == 409
    assert http.post(url+'/delete', data={'revision':'2'}).status_code == 303
    assert http.get(url).status_code == 404
    with engine.read_conn(app_env) as db:
        assert [line for line in db.iterdump() if 'activity_views' not in line] == before
    logs = ''.join(r.getMessage() for r in caplog.records if r.name=='uvicorn.error.requests')
    assert logs and all(text not in logs for text in (filters['q'], 'Generated view', 'Household review'))


@pytest.mark.parametrize('bad', [{'account_id':'99999'}, {'category_id':'99999'}, {'category_id':'xx'}, {'date_from':'2026-02-29'},
    {'date_from':'yesterday'}, {'date_from':'2026-06-01','date_to':'2025-01-01'}, {'flow_kind':'other'},
    {'semantic_review':'false'}, {'category_resolution':'accepted'}, {'report_bucket':'spend'},
    {'cursor':'2026-01-01:12'}, {'future_filter':''}])
def test_invalid_on_save_and_reopen_without_rows(http, app_env, bad):
    assert http.post(ROOT, data={'name':'invalid', **bad}).status_code == 400
    url = save(http, q='zzzz-generated-absent', semantic_review='1')
    assert 'No matching activity.' in http.get(url).text
    with engine.write_tx(app_env) as db:
        db.execute('UPDATE activity_views SET definition=?', (json.dumps(bad),))
    response = http.get(url)
    assert response.status_code == 409 and 'class="tx-row"' not in response.text
    assert 'role="alert"' in response.text and 'No matching activity.' not in response.text


def test_readonly_origin_and_name_conflicts(http, app_env, monkeypatch):
    url = save(http, q='Synthetic')
    assert http.post(ROOT, data={'name':'GENERATED VIEW', 'q':'different'}).status_code == 409
    assert http.post(ROOT, data={'name':'  '}).status_code == 400
    for route in (ROOT, url+'/rename', url+'/delete'):
        for origin in ('', 'null', 'https://other.invalid'):
            assert http.post(route, headers={'Origin': origin}, data={'name':'other', 'revision':'1'}).status_code == 403
    monkeypatch.setenv('READ_ONLY', 'true'); get_settings.cache_clear()
    page = http.get(url)
    assert page.status_code == 200 and 'Generated view' in page.text
    assert 'action="/activity/views"' not in page.text and '/rename"' not in page.text
    for route in (ROOT, url+'/rename', url+'/delete'):
        assert http.post(route, data={'name':'other', 'revision':'1'}).status_code == 403
    with engine.read_conn(app_env) as db:
        assert tuple(db.execute('SELECT name,revision FROM activity_views').fetchone()) == ('Generated view', 1)

def test_deleted_category_never_rebinds_even_if_id_is_reused(http, app_env):
    # Accounts have a RESTRICT policy history; categories without ledger rows can be deleted.
    with engine.write_tx(app_env) as db:
        key = db.execute("INSERT INTO categories(name,kind) VALUES ('Generated category','expense')").lastrowid
    url = save(http, category_id=str(key))
    assert 'No matching activity.' in http.get(url).text
    with engine.write_tx(app_env) as db:
        db.execute('DELETE FROM categories WHERE id=?', (key,))
    assert http.get(url).status_code == 409
    with engine.write_tx(app_env) as db:
        db.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Different category','expense')", (key,))
    assert http.get(url).status_code == 409
    assert http.post(url+'/delete', data={'revision':'1'}).status_code == 303


def test_unknown_or_duplicate_fields_block_preparation(http):
    for query in ('extra=1','account_id=1&account_id=2','semantic_review=no'):
        assert http.get('/activity/save-view?'+query).status_code == 400
        assert 'formaction="/activity/save-view"' not in http.get('/activity?'+query).text
    response = http.post(ROOT, content='name=One&q=left&q=right',
                         headers={'Content-Type':'application/x-www-form-urlencoded'})
    assert response.status_code == 400

@pytest.mark.parametrize('raw', ['{', '[]', '{"q":"One","q":"Two"}', '{"semantic_review":false}', '{"account_id":""}'])
def test_corrupt_stored_definition_is_not_an_empty_search(http, app_env, raw):
    url = save(http, q='term')
    with engine.write_tx(app_env) as db:
        db.execute('UPDATE activity_views SET definition=?', (raw,))
    response = http.get(url)
    assert response.status_code == 409 and 'class="tx-row"' not in response.text


def test_preparation_and_invalid_keyed_call(http, app_env, monkeypatch):
    page = http.get('/activity/save-view', params={'q':'%_ <sample>', 'account_id':'1', 'category_id':'4',
                    'date_from':'2026-02-01', 'date_to':'2026-02-28', 'category_resolution':'accepted'})
    assert page.status_code == 200
    assert 'Everyone in this household workspace' in page.text
    assert 'Accepted contributions' in page.text and 'Groceries' in page.text
    assert '%_ &lt;sample&gt;' in page.text and '2026-02-28' in page.text
    assert page.headers['cache-control'] == 'no-store'
    monkeypatch.setenv('API_TOKEN', 'synthetic-household-test'); get_settings.cache_clear()
    headers = {'Origin':'null','Authorization':'Bearer invalid'}
    assert http.post(ROOT, headers=headers, data={'name':'Blocked'}).status_code == 401
    headers['Authorization'] = 'Bearer synthetic-household-test'
    assert http.post(ROOT, headers=headers, data={'name':'Keyed view','q':'Generated'}).status_code == 303
    assert 'Keyed view' in http.get('/activity').text
