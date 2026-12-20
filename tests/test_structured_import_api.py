"""Generated statement imports through the keyed household workflow."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine
from tests.test_structured_import_web import _statement_browser


ROOT = '/api/structured-imports'
PREVIEW = '/review/import/preview'
CSV = (
    b'date,description,amount,currency,pending,fitid,ignored\n'
    b'2026-06-10,Generated debit,-12.50,CAD,posted,private-id-A,private-field\n'
    b'2026-06-11,Generated credit,2.50,CAD,posted,private-id-B,private-field\n'
)


@pytest.fixture
def client(empty_db, tmp_path, monkeypatch):
    key = secrets.token_urlsafe(32)
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({
        'bookkeeping': hashlib.sha256(key.encode()).hexdigest(),
    }))
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('HOME_CURRENCY', 'CAD')
    get_settings.cache_clear()
    with engine.write_tx(empty_db) as conn:
        conn.execute("""INSERT INTO accounts(id, name, kind, external_ref)
                        VALUES (7, 'Generated account', 'chequing', 'private-account-1234')""")
        conn.execute("INSERT INTO accounts(name, kind, is_active) VALUES ('Inactive', 'cash', 0)")
    from app.web.app import create_app

    client = TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)
    try:
        yield client
    finally:
        client.close()
        get_settings.cache_clear()


def _json(response, status=200):
    assert response.status_code == status
    assert response.headers['x-fn-api-client'] == 'bookkeeping'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['content-type'] == 'application/json'
    assert not any(term in response.text for term in (
        'private-', 'storage_ref', 'original_name', 'external_ref', 'provider_', 'fitid_hash',
        'account_last4', 'source_sha256', 'mapping_json', 'config_fingerprint', 'anchor',
    ))
    return response.json()


def _upload(client, raw=CSV, **fields):
    data = {
        'account_id': '7', 'adapter_kind': 'mapped_csv', 'currency_column': 'currency',
        'pending_column': 'pending', 'fitid_column': 'fitid',
        'period_start_on': '2026-06-01', 'period_end_on': '2026-06-30',
        'statement_issued_on': '2026-07-01', 'opening_balance': '100', 'closing_balance': '90',
    }
    return client.post(PREVIEW, data={**data, **fields}, files={'file': ('private-source.csv', raw, 'text/csv')})


def _id(response):
    assert response.status_code == 303 and response.headers['x-fn-caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    match = re.fullmatch(r'/review/import/([1-9][0-9]*)', response.headers['location'])
    assert match
    return int(match[1])


def _snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def test_discover_preview_and_confirm_exact_import(client, empty_db):
    guide = client.get('/api/help')
    assert guide.status_code == 200 and guide.headers['x-fn-api-client'] == 'bookkeeping'
    workflow = guide.json()['workflows']['import_statement']
    method, root = workflow['start'].split()
    assert (method, root) == ('GET', ROOT)
    operations = workflow['operations']
    assert 'Location' in operations[f'POST {PREVIEW}']
    assert 'expected_revision' in operations['POST /review/import/{import_id}/confirm']
    assert 'staged_count' in workflow['verify']
    choices = _json(client.get(root))
    assert choices['read_only'] is False
    assert [(a['id'], a['name'], a['currency']) for a in choices['accounts']] == [(7, 'Generated account', 'CAD')]
    assert choices['adapter_kinds'] == ['mapped_csv', 'ofx']
    assert choices['defaults']['amount_column'] == 'amount'
    account = choices['accounts'][0]['id']
    import_id = _id(_upload(client, account_id=account, adapter_kind=choices['adapter_kinds'][0]))
    detail = f'{root}/{import_id}'
    assert 'GET ' + root + '/{import_id}' in operations
    confirm = f'/review/import/{import_id}/confirm'
    before = _snapshot(empty_db)
    preview = _json(client.get(detail))
    assert preview['import_id'] == import_id and preview['account_id'] == account
    assert preview['adapter_id'] == 'mapped_csv' and preview['revision'] == 1
    assert preview['status'] == 'preview_ready' and preview['can_confirm']
    assert preview['diagnostics'] == preview['review_reasons'] == []
    assert preview['period_start_on'] == '2026-06-01' and preview['period_end_on'] == '2026-06-30'
    assert preview['statement_issued_on'] == '2026-07-01' and preview['currency'] == 'CAD'
    assert (preview['opening_balance_cents'], preview['closing_balance_cents']) == (10000, 9000)
    assert preview['row_count'] == 2 and preview['staged_count'] == 0
    assert preview['rows'] == [
        {'source_row_number': 2, 'posted_on': '2026-06-10', 'description': 'Generated debit',
         'amount_cents': -1250, 'currency': 'CAD', 'balance_cents': None, 'is_pending': False, 'statement_line_id': None},
        {'source_row_number': 3, 'posted_on': '2026-06-11', 'description': 'Generated credit',
         'amount_cents': 250, 'currency': 'CAD', 'balance_cents': None, 'is_pending': False, 'statement_line_id': None},
    ]
    stale = client.post(confirm, data={'expected_revision': preview['revision'] + 1})
    assert _json(stale, 409)['detail'] == 'structured import revision conflict'
    assert _json(client.get(detail)) == preview and _snapshot(empty_db) == before
    form = {'expected_revision': preview['revision']}
    response = client.post(confirm, data=form)
    assert response.status_code == 303 and urlsplit(response.headers['location']).path == f'/review/import/{import_id}'
    receipt = _json(client.get(detail))
    assert receipt['status'] == 'confirmed' and not receipt['can_confirm']
    assert receipt['revision'] == 2 and receipt['evaluated_at']
    assert receipt['source_document_id'] == preview['source_document_id']
    assert receipt['staged_count'] == 2 and receipt['duplicate_count'] == 0
    with engine.read_conn(empty_db) as conn:
        review = conn.execute('SELECT id FROM statement_reviews WHERE source_document_id=?',
                              (preview['source_document_id'],)).fetchone()
        assert receipt['statement_review_id'] == review['id']
        lines = conn.execute('SELECT id, account_id, amount_cents FROM statement_lines ORDER BY posted_on')
        assert [tuple(line) for line in lines] == [(row['statement_line_id'], account, row['amount_cents'])
                                                   for row in receipt['rows']]
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0
    after = _snapshot(empty_db)
    assert client.post(confirm, data=form).status_code == 303
    assert _json(client.get(detail)) == receipt and _snapshot(empty_db) == after


@pytest.fixture
def statement_pdf():
    from app.ingest.structured.pdf_adapter import parse_pdf_statement
    from tests.test_pdf_statement_adapter import SCOTIA_ROWS, _scotia_pdf

    raw = _scotia_pdf(SCOTIA_ROWS, opening='3,808.33', withdrawals='1,263.01',
                      deposits='2,928.72', closing='5,474.04')
    assert parse_pdf_statement(raw).adapter_id == 'syntheticcolumnbank_pdf'
    return raw


@pytest.mark.parametrize('adapter, filename, mime', [
    ('pdf', 'private-source.pdf', 'application/pdf'),
    ('mapped_csv', 'private-source.csv', 'text/csv'),
    ('ofx', 'private-source.ofx', 'application/x-ofx'),
])
def test_pdf_never_creates_structured_evidence(client, empty_db, tmp_path, statement_pdf, adapter, filename, mime):
    before = _snapshot(empty_db)
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': adapter},
                           files={'file': (filename, statement_pdf, mime)})
    assert _json(response, 400)['detail'] == 'invalid_import_preview'
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))


@pytest.mark.parametrize('adapter, filename, mime, prefix, whitespace', [
    ('mapped_csv', 'private-source.csv', 'application/pdf', b' \r\n', b''),
    ('ofx', 'private-source.qfx', 'application/x-ofx', b'\xef\xbb\xbf', b''),
    ('mapped_csv', 'private-source.csv', 'text/csv', b' \r\n', b''),
    ('ofx', 'private-source.qfx', 'application/octet-stream', b'generated preamble\n', b''),
    ('mapped_csv', 'private-source.csv', 'text/csv', b'generated preamble\n', b'\x00'),
    ('ofx', 'private-source.qfx', 'application/x-ofx', b'generated preamble\n', b'\x00'),
])
def test_prefixed_pdf_remains_available_to_upload(
    client, empty_db, tmp_path, statement_pdf, adapter, filename, mime, prefix, whitespace,
):
    header, body = statement_pdf.split(b'\n', 1)
    assert header.startswith(b'%PDF-')
    raw = prefix + header + b'\n' + whitespace + body
    _assert_upload_only(client, empty_db, tmp_path, adapter, filename, mime, raw)


@pytest.mark.parametrize('prefix', [
    b'date,description,amount\n',
    b'date,description,amount\n2026-06-10,"Reference %PDF-1.7\ncopy",bad\n',
    b'date,description,amount\n2026-06-10,"Unfinished\n',
    b'date,description,amount\n2026-06-10,"Other"x,1.00\n',
    b'date,amount,description\n2026-06-10,bad,Invoice reference %PDF-1.7\n',
])
def test_csv_header_cannot_claim_damaged_pdf(client, empty_db, tmp_path, prefix):
    raw = prefix + b'%PDF-1.7\n%damaged\n'
    _assert_upload_only(client, empty_db, tmp_path, 'mapped_csv', 'generated.csv', 'text/csv', raw)


@pytest.mark.parametrize('indent', [b'\t', b' \t\t\f', b'\t\t'])
def test_tab_indented_pdf_is_not_a_csv_row(client, empty_db, tmp_path, indent):
    raw = b'date\tdescription\tamount\n' + indent + b'%PDF-1.7\n%damaged\n'
    _assert_upload_only(client, empty_db, tmp_path, 'mapped_csv', 'generated.csv', 'text/csv', raw, delimiter='tab')


def test_tab_delimited_csv_can_end_with_pdf_reference(client):
    raw = b'date\tamount\tdescription\n2026-06-10\tbad\t%PDF-1.7\n'
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'mapped_csv', 'delimiter': 'tab'},
                           files={'file': ('generated.csv', raw, 'text/csv')})
    detail = _json(client.get(f'{ROOT}/{_id(response)}'))
    assert detail['review_reasons'] == ['amount_invalid'] and detail['diagnostics'][0]['row_number'] == 2
    assert not detail['can_confirm'] and detail['staged_count'] == 0


def _assert_upload_only(client, empty_db, tmp_path, adapter, filename, mime, raw, **fields):
    before = _snapshot(empty_db)
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': adapter, **fields},
                           files={'file': (filename, raw, mime)})
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))
    assert _json(response, 400)['detail'] == 'invalid_import_preview'

    del client.headers['authorization']
    file = ('private-source.pdf', raw, 'application/pdf')
    assert client.post('/upload', files={'files': file}).status_code == 200
    with engine.read_conn(empty_db) as conn:
        document, = conn.execute('SELECT id, kind, mime_type, storage_ref FROM source_documents')
        assert (document['kind'], document['mime_type']) == ('statement', 'application/pdf')
        assert (tmp_path / 'data' / document['storage_ref']).read_bytes() == raw
        job, = conn.execute('SELECT type, status, source_document_id FROM jobs')
        assert tuple(job) == ('ingest_document', 'pending', document['id'])
        assert not conn.execute('SELECT 1 FROM structured_statement_imports').fetchone()


@pytest.mark.parametrize('filename, mime', [
    ('private-source.csv', 'application/pdf'),
    ('private-source.csv', 'Application/PDF; charset=binary'),
    ('private-source.PdF', 'text/csv'),
])
def test_pdf_metadata_alone_refuses_capture(client, empty_db, tmp_path, filename, mime):
    before = _snapshot(empty_db)
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'mapped_csv'},
                           files={'file': (filename, CSV, mime)})
    assert _json(response, 400)['detail'] == 'invalid_import_preview'
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))


@pytest.mark.parametrize('description', [
    'Generated %PDF-1.7 %%EOF reference',
    'Document reference %PDF-1.7\n% proof copy',
    'Document reference %PDF-1.7\r\n1 0 obj',
])
def test_csv_with_bom_and_pdf_reference_in_description_is_still_supported(client, description):
    raw = b'\xef\xbb\xbf' + CSV.replace(b'Generated debit', f'"{description}"'.encode())
    attempt = _id(_upload(client, raw))
    preview = _json(client.get(f'{ROOT}/{attempt}'))
    assert preview['can_confirm'] and preview['rows'][0]['description'] == description


def test_damaged_pdf_with_prefixed_header_still_belongs_to_upload(client, empty_db, tmp_path):
    before = _snapshot(empty_db)
    response = _upload(client, b'\x00generated prefix%PDF-1.7\n%damaged')
    assert _json(response, 400)['detail'] == 'invalid_import_preview'
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))


def test_csv_quoted_header_line_keeps_amount_diagnostic(client):
    raw = b'date;description;amount\r\n2026-06-10;"A ""copy""\r\n%PDF-1.7\r\nproof";bad\r\n'
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'mapped_csv', 'delimiter': ';'},
                           files={'file': ('generated.csv', raw, 'text/csv')})
    detail = _json(client.get(f'{ROOT}/{_id(response)}'))
    assert detail['status'] == 'needs_review' and not detail['can_confirm']
    assert detail['review_reasons'] == ['amount_invalid']
    assert detail['diagnostics'][0]['row_number'] == 2


@pytest.mark.parametrize('raw, row_number', [
    (b'date,amount,description\n2026-06-10,bad,Invoice reference %PDF-1.7\n', 2),
    (b'date,description,amount\n2026-06-10,"Reference\n%PDF-1.7\ncopy",bad\n2026-06-11,"Other"x,1.00\n', 2),
    (b'date,description,amount\n2026-06-10,"Other"x,1.00\n2026-06-11,"Reference\n%PDF-1.7\ncopy",bad\n', 3),
], ids=['last-field', 'later-broken-quote', 'earlier-broken-quote'])
def test_csv_pdf_reference_does_not_hide_invalid_amount(client, raw, row_number):
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'mapped_csv'},
                           files={'file': ('generated.csv', raw, 'text/csv')})
    detail = _json(client.get(f'{ROOT}/{_id(response)}'))
    assert detail['status'] == 'needs_review' and not detail['can_confirm']
    assert detail['staged_count'] == 0 and not detail['rows']
    assert detail['review_reasons'] == ['amount_invalid']
    assert detail['diagnostics'][0]['row_number'] == row_number


def test_preview_service_cannot_claim_pdf_directly(client, empty_db, tmp_path, statement_pdf):
    from app.ingest.structured.service import preview_import

    before = _snapshot(empty_db)
    with pytest.raises(ValueError):
        preview_import(raw=statement_pdf, original_name='private-source.pdf',
                       declared_mime='application/pdf', account_id=7, adapter_kind='pdf')
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))


def test_pdf_adapter_rejected_even_for_csv_bytes(client, empty_db, tmp_path):
    before = _snapshot(empty_db)
    assert _json(_upload(client, adapter_kind='pdf'), 400)['detail'] == 'invalid_import_preview'
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))


@pytest.mark.parametrize('adapter', ['pdf', 'mapped_csv'])
def test_browser_pdf_uses_ordinary_upload_not_structured_preview(client, empty_db, tmp_path, statement_pdf, adapter):
    del client.headers['authorization']
    file = ('private-source.pdf', statement_pdf, 'application/pdf')
    before = _snapshot(empty_db)
    with closing(_statement_browser(client.app, follow_redirects=False)) as browser:
        refused = browser.post(PREVIEW, data={'account_id': '7', 'adapter_kind': adapter}, files={'file': file})
    assert refused.status_code == 400 and 'Preview not created' in refused.text
    assert 'use Upload instead' in refused.text
    assert 'private-source.pdf' not in refused.text
    assert _snapshot(empty_db) == before
    assert not any(path.is_file() for path in (tmp_path / 'data').rglob('*'))

    assert client.post('/upload', files={'files': file}).status_code == 200
    with engine.read_conn(empty_db) as conn:
        document, = conn.execute('SELECT id, storage_ref FROM source_documents')
        assert (tmp_path / 'data' / document['storage_ref']).read_bytes() == statement_pdf
        assert conn.execute('SELECT count(*) FROM jobs WHERE source_document_id=?', (document['id'],)).fetchone()[0] == 1
        assert not conn.execute('SELECT 1 FROM structured_statement_imports').fetchone()


@pytest.mark.parametrize('description', [
    b'Generated debit', b'"Document reference %PDF-1.7\n% proof copy"', b'"%PDF-1.7\r\n1 0 obj"',
])
def test_exact_attempt_not_latest_and_failed_parse(client, empty_db, description):
    raw = CSV.replace(b'2026-06-10', b'private-invalid').replace(b'Generated debit', description)
    failed = _id(_upload(client, raw))
    later = _id(_upload(client, raw, description_column='ignored'))
    assert failed != later
    before = _snapshot(empty_db)
    detail = _json(client.get(f'{ROOT}/{failed}'))
    changed = _json(client.get(f'{ROOT}/{later}'))
    assert detail['source_document_id'] == changed['source_document_id']
    assert detail['import_id'] == failed and changed['supersedes_import_id'] == failed
    assert detail['status'] == 'needs_review' and not detail['can_confirm']
    assert detail['review_reasons'] == ['date_invalid']
    assert detail['diagnostics'] == [{
        'row_number': 2, 'field': 'date', 'code': 'date_invalid',
        'message': 'A transaction date does not match the selected format.',
    }]
    assert detail['rows'] == [] and detail['staged_count'] == 0
    assert _snapshot(empty_db) == before


def test_read_only_preserves_preview_but_denies_both_writes(client, empty_db, monkeypatch):
    import_id = _id(_upload(client))
    before = _snapshot(empty_db)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    refused = client.post(f'/review/import/{import_id}/confirm', data={'expected_revision': 1})
    assert refused.status_code == 403
    assert _upload(client, CSV.replace(b'Generated debit', b'Other')).status_code == 403
    assert _json(client.get(ROOT))['read_only']
    preview = _json(client.get(f'{ROOT}/{import_id}'))
    assert not preview['can_confirm'] and preview['status'] == 'preview_ready'
    assert _snapshot(empty_db) == before


def test_read_only_landing_has_no_preview_form(client, monkeypatch):
    del client.headers['authorization']
    assert f'action="{PREVIEW}"' in client.get('/review/import').text
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    response = client.get('/review/import')
    assert response.status_code == 200 and 'Review queue' in response.text
    assert f'action="{PREVIEW}"' not in response.text and 'Create deterministic preview' not in response.text
    assert 'name="file"' not in response.text and 'read-only' in response.text.lower()


@pytest.mark.parametrize('currency, action', [
    (b'CAD', 'Confirm and stage all rows'),
    (b'EUR', 'Record evidence for review'),
])
def test_read_only_keeps_pending_evidence_without_import_forms(client, empty_db, monkeypatch, currency, action):
    from tests.test_processing_review import handoff

    raw = CSV.replace(b'posted', b'pending').replace(b'CAD', currency)
    attempt = _id(_upload(client, raw))
    detail = f'{ROOT}/{attempt}'
    writable = _json(client.get(detail))
    assert writable['can_confirm'] and writable['rows'][0]['is_pending']
    doc = writable['source_document_id']
    page = f'/review/import/{attempt}'
    confirm = f'{page}/confirm'
    before = _snapshot(empty_db)
    with closing(_statement_browser(client.app, follow_redirects=False)) as browser:
        selected = handoff(browser.get('/processing').text, doc)
        editor = browser.get(page).text
        assert f'action="{PREVIEW}"' in editor and f'action="{confirm}"' in editor and action in editor
        monkeypatch.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        assert _json(client.get(detail)) == {**writable, 'can_confirm': False}
        inbox = browser.get('/review').raise_for_status().text
        assert f'href="{page}"' in inbox and 'href="/review/import"' not in inbox
        refused = browser.post(confirm, data={'expected_revision': writable['revision']})
        assert refused.status_code == 403 and refused.json()['detail'] == 'read_only'
        refused = _upload(browser, CSV)
        assert refused.status_code == 403 and refused.json()['detail'] == 'read_only'
        original = f'/review/doc/{doc}/file'
        assert browser.get(original).content == raw
        for path in (page, selected):
            response = browser.get(path)
            assert response.status_code == 200
            assert f'href="{original}"' in response.text and 'Generated debit' in response.text
            assert 'Immutable preview' in response.text
            assert response.text.count('<td>Pending</td>') == len(writable['rows'])
            if currency == b'EUR':
                assert 'foreign currency' in response.text
            assert f'action="{confirm}"' not in response.text and action not in response.text
            assert f'action="{PREVIEW}"' not in response.text and 'Create deterministic preview' not in response.text
            assert 'name="file"' not in response.text and 'read-only' in response.text.lower()
    assert _snapshot(empty_db) == before


def test_private_errors_and_auth(client, empty_db):
    before = _snapshot(empty_db)
    error = _upload(client, debit_column='private-contradiction')
    assert _json(error, 400)['detail'] == 'invalid_import_preview'
    _json(_upload(client, account_id='private-not-an-id'), 422)
    for path in [ROOT, f'{ROOT}/1']:
        request = client.build_request('GET', path)
        del request.headers['authorization']
        assert client.send(request).status_code == 401
    _json(client.get(f'{ROOT}/1'), 404)
    _json(client.get(f'{ROOT}/private-not-an-id'), 422)
    assert _snapshot(empty_db) == before


def test_contradictory_confirmation_does_not_stage(client, empty_db):
    import_id = _id(_upload(client))
    before = _snapshot(empty_db)
    result = client.post(f'/review/import/{import_id}/confirm',
                         content=b'expected_revision=2&expected_revision=1',
                         headers={'Content-Type': 'application/x-www-form-urlencoded'})
    _json(result, 422)
    assert _snapshot(empty_db) == before


def test_second_original_exact_duplicate_has_no_new_staging(client, empty_db):
    from tests.test_structured_imports import _ofx

    original = _id(_upload(client))
    first = _json(client.get(f'{ROOT}/{original}'))
    assert client.post(f'/review/import/{original}/confirm',
                       data={'expected_revision': first['revision']}).status_code == 303
    raw = _ofx(('2026-06-10', 'Generated debit', '-12.50', 'private-id-A'),
               ('2026-06-11', 'Generated credit', '2.50', 'private-id-B'),
               account_token='private-account-1234')
    second = _id(client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'ofx'},
                             files={'file': ('private-source.ofx', raw, 'application/x-ofx')}))
    preview = _json(client.get(f'{ROOT}/{second}'))
    assert preview['source_document_id'] != first['source_document_id']
    assert preview['adapter_id'] == 'ofx_xml' and preview['review_reasons'] == []
    assert client.post(f'/review/import/{second}/confirm',
                       data={'expected_revision': preview['revision']}).status_code == 303
    result = _json(client.get(f'{ROOT}/{second}'))
    assert result['status'] == 'duplicate' and result['overlap_kind'] == 'exact'
    assert not result['can_confirm'] and result['statement_review_id'] is None
    assert result['duplicate_count'] == 2 and result['staged_count'] == 0
    assert all(row['statement_line_id'] is None for row in result['rows'])
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM statement_lines').fetchone()[0] == 2
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0


def test_review_only_confirmation_is_not_successful_staging(client, empty_db):
    import_id = _id(_upload(client, CSV.replace(b'CAD', b'EUR')))
    detail = f'{ROOT}/{import_id}'
    preview = _json(client.get(detail))
    assert preview['status'] == 'needs_review' and preview['can_confirm']
    assert 'foreign_currency' in preview['review_reasons'] and preview['evaluated_at'] is None
    response = client.post(f'/review/import/{import_id}/confirm', data={'expected_revision': preview['revision']})
    assert response.status_code == 303
    result = _json(client.get(detail))
    assert result['status'] == 'needs_review' and result['evaluated_at'] and not result['can_confirm']
    assert result['staged_count'] == 0 and result['statement_review_id'] is None
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM statement_lines').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0


def test_debit_credit_mapping(client):
    raw = (b'date,description,withdrawal,deposit,currency,pending,fitid\n'
           b'2026-06-10,Generated debit,10.00,,CAD,posted,private-id-A\n')
    attempt = _id(_upload(client, raw, amount_column='', debit_column='withdrawal', credit_column='deposit'))
    assert _json(client.get(f'{ROOT}/{attempt}'))['rows'][0]['amount_cents'] == -1000


def test_unavailable_original_never_returns_a_path_or_stages(client, empty_db, tmp_path, monkeypatch):
    import_id = _id(_upload(client))
    before = _snapshot(empty_db)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'private-missing'))
    get_settings.cache_clear()
    _json(client.get(f'{ROOT}/{import_id}'), 409)
    _json(client.post(f'/review/import/{import_id}/confirm', data={'expected_revision': 1}), 409)
    assert _snapshot(empty_db) == before


def test_unknown_mapping_field_does_not_default_into_a_different_preview(client, empty_db):
    before = _snapshot(empty_db)
    _json(_upload(client, amount_col='private-other-amount'), 422)
    assert _snapshot(empty_db) == before
