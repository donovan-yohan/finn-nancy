"""Generated trusted-household Activity view lifecycle and filter parity."""
import json
import logging
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_merchant_knowledge as knowledge
from tests.test_dashboard_drilldown import _category_contributors
from tests.test_design_nancy import Document

ROOT = '/activity/views'
BASE = 'http://household.example.invalid'
ORIGIN = {'Origin': BASE}


@pytest.fixture
def http(app_env):
    from app.web.app import create_app
    return TestClient(create_app(), base_url=BASE, headers=ORIGIN, follow_redirects=False)


def preview_fields(page, path):
    assert page.status_code == 200
    form = re.search(r'<form [^>]*action="' + re.escape(path) + r'" method="post"[^>]*>(.*?)</form>', page.text, re.S)
    assert form
    return {k: unescape(v) for k, v in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form[1])}


def submission(page, name='Generated view'):
    return {'name': name, **preview_fields(page, ROOT)}


def save(http, **filters):
    page = http.post('/activity/save-view', data=filters)
    response = http.post(ROOT, data=submission(page))
    assert response.status_code == 303
    return response.headers['location']


def continuation(response):
    buttons = [b for b in Document(response.text).root.all('button')
               if 'load-more' in b.attrs.get('class', '').split()]
    if not buttons:
        return None
    button, = buttons
    return button.attrs.get('hx-get')


def pages(http, first):
    rows = []
    while True:
        assert first.status_code == 200
        rows.extend(re.findall(r'<details class="tx-row".*?</details>', first.text, re.S))
        more = continuation(first)
        if not more:
            return rows
        first = http.get(more)


def test_cancel_resumes_verified_manual_rows_without_saving_or_url_search(http, app_env):
    ids = _category_contributors(app_env)
    terms = dict(q='Generated contributor', category_id='4', category_resolution='accepted',
                 date_from='2026-06-01', date_to='2026-06-30')
    shown = http.post('/activity/save-view', data=terms)
    fields = preview_fields(shown, '/activity/resume')
    resumed = http.post('/activity/resume', data=fields)
    assert resumed.status_code == 200 and resumed.headers['cache-control'] == 'no-store'
    manual = pages(http, http.get('/activity', params=terms))
    rows = re.findall(r'<details class="tx-row".*?</details>', resumed.text, re.S)
    assert rows == manual[:50] and len(manual) == len(ids) > 50
    more = re.search(r"""hx-post="/activity/resume" hx-vals='([^']+)'""", resumed.text)
    assert more
    assert http.post('/activity/resume', data=fields | {'q': ''}).status_code == 409
    next_page = json.loads(unescape(more[1]))
    remainder = http.post('/activity/resume', data=next_page)
    assert re.findall(r'<details class="tx-row".*?</details>', remainder.text, re.S) == manual[50:]
    with engine.write_tx(app_env) as db:
        db.execute("UPDATE categories SET name='Generated new label' WHERE id=4")
    refused = http.post('/activity/resume', data=next_page)
    assert refused.status_code == 409 and 'class="tx-row"' not in refused.text
    assert not re.search(r'(?:href|hx-get|action)="[^"]*[?&]q=', resumed.text)
    assert http.post('/activity/resume', data=fields | {'next': 'https://other.invalid'}).status_code == 400
    assert http.post('/activity/resume', data=fields | {'cursor': 'invalid'}).status_code == 400
    with engine.read_conn(app_env) as db:
        assert db.execute('SELECT COUNT(*) FROM activity_views').fetchone()[0] == 0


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


def test_append_reads_split_amount_from_reference_validation_snapshot(http, app_env, monkeypatch):
    from app.db import repo_activity_views as presets

    ids = _category_contributors(app_env)
    filters = dict(category_id='4', category_resolution='accepted', q='Generated contributor')
    url = save(http, **filters)
    more = continuation(http.get(url))
    assert more is not None
    original_open = presets.open_view

    def concurrent_writer(conn, view_id):
        checked = original_open(conn, view_id)
        # Commit from a different connection after validation, before the page SELECT.
        with engine.write_tx(app_env) as writer:
            writer.execute('DELETE FROM activity_views WHERE id=?', (view_id,))
            writer.execute('UPDATE transaction_splits SET amount_cents=CASE category_id WHEN 4 THEN -700 ELSE -500 END '
                           'WHERE transaction_id=?', (ids[1],))
        return checked

    monkeypatch.setattr(presets, 'open_view', concurrent_writer)
    page = http.get(more)
    assert page.status_code == 200 and 'Category contribution -$8.00 CAD' in page.text
    assert 'Category contribution -$7.00 CAD' not in page.text
    assert http.get(more).status_code == 404
    manual = pages(http, http.get('/activity', params=filters))
    assert 'Category contribution -$7.00 CAD' in manual[-2]


