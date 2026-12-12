"""Direct HTTP capture with a generated master key, synthetic bytes and no worker."""
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_admin, repo_captures, repo_documents, repo_ledger
from app.ingest.pipeline import process_document
from app.ingest.schemas import ExtractedReceipt
from app.ingest.storage import blob_abspath


@pytest.fixture
def keyed(app_env, monkeypatch):
    from app.web.app import create_app

    key = str(uuid4())
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('TRIAGE_ENABLED', 'false')
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    # No lifespan: the ingest job stays queued, so a save cannot imply booking.
    return TestClient(create_app(), headers={'Authorization': f'Bearer {key}', 'Accept': 'application/json'})


def test_keyed_capture_and_status_are_not_booking(keyed, app_env, make_jpeg, monkeypatch):
    raw = make_jpeg()
    ident = str(uuid4())
    fields = {'client_capture_id': ident, 'source': 'file', 'intent': 'receipt'}
    files = {'file': ('Generated.jpg', raw, 'image/jpeg')}
    path = f'/captures/{ident}'
    assert keyed.get(path).status_code == 404
    response = keyed.post('/captures', data=fields, files=files)
    assert response.headers['X-FN-Caller'] == 'api' and 'X-FN-API-Client' not in response.headers
    assert response.status_code == 200 and response.headers['content-type'] == 'application/json'
    ack = response.json()
    doc = ack['source_document_id']
    assert doc > 0 and ack['stored_at']
    assert ack['replayed'] is False and ack['status_url'] == str(keyed.base_url.join(path))
    status = keyed.get(path)
    assert status.status_code == 200 and status.headers['X-FN-Caller'] == 'api'
    assert status.json() == {
        'client_capture_id': ident, 'source_document_id': doc, 'sha256': sha256(raw).hexdigest(),
        'channel': 'web', 'transport_class': 'local_only', 'stored_at': ack['stored_at'],
        'durable': True, 'device_state': 'saved', 'server_state': 'queued',
        'source_metadata': {'source': 'file', 'intent': 'receipt', 'client_attempts': 1,
                            'shared_title': '', 'shared_text': '', 'shared_url': ''},
    }
    assert ack == {**status.json(), 'replayed': False, 'status_url': str(keyed.base_url.join(path))}
    retry = keyed.post('/captures', data={**fields, 'client_attempts': 2}, files=files)
    assert retry.status_code == 200 and retry.json() == {**ack, 'replayed': True}
    conflict = keyed.post('/captures', data=fields, files={'file': ('Generated.jpg', raw + b'x')})
    assert conflict.status_code == 409 and 'durable' not in conflict.json()
    with engine.read_conn(app_env) as conn:
        document = repo_documents.get_document(conn, doc)
        assert document is not None and blob_abspath(document['storage_ref']).read_bytes() == raw
        assert conn.execute('SELECT count(*) FROM capture_submissions WHERE source_document_id=?', (doc,)).fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM jobs WHERE source_document_id=?', (doc,)).fetchone()[0] == 1
        assert not conn.execute('SELECT 1 FROM transactions WHERE source_document_id=?', (doc,)).fetchone()
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    fresh = str(uuid4())
    assert keyed.post('/captures', data={'client_capture_id': fresh}, files=files).status_code == 503
    assert keyed.get(f'/captures/{fresh}').status_code == 404
    assert keyed.post('/captures', data=fields, files=files).json() == {**ack, 'replayed': True}


@pytest.mark.parametrize('replay', [False, True])
def test_removed_between_commit_and_status_is_not_an_ack(keyed, app_env, make_jpeg, monkeypatch, replay):
    from app.web.routes import documents

    ident = str(uuid4())
    fields = {'client_capture_id': ident}
    files = {'file': ('Generated.jpg', make_jpeg(), 'image/jpeg')}
    if replay:
        assert keyed.post('/captures', data=fields, files=files).status_code == 200
    capture = documents.capture

    def remove_after_commit(**kwargs):
        result = capture(**kwargs)
        assert result['replayed'] is replay
        with engine.write_tx(app_env) as conn:
            assert repo_admin.delete_document(conn, result['source_document_id'])['existed']
        return result

    monkeypatch.setattr(documents, 'capture', remove_after_commit)
    response = keyed.post('/captures', data=fields, files=files)
    status = keyed.get(f'/captures/{ident}').json()
    assert status['durable'] is True and status['client_capture_id'] == ident
    assert status['source_document_id'] is None and status['server_state'] == 'failed'
    assert response.status_code == 409 and 'durable' not in response.json()
    retry = keyed.post('/captures', data=fields, files=files)
    assert retry.status_code == 409 and retry.json() == response.json()


@pytest.mark.parametrize('durable', [None, False, 1, 'true'])
def test_post_requires_literal_durability(keyed, make_jpeg, monkeypatch, durable):
    original = repo_captures.submission_status

    def incomplete_status(conn, ident):
        status = original(conn, ident)
        assert status is not None
        if durable is None:
            status.pop('durable')
        else:
            status['durable'] = durable
        return status

    monkeypatch.setattr(repo_captures, 'submission_status', incomplete_status)
    response = keyed.post('/captures', data={'client_capture_id': str(uuid4())},
                          files={'file': ('Generated.jpg', make_jpeg(), 'image/jpeg')})
    assert response.status_code == 503 and 'durable' not in response.json()


