"""Explicit one-step structured intake, through the existing multipart form."""
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_close
from tests.test_budget_phone_browser import _browser
from tests.test_design_capture import Elements
from tests.test_preview_recovery import RECOVER, _fields, _lookup, _preview
from tests.test_structured_import_api import CSV, PREVIEW, ROOT, _id, _json, _snapshot, _upload, client
from tests.test_structured_imports import _ofx
from tests.test_upload_ack_browser import legacy_assets, uploads


@pytest.fixture
def browser(client, monkeypatch):
    monkeypatch.delenv('PLAID_ORIGIN', raising=False)
    get_settings.cache_clear()
    origin = 'http://127.0.0.1:8080'
    with closing(TestClient(client.app, base_url=origin, headers={'Origin': origin},
                            follow_redirects=False)) as web:
        yield web


def test_keyed_import_stages_and_reads_back_the_exact_attempt(client, empty_db):
    workflow = client.get('/api/help').raise_for_status().json()['workflows']['import_statement']
    assert workflow['start'] == f'GET {ROOT}'
    assert 'Location' in workflow['operations'][f'POST {PREVIEW}']
    choices = _json(client.get(ROOT))
    assert 'action' not in choices['defaults']  # Not part of the recoverable mapping.
    account = choices['accounts'][0]['id']
    response = _upload(client, account_id=account, action='import')
    import_id = _id(response)
    result = _json(client.get(f'{ROOT}/{import_id}'))
    assert (result['import_id'], result['account_id'], result['status']) == (import_id, account, 'confirmed')
    assert result['revision'] == 2 and result['evaluated_at'] and not result['can_confirm']
    assert result['statement_review_id'] and result['staged_count'] == result['row_count'] == 2
    assert [row['amount_cents'] for row in result['rows']] == [-1250, 250]
    with engine.read_conn(empty_db) as conn:
        lines = conn.execute('SELECT id, account_id, amount_cents FROM statement_lines WHERE source_document_id=? '
                             'ORDER BY posted_on', (result['source_document_id'],))
        assert [tuple(line) for line in lines] == [(row['statement_line_id'], account, row['amount_cents'])
                                                   for row in result['rows']]


def test_lost_import_redirect_is_recoverable_without_replaying_the_action(client, empty_db):
    fields = {**_fields(client), 'currency_column': 'currency', 'pending_column': 'pending'}
    assert _preview(client, {**fields, 'action': 'import'}, CSV).status_code == 303
    before = _snapshot(empty_db)
    match = _json(client.post(RECOVER, json=_lookup(fields, CSV)))
    detail = _json(client.get(match['detail_href']))
    assert detail['source_document_id'] == match['source_document_id']
    assert detail['status'] == 'confirmed' and detail['staged_count'] == 2
    assert _snapshot(empty_db) == before


def test_native_import_is_explicit_and_preview_is_the_first_submitter(browser, client):
    html = browser.get('/review/import').raise_for_status().text
    assert 'Import also confirms the file if it’s new and passes all checks.' in html
    form = Elements(html)
    buttons = [attrs for path, tag, attrs in form.form_controls if path == PREVIEW and tag == 'button']
    assert [(button.get('name'), button.get('value')) for button in buttons] == [
        ('action', 'preview'), ('action', 'import')]
    response = _upload(browser, action=buttons[1]['value'])
    assert response.status_code == 303 and response.headers['x-fn-caller'] == 'web_ui'
    assert response.headers['cache-control'] == 'no-store'
    detail = browser.get(response.headers['location']).raise_for_status()
    assert 'File confirmed. Only verified transactions count toward your totals.' in detail.text
    assert 'Source status' in detail.text
    assert '2 staged' in detail.text and 'Confirm and stage all rows' not in detail.text
    import_id = response.headers['location'].split('/')[-1]
    receipt = _json(client.get(f'{ROOT}/{import_id}'))
    assert receipt['status'] == 'confirmed' and receipt['staged_count'] == 2
    assert browser.get(f"/review/doc/{receipt['source_document_id']}/file").content == CSV