@pytest.mark.parametrize('retirement', ['deleted', 'unsupported', 'reused'])
def test_each_generated_continuation_reopens_current_view(http, app_env, retirement):
    with engine.write_tx(app_env) as db:
        category = db.execute("INSERT INTO categories(name,kind) VALUES ('Generated scope','expense')").lastrowid
        for i in range(102):
            tid = db.execute("""INSERT INTO transactions(account_id,posted_on,description,amount_cents,flow_kind,source,external_id)
                             VALUES (1,'2026-06-15',?,-100,'purchase','sample',?)""", (f'Generated multi {i}', f'multi-{i}')).lastrowid
            db.execute('INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,?,-100)',
                       (tid, category))
    url = save(http, q='Generated multi', category_id=str(category), date_to='2026-06-30')
    page = http.get(url)
    for _ in range(2):
        assert page.text.count('class="tx-row"') == 50
        more = continuation(page)
        assert more and urlsplit(more).path == url and parse_qs(urlsplit(more).query).keys() == {'cursor'}
        page = http.get(more)
    assert page.text.count('class="tx-row"') == 2
    assert http.get(more + '&category_id=1').status_code == 400
    with engine.write_tx(app_env) as db:
        if retirement == 'deleted':
            db.execute('DELETE FROM activity_views')
        elif retirement == 'unsupported':
            db.execute("UPDATE activity_views SET definition=?", (json.dumps({'future': '1'}),))
        else:
            db.execute('UPDATE transaction_splits SET category_id=4 WHERE category_id=?', (category,))
            db.execute('DELETE FROM categories WHERE id=?', (category,))
            db.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Generated scope','expense')", (category,))
            db.execute("UPDATE transaction_splits SET category_id=? WHERE transaction_id IN "
                       "(SELECT id FROM transactions WHERE description LIKE 'Generated multi %')", (category,))
    refused = http.get(more)
    assert refused.status_code == (404 if retirement == 'deleted' else 409)
    assert 'class="tx-row"' not in refused.text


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
    fields = submission(http.post('/activity/save-view', data={'q':'different'}), name='GENERATED VIEW')
    duplicate = http.post(ROOT, data=fields)
    assert duplicate.status_code == 409 and 'already has that name' in duplicate.text
    assert http.post(ROOT, data=fields | {'name':'  '}).status_code == 400
    for route in ('/activity/save-view', '/activity/resume', ROOT, url+'/rename', url+'/delete'):
        for origin in ('', 'null', 'https://other.invalid'):
            assert http.post(route, headers={'Origin': origin}, data={'name':'other', 'revision':'1'}).status_code == 403
    monkeypatch.setenv('READ_ONLY', 'true'); get_settings.cache_clear()
    page = http.get(url)
    assert page.status_code == 200 and 'Generated view' in page.text
    assert 'formaction="/activity/save-view"' not in page.text and '/rename"' not in page.text
    for route in ('/activity/save-view', '/activity/resume', ROOT, url+'/rename', url+'/delete'):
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


@pytest.mark.parametrize('replacement', ['identical', 'different_id', 'renamed', 'deleted', 'other_account'])
def test_confirmation_requires_original_reference_and_fresh_preview(http, app_env, replacement):
    with engine.write_tx(app_env) as db:
        category = db.execute("INSERT INTO categories(name,kind) VALUES ('Generated chosen','expense')").lastrowid
        assert category is not None
        accounts = [db.execute("INSERT INTO accounts(name,kind) VALUES ('Generated twin','cash')").lastrowid
                    for _ in range(2)]
    filters = {'account_id': str(accounts[0]), 'category_id': str(category)}
    page = http.post('/activity/save-view', data=filters)
    assert 'Generated chosen' in page.text and 'Generated twin' in page.text
    confirmation = submission(page)
    with engine.write_tx(app_env) as db:
        if replacement == 'other_account':
            confirmation['account_id'] = str(accounts[1])
        elif replacement == 'renamed':
            db.execute("UPDATE accounts SET name='Generated renamed' WHERE id=?", (accounts[0],))
        else:
            db.execute('DELETE FROM categories WHERE id=?', (category,))
            if replacement != 'deleted':
                key = category if replacement == 'identical' else category + 1
                db.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Generated chosen','expense')", (key,))
                if replacement == 'different_id':
                    confirmation['category_id'] = str(key)
    resumed = http.post('/activity/resume', data={k: v for k, v in confirmation.items() if k != 'name'})
    assert resumed.status_code == 409 and 'class="tx-row"' not in resumed.text
    refused = http.post(ROOT, data=confirmation)
    assert refused.status_code == 409 and 'fresh preview' in refused.text
    assert 'action="/activity/views"' not in refused.text
    with engine.read_conn(app_env) as db:
        assert db.execute('SELECT count(*) FROM activity_views').fetchone()[0] == 0
    if replacement != 'deleted':
        current = {key: confirmation[key] for key in filters}
        assert http.get(save(http, **current)).status_code == 200


