"""Statement writes require a trusted browser origin or middleware-validated bearer."""
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_statement_reviews
from tests.test_design_evidence import Forms
from tests.test_review import _seed_statement_review
from tests.test_review_api import _get, _path, _snapshot, keyed
from tests.test_statement_reviews import _parsed, _review
from tests.test_statement_workflow import _required_policy
from tests.test_structured_import_api import PREVIEW, ROOT, _upload
from tests.test_structured_imports import _csv

ORIGIN = 'http://127.0.0.1:8080'
TRUSTED = {'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-origin'}
CROSS_SITE = {'Origin': 'https://other.invalid', 'Sec-Fetch-Site': 'cross-site', 'X-FN-Caller': 'api'}
SALE = _csv(('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-10.00', 'CAD', 'posted', 'sale'))


@pytest.fixture
def web(keyed, monkeypatch):
    monkeypatch.delenv('PLAID_ORIGIN', raising=False)
    get_settings.cache_clear()
    with closing(TestClient(keyed.app, base_url=ORIGIN, follow_redirects=False)) as browser:
        yield browser


def _statement(db):
    parsed = _parsed()
    parsed.rows[0].description = 'POS PURCHASE GENERATED SHOP'
    parsed.rows[0].is_pending = False
    doc, review_id = _review(db, parsed)
    with engine.write_tx(db) as conn:
        _required_policy(conn, repo_statement_reviews.get_review(conn, review_id)['account_id'])
    return doc


def _assert_posted(keyed, doc):
    statement = _get(keyed, f'/api/review/statements/{doc}')
    assert statement['review']['review_state'] == 'approved'
    line, = statement['lines']
    assert line['matched_transaction_id'] is not None
    entry = keyed.get(f"/api/finance/transactions/{line['matched_transaction_id']}").raise_for_status().json()
    assert (entry['source_document_id'], entry['flow_kind'], entry['amount_cents']) == (doc, 'purchase', -1000)
    assert [split['amount_cents'] for split in entry['splits']] == [-1000]


def _refused(response):
    assert response.status_code == 403
    assert response.json()['detail'] == 'trusted_origin_required'
    assert response.headers['X-FN-Caller'] == 'web_ui'


@pytest.mark.parametrize('fields', [{}, {'action': 'preview'}, {'action': 'import'}])
def test_cross_site_upload_cannot_save_an_original(web, app_env, tmp_path, fields):
    web.headers.update(CROSS_SITE)
    before = _snapshot(app_env)
    response = _upload(web, SALE, account_id=3, **fields)
    _refused(response)
    assert response.headers['cache-control'] == 'no-store'
    assert _snapshot(app_env) == before
    assert not any(p.is_file() for p in (tmp_path / 'data').rglob('*'))


def test_untrusted_confirm_cannot_consume_an_existing_preview(web, keyed, app_env):
    saved = _upload(keyed, SALE, account_id=3)
    assert saved.status_code == 303
    page = saved.headers['location']
    form = Forms(web.get(page).raise_for_status().text).at(f'{page}/confirm')
    data = {'expected_revision': form['fields']['expected_revision']['value']}
    before = _snapshot(app_env)
    for headers in (CROSS_SITE, {}, {'Origin': 'null'}, {'Origin': ORIGIN, 'Sec-Fetch-Site': 'cross-site'},
                    {'Origin': 'http://other.invalid', 'Host': 'other.invalid'},
                    [('Origin', ORIGIN), ('Origin', ORIGIN)],
                    [('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-origin'), ('Sec-Fetch-Site', 'cross-site')]):
        response = web.post(form['action'], data=data, headers=headers)
        _refused(response)
        assert response.headers['cache-control'] == 'no-store'
    assert _snapshot(app_env) == before