def test_browser_import_click_stages_without_a_confirmation_page(uploads, tmp_path):
    origin, _ = uploads
    statement = tmp_path / 'Generated.csv'
    statement.write_bytes(CSV)
    with _browser(tmp_path) as tab:
        tab.call('Page.navigate', url=origin + '/review/import')
        tab.until('document.readyState === "complete" && !!document.querySelector("button[value=import]")')
        root = tab.call('DOM.getDocument')['root']['nodeId']
        field = tab.call('DOM.querySelector', nodeId=root, selector='main [name=file]')['nodeId']
        tab.call('DOM.setFileInputFiles', nodeId=field, files=[str(statement)])
        tab.evaluate('''const form = document.querySelector("main [name=file]").form;
          Object.entries({account_id:'3', currency_column:'currency', pending_column:'pending'})
            .forEach(([key,value]) => form.elements[key].value = value)''')
        tab.click('document.querySelector("button[value=import]")')
        tab.until('document.querySelector("#workspace-content .fn-status")?.innerText.trim() === "confirmed"')
        assert '2 staged' in tab.evaluate('document.querySelector("main").innerText')
        assert not tab.evaluate('!!document.querySelector("[name=expected_revision]")')


def test_native_import_shows_why_a_file_was_not_staged(browser, empty_db):
    pending = CSV.replace(b'posted', b'pending', 1)
    response = _upload(browser, pending, action='import')
    detail = browser.get(response.headers['location']).raise_for_status()
    assert '0 staged' in detail.text and 'contains pending rows' in detail.text
    before = _snapshot(empty_db)
    conflict = _upload(browser, pending, action='import', description_column='ignored')
    assert conflict.status_code == 409 and 'File already saved' in conflict.text
    assert 'text/html' in conflict.headers['content-type'] and 'value="ignored"' in conflict.text
    assert _snapshot(empty_db) == before


@pytest.mark.parametrize('fields', [{}, {'action': 'preview'}])
def test_preview_stays_unconfirmed_even_on_import_resubmission(client, empty_db, fields):
    attempt = _id(_upload(client, **fields))
    before = _snapshot(empty_db)
    assert _id(_upload(client, action='import')) == attempt
    saved = _json(client.get(f'{ROOT}/{attempt}'))
    assert saved['status'] == 'preview_ready' and saved['can_confirm'] and saved['revision'] == 1
    assert saved['staged_count'] == 0 and saved['evaluated_at'] is None
    _json(_upload(client, action='import', description_column='ignored'), 409)
    confirm = f'/review/import/{attempt}/confirm'
    _json(client.post(confirm, data={'action': 'import', 'expected_revision': 1}), 422)
    _json(client.post(confirm, data={'expected_revision': 2}), 409)
    assert _snapshot(empty_db) == before
    assert client.post(confirm, data={'expected_revision': saved['revision']}).status_code == 303
    assert _json(client.get(f'{ROOT}/{attempt}'))['staged_count'] == 2


def test_import_does_not_adopt_a_competing_preview(client, empty_db, monkeypatch):
    from app.web.routes import structured_imports

    preview = structured_imports.preview_import

    def race(*, actor, **kwargs):
        preview(**kwargs)
        return preview(actor=actor, **kwargs)

    monkeypatch.setattr(structured_imports, 'preview_import', race)
    attempt = _id(_upload(client, action='import'))
    saved = _json(client.get(f'{ROOT}/{attempt}'))
    assert saved['status'] == 'preview_ready' and saved['can_confirm']
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


def test_read_only_after_preview_prevents_confirmation(client, empty_db, monkeypatch):
    from app.web.routes import structured_imports

    preview = structured_imports.preview_import

    def lock(**kwargs):
        result = preview(**kwargs)
        monkeypatch.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        return result

    monkeypatch.setattr(structured_imports, 'preview_import', lock)
    assert _json(_upload(client, action='import'), 403)['detail'] == 'read_only'
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT status FROM structured_statement_imports').fetchone()[0] == 'preview_ready'
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


def test_import_preserves_processed_duplicates_and_refuses_partial_overlap(client, empty_db):
    original = _id(_upload(client, action='import'))
    assert _json(client.get(f'{ROOT}/{original}'))['staged_count'] == 2
    duplicate = _id(_upload(client, CSV + b'\n', action='import'))
    receipt = _json(client.get(f'{ROOT}/{duplicate}'))
    assert duplicate != original and receipt['status'] == 'duplicate'
    assert receipt['duplicate_count'] == 2 and receipt['staged_count'] == 0
    before = _snapshot(empty_db)
    assert _id(_upload(client, action='import')) == original
    assert _id(_upload(client, CSV + b'\n', action='import')) == duplicate
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'mapped_csv', 'action': 'import'},
                           files={'file': ('generated.pdf', CSV, 'application/pdf')})
    _json(response, 400)
    assert _snapshot(empty_db) == before
    partial = _id(_upload(client, CSV.replace(b',2.50,', b',3.50,'), action='import'))
    blocked = _json(client.get(f'{ROOT}/{partial}'))
    assert blocked['status'] == 'needs_review' and blocked['review_reasons'] == ['partial_overlap']
    assert blocked['staged_count'] == 0 and blocked['statement_review_id'] is None
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT count(*) FROM statement_lines').fetchone()[0] == 2