def test_capture_rejects_wrong_key_and_malformed_submissions(keyed, app_env, make_jpeg):
    ident = str(uuid4())
    fields = {'client_capture_id': ident}
    files = {'file': ('Generated.jpg', make_jpeg(), 'image/jpeg')}
    wrong = {'Authorization': f'Bearer {uuid4()}'}
    for response in (keyed.post('/captures', headers=wrong, data=fields, files=files),
                     keyed.get(f'/captures/{ident}', headers=wrong)):
        assert response.status_code == 401 and response.headers['X-FN-Caller'] == 'api_rejected'
        assert 'durable' not in response.json()
    for invalid in ({'source': 'unregistered'}, {'client_capture_id': 'invalid'}, {'client_attempts': 0},
                    {'client_attempts': 1001}, {'proof_run_id': str(uuid4())}):
        assert keyed.post('/captures', data={**fields, **invalid}, files=files).status_code == 422
    assert keyed.post('/captures', data=fields, files={'files': files['file']}).status_code == 422
    assert keyed.post('/captures', files=files).status_code == 422
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM capture_submissions').fetchone()


def test_processing_locates_only_the_acknowledged_original(keyed, app_env, make_jpeg):
    ident = str(uuid4())
    ack = keyed.post('/captures', data={'client_capture_id': ident},
                     files={'file': ('Generated.jpg', make_jpeg(), 'image/jpeg')}).json()
    doc = ack['source_document_id']
    with engine.write_tx(app_env) as conn:
        for index in range(51):
            other = repo_documents.insert_source_document(
                conn, kind='receipt', original_name='Generated.jpg', storage_ref=f'generated/{index}',
                sha256=f'{index:064x}', mime_type='image/jpeg',
            )
    url = f'/processing?file_id={doc}&capture_id={ident}'
    page = keyed.get(url).text
    assert 'Page 2' in page and f'id="returned-file" tabindex="-1" data-server-document-id="{doc}"' in page
    for invalid in (f'/processing?file_id={other}&capture_id={ident}',
                    f'/processing?file_id={doc}&capture_id={uuid4()}', url + '&source=wrong'):
        assert 'This file is no longer in Processing.' in keyed.get(invalid).text


def test_capture_logged_only_for_a_confirmed_receipt_attachment(keyed, app_env, make_jpeg, fake_llm):
    raw, ident = make_jpeg(), str(uuid4())
    files = {'file': ('generated.jpg', raw, 'image/jpeg')}
    fields = {'client_capture_id': ident}
    doc = keyed.post('/captures', data=fields, files=files).json()['source_document_id']
    receipt = ExtractedReceipt(merchant='Generated Books', purchased_on='2031-05-05',
                               currency='CAD', total_cents=1728, confidence=0.2)
    with engine.write_tx(app_env) as conn:
        account = conn.execute("SELECT id FROM accounts WHERE currency='CAD' LIMIT 1").fetchone()[0]
        category = repo_ledger.ensure_uncategorized(conn)
        for day in ('2031-05-05', '2031-05-06'):
            tid = repo_ledger.insert_transaction(
                conn, account_id=account, posted_on=day, amount_cents=-1728, flow_kind='purchase',
                description='Generated Books', counterparty='Generated Books', source='statement',
                external_id=f'generated:{day}', source_document_id=None, source_confidence=1.0,
            )
            assert tid is not None
            repo_ledger.insert_split(conn, transaction_id=tid, category_id=category, amount_cents=-1728)
        before = [tuple(row) for row in conn.execute('SELECT * FROM transactions ORDER BY id')]
        splits = [tuple(row) for row in conn.execute('SELECT * FROM transaction_splits ORDER BY id')]
    extraction = process_document(app_env, doc, fake_llm(receipt))['extraction_id']
    path = f'/captures/{ident}'
    href = f'/api/review/documents/{doc}'
    assert keyed.get(path).json()['server_state'] == 'needs_review'
    detail = keyed.get(href).json()
    first, chosen = detail['candidates']
    assert chosen['id'] == tid
    command = f'/review/{extraction}/attach'
    decision = {'transaction_id': tid, 'reason': 'Reviewed second generated purchase'}
    form = {**decision, 'receipt_token': detail['receipt_token']}
    assert keyed.post(command, data=form, follow_redirects=False).status_code == 303
    assert keyed.get(href).json()['attachment'] == decision
    assert keyed.get(detail['original_href']).content == raw
    assert keyed.get(f'/api/documents/{doc}').json()['transaction_ids'] == []
    assert keyed.get(path).json()['server_state'] == 'logged'
    retry = keyed.post('/captures', data=fields, files=files).json()
    assert retry['replayed'] is True and retry['server_state'] == 'logged'
    with engine.read_conn(app_env) as conn:
        assert repo_captures.capture_metrics(conn)['review_or_filed'] == 1
        assert [tuple(row) for row in conn.execute('SELECT * FROM transactions ORDER BY id')] == before
        assert [tuple(row) for row in conn.execute('SELECT * FROM transaction_splits ORDER BY id')] == splits
        assert conn.execute('SELECT extracted_json FROM ingest_extractions WHERE id=?',
                            (extraction,)).fetchone()[0] == receipt.model_dump_json()
    # A stale pointer or a non-approved extraction cannot attest to the immutable link.
    for target, status in ((first['id'], 'approved'), (tid, 'pending')):
        with engine.write_tx(app_env) as conn:
            repo_documents.link_extraction_txn(conn, extraction, target, review_status=status)
        assert keyed.get(path).json()['server_state'] == 'failed'
        assert keyed.get(href).json()['attachment'] is None
        with engine.read_conn(app_env) as conn:
            assert repo_captures.capture_metrics(conn)['review_or_filed'] == 0