@pytest.mark.parametrize('caller', ['web_ui', 'api'])
def test_authorized_preview_and_confirm_post_the_reviewed_purchase(web, keyed, caller):
    web.headers.update(TRUSTED)
    client = web if caller == 'web_ui' else keyed
    flow = keyed.get('/api/help').raise_for_status().json()['workflows']['import_statement']
    assert flow['start'] == f'GET {ROOT}' and f'POST {PREVIEW}' in flow['operations']
    saved = _upload(client, SALE, account_id=3, action='preview')
    assert saved.status_code == 303 and saved.headers['X-FN-Caller'] == caller
    page = saved.headers['location']
    attempt = int(page.rsplit('/', 1)[1])
    preview = _get(keyed, f'{ROOT}/{attempt}')
    assert preview['can_confirm'] and preview['staged_count'] == 0
    confirm = _path(flow, 'POST /review/import/{import_id}/confirm', import_id=attempt)
    form = Forms(web.get(page).raise_for_status().text).at(confirm)
    revision = int(form['fields']['expected_revision']['value'])
    assert revision == preview['revision']
    response = client.post(confirm, data={'expected_revision': revision})
    assert response.status_code == 303 and response.headers['X-FN-Caller'] == caller
    _assert_posted(keyed, preview['source_document_id'])


def test_statement_approval_refuses_untrusted_invalid_key_and_read_only(web, keyed, app_env, monkeypatch):
    doc = _statement(app_env)
    path = f'/review/statement/{doc}/approve'
    data = {'expected_revision': 1, 'reason': 'Checked generated statement'}
    before = _snapshot(app_env)
    for headers in (CROSS_SITE, {}, {'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-site'}):
        _refused(web.post(path, data=data, headers=headers))
    rejected = web.post(path, data=data, headers={**TRUSTED, 'Authorization': 'Bearer invalid'})
    assert rejected.status_code == 401 and rejected.headers['X-FN-Caller'] == 'api_rejected'
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    for client, headers in ((web, TRUSTED), (keyed, {})):
        response = client.post(path, data=data, headers=headers)
        assert response.status_code == 403 and response.json()['detail'] == 'read_only'
    assert _snapshot(app_env) == before


@pytest.mark.parametrize('caller', ['web_ui', 'api'])
def test_authorized_statement_approval_posts_the_reviewed_purchase(web, keyed, app_env, caller):
    doc = _statement(app_env)
    flow = keyed.get('/api/help').raise_for_status().json()['workflows']['correct_statement']
    detail = _get(keyed, _path(flow, flow['start'], doc_id=doc))
    assert detail['lines'][0]['matched_transaction_id'] is None
    path = _path(flow, 'POST /review/statement/{doc_id}/approve', doc_id=doc)
    form = Forms(web.get(f'/review/statement/{doc}').raise_for_status().text).at(path)
    revision = int(form['fields']['expected_revision']['value'])
    assert revision == detail['review']['revision'] == 1
    client = web if caller == 'web_ui' else keyed
    web.headers.update(TRUSTED)
    response = client.post(path, data={'expected_revision': revision, 'reason': 'Checked generated statement'})
    assert response.status_code == 303 and response.headers['X-FN-Caller'] == caller
    _assert_posted(keyed, doc)


def test_cross_site_cannot_change_or_archive_statement_evidence(web, keyed, app_env):
    doc, extraction = _seed_statement_review(app_env, staged_account_id=1)
    line, = _get(keyed, f'/api/review/statements/{doc}')['lines']
    page = f'/review/statement/{doc}'
    row = f"{page}/row/{line['id']}"
    reason = {'reason': 'Generated correction'}
    edit = {**reason, 'expected_review_revision': 1, 'source_page': 1, 'posted_on': '2026-06-10',
            'description': 'Generated shop', 'amount': '-12.50', 'currency': 'CAD'}
    disposition = {**reason, 'expected_review_revision': 1, 'expected_line_revision': line['review_revision']}
    before = _snapshot(app_env)
    for path, data in (
        (f'/review/{extraction}/approve-statement', {'account_id': 2}),
        (f'{page}/metadata', {**reason, 'expected_revision': 1, 'source_page': 1, 'account_id': 2}),
        (f'{page}/row', edit), (row, {**edit, 'expected_line_revision': line['review_revision']}),
        (f'{row}/exclude', disposition), (f'{page}/archive', reason),
        (f'/review/{extraction}/reject', {}), (f'/review/doc/{doc}/delete', {}),
    ):
        _refused(web.post(path, data=data, headers=CROSS_SITE))
    assert _snapshot(app_env) == before
    assert keyed.post(f'{row}/exclude', data=disposition).status_code == 303
    restore = Forms(web.get(page).raise_for_status().text).at(f'{row}/restore')
    data = {key: field.get('value', '') for key, field in restore['fields'].items()}
    before = _snapshot(app_env)
    _refused(web.post(restore['action'], data={**data, **reason}, headers=CROSS_SITE))
    assert _snapshot(app_env) == before