def test_unknown_or_duplicate_fields_block_preparation(http):
    for query in ('extra=1','account_id=1&account_id=2','semantic_review=no'):
        assert http.post('/activity/save-view', content=query,
                         headers={'Content-Type':'application/x-www-form-urlencoded'}).status_code == 400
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
    page = http.post('/activity/save-view', data={'q':'%_ <sample>', 'account_id':'1', 'category_id':'4',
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
    assert http.post(ROOT, headers=headers, data={'name':'Keyed view','q':'Generated'}).status_code == 409
    keyed = http.post('/activity/save-view', headers=headers, data={'q':'Generated'})
    assert http.post(ROOT, headers=headers, data=submission(keyed, name='Keyed view')).status_code == 303
    assert 'Keyed view' in http.get('/activity').text


def test_open_and_cancel_keep_live_and_native_filters_on_private_post(http, app_env, caplog):
    from html.parser import HTMLParser
    from urllib.parse import parse_qs, urlsplit

    caplog.set_level(logging.INFO, logger='uvicorn.error.requests')
    _category_contributors(app_env)
    term = 'gEnErAtEd CoNtRiBuToR'
    scope = {'q': term, 'date_from': '2026-06-01', 'date_to': '2026-06-30'}
    opened = save(http, **scope)

    class Controls(HTMLParser):
        def __init__(self, body):
            super().__init__()
            self.form = {}
            self.modes = {}
            self.feed(body)

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if tag == 'form' and attributes.get('id') == 'activity-filters':
                self.form = attributes
            if tag == 'button' and attributes.get('name') == 'selection':
                self.modes[attributes['value']] = attributes

    private_requests = []
    def dispatch(path, body, *, hx=False):
        assert not parse_qs(urlsplit(path).query).keys() - {'view', 'selection'}
        assert term not in path
        response = http.post(path, data=body, headers={'HX-Request': 'true'} if hx else {})
        private_requests.append(response)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert 'location' not in response.headers
        return response

    preview = http.post('/activity/save-view', data=scope)
    cancelled = http.post('/activity/resume', data=preview_fields(preview, '/activity/resume'))
    for start in (http.get(opened), cancelled):
        first = Controls(start.text)
        assert first.form['method'] == 'post'
        assert first.form['action'] == first.form['hx-post'] and 'hx-get' not in first.form
        assert 'submit' not in first.form['hx-trigger']  # Apply and mode use native POST.
        assert first.form['action'].startswith('/activity/filter')
        assert all(mode['formaction'].startswith('/activity/filter') for mode in first.modes.values())
        assert len(re.findall('class="tx-row"', start.text)) == 50
        confirmed = dispatch(first.modes['confirmed']['formaction'], scope | {'selection': 'confirmed'})
        current = Controls(confirmed.text)
        assert current.modes['confirmed']['aria-current'] == 'true'
        assert current.form['action'].endswith('selection=confirmed')
        all_page = dispatch(current.modes['all']['formaction'], scope | {'selection': 'all'})
        assert Controls(all_page.text).modes['all']['aria-current'] == 'true'
        assert len(re.findall('class="tx-row"', all_page.text)) == 50
        if start.request.method == 'GET':
            assert 'id="opened-view"' in confirmed.text and 'id="opened-view"' in all_page.text
        narrower = scope | {'q': term, 'date_from': '2026-06-02'}
        live = dispatch(first.form['hx-post'], narrower, hx=True)
        assert '<html' not in live.text and len(re.findall('class="tx-row"', live.text)) == 50
        next_page = re.search(r"""hx-post="/activity/resume" hx-vals='([^']+)'""", live.text)
        assert next_page
        cursor_fields = json.loads(unescape(next_page[1]))
        assert cursor_fields['date_from'] == '2026-06-02'
        assert http.post('/activity/resume', data=cursor_fields | {'date_from': '2026-06-01'}).status_code == 409
        assert http.post('/activity/resume', data=cursor_fields).status_code == 200
        applied = dispatch(first.form['action'], narrower)
        assert '<html' in applied.text and 'id="opened-view"' not in applied.text
        assert 'value="2026-06-02"' in applied.text
        assert 'hx-get="/transactions"' not in applied.text
    with engine.read_conn(app_env) as db:
        assert json.loads(db.execute('SELECT definition FROM activity_views').fetchone()[0]) == scope
        assert db.execute('SELECT COUNT(*) FROM activity_views').fetchone()[0] == 1
    for bad in ('?q=leak', '?view=malformed', '?selection=all&selection=confirmed'):
        assert http.post('/activity/filter'+bad, data=scope).status_code == 400
    assert http.post('/activity/filter', data=scope | {'cursor': '2026-06-06:1'}).status_code == 400
    assert http.post('/activity/filter', data=scope, headers={'Origin':'https://other.invalid'}).status_code == 403
    assert http.get('/activity/filter').status_code == 405
    logs = ''.join(record.getMessage() for record in caplog.records if record.name == 'uvicorn.error.requests')
    assert private_requests and '"route":"/activity/filter"' in logs and term not in logs
    public = Controls(http.get('/activity', params={'q':'Generated'}).text)
    assert public.form.get('method') == 'get' and public.form.get('hx-get') == '/transactions'