@pytest.mark.parametrize('raw, reason', [
    (CSV.replace(b'-12.50', b'-1.234'), 'amount_invalid'),
    (CSV.replace(b'CAD', b'EUR', 1), 'mixed_currency'),
    (CSV.replace(b'CAD', b'EUR'), 'foreign_currency'),
    (CSV.replace(b'posted', b'pending', 1), None),
])
def test_questionable_upload_only_saves_a_preview(client, empty_db, raw, reason):
    attempt = _id(_upload(client, raw, action='import'))
    result = _json(client.get(f'{ROOT}/{attempt}'))
    assert result['revision'] == 1 and result['evaluated_at'] is None
    assert result['staged_count'] == 0 and result['statement_review_id'] is None
    if reason:
        assert result['status'] == 'needs_review' and reason in result['review_reasons']
    else:
        assert result['status'] == 'preview_ready' and result['rows'][0]['is_pending']
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


def test_ofx_import_uses_existing_identity_and_overlap_checks(client):
    def send(*rows):
        raw = _ofx(*rows, account_token='generated-1234')
        response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'ofx', 'action': 'import'},
                               files={'file': ('generated.qfx', raw, 'application/x-ofx')})
        return _json(client.get(f'{ROOT}/{_id(response)}'))

    blocked = send(('2026-06-10', 'Generated debit', '-12.50', 'same'),
                   ('2026-06-12', 'Generated debit', '-7.50', 'same'))
    assert blocked['review_reasons'] == ['identity_conflict'] and blocked['staged_count'] == 0
    clean = send(('2026-06-10', 'Generated debit', '-12.50', 'first'))
    assert clean['status'] == 'confirmed' and clean['rows'][0]['statement_line_id']


def test_ofx_row_currency_must_agree_with_the_statement(client):
    raw = _ofx(('2026-06-10', 'Generated debit', '-12.50', 'first'), account_token='generated-1234')
    raw = raw.replace(b'</STMTTRN>', b'<CURRENCY><CURSYM>EUR</CURSYM></CURRENCY></STMTTRN>')
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'ofx', 'action': 'import'},
                           files={'file': ('generated.qfx', raw, 'application/x-ofx')})
    receipt = _json(client.get(f'{ROOT}/{_id(response)}'))
    assert receipt['rows'][0]['currency'] == 'EUR' and receipt['staged_count'] == 0


def test_closed_period_rejects_import_without_staging(client, empty_db):
    with engine.write_tx(empty_db) as conn:
        repo_close.mark_closed(conn, '2026-06', reason='Generated closed month')
    _json(_upload(client, action='import'), 409)
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_reviews').fetchone()
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


def test_unavailable_account_or_bad_fields_fail_before_capture(client, empty_db):
    before = _snapshot(empty_db)
    for invalid in ('', 'IMPORT', 'import ', ['preview', 'import'], ['import', 'import']):
        _json(_upload(client, action=invalid), 422)
    _json(_upload(client, action='import', expected_revision='1'), 422)
    _json(_upload(client, action='import', debit_column='debit'), 400)
    _json(_upload(client, action='import', description_column='amount'), 400)
    _json(_upload(client, action='import', amount_column=' amount '), 400)
    _json(_upload(client, b'%PDF-1.7\n', action='import'), 400)
    _json(_upload(client, action='import', account_id='8'), 400)
    assert _snapshot(empty_db) == before


def test_import_requires_a_trusted_browser_or_valid_key_then_writable_access(browser, client, empty_db, monkeypatch):
    before = _snapshot(empty_db)
    for headers in ({'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'},
                    {'Origin': 'https://invalid.example', 'Host': 'invalid.example', 'X-FN-Caller': 'api'}):
        response = browser.post(PREVIEW, data={'action': 'import', 'account_id': '7', 'adapter_kind': 'mapped_csv'},
                                files={'file': ('generated.csv', CSV)}, headers=headers)
        assert response.status_code == 403 and response.headers['x-fn-caller'] == 'web_ui'
    del browser.headers['origin']
    assert _upload(browser, action='import').status_code == 403
    browser.headers['authorization'] = 'Bearer invalid'
    rejected = _upload(browser, action='import')
    assert rejected.status_code == 401 and rejected.headers['x-fn-caller'] == 'api_rejected'
    del browser.headers['authorization']
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert 'value="import"' not in browser.get('/review/import').text
    assert _upload(browser, action='import').json()['detail'] == 'read_only'
    assert _json(_upload(client, action='import'), 403)['detail'] == 'read_only'
    assert _snapshot(empty_db) == before
