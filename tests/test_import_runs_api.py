"""Keyed batch uploads against the mounted app, with no workers or real data."""
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_documents


@pytest.fixture
def keyed(app_env, monkeypatch):
    key = str(uuid4())
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    from app.web.app import create_app

    return TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)


def _files(*items):
    return [('files', ('Generated.jpg', raw, 'image/jpeg')) for raw in items]


def test_batch_discovery_and_exact_run_status(keyed, app_env, make_jpeg):
    help_response = keyed.get('/api/help')
    assert help_response.headers['X-FN-Caller'] == 'api'
    guide = help_response.json()
    capture = guide['workflows']['capture']
    assert capture['interface'] == 'multipart' and capture['start'] == 'GET /api/queues/processing'
    assert not keyed.get(capture['start'].split()[1]).json()['read_only']
    ops = capture['operations']
    submit = 'POST /api/import-runs'
    follow = 'GET /api/import-runs/{run_id}'
    for term in ('Direct HTTP', 'multipart', 'files', 'run_id', 'results', 'status_href', 'read_only', 'never retry'):
        assert term in ops[submit]
    for term in ('poll_seconds', 'duplicate', 'owner_run_id', 'detail_href'):
        assert term in ops[follow]
    path = submit.split()[1]
    schema = keyed.get(guide['openapi_path']).json()
    body = schema['paths'][path]['post']['requestBody']['content']['multipart/form-data']['schema']
    fields = schema['components']['schemas'][body['$ref'].split('/')[-1]]
    assert fields['required'] == ['files'] and fields['properties']['files']['type'] == 'array'

    old, new = make_jpeg(), make_jpeg(color=(40, 180, 40))
    initial = keyed.post(path, files=_files(old)).json()
    response = keyed.post(path, files=_files(old, new, new))
    assert response.status_code == 200 and response.headers['X-FN-Caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    batch = response.json()
    run = batch['run_id']
    assert run != initial['run_id'] and batch['status_href'] == follow.split()[1].format(run_id=run)
    prior, staged, repeat = batch['results']
    assert [item['status'] for item in batch['results']] == ['duplicate', 'staged', 'duplicate']
    assert prior['owner_run_id'] == initial['run_id'] and prior['doc_id'] == initial['results'][0]['doc_id']
    assert repeat['owner_run_id'] == staged['owner_run_id'] == run
    assert repeat['doc_id'] == staged['doc_id'] != prior['doc_id']
    assert prior['job_id'] is repeat['job_id'] is None and staged['job_id'] > 0
    for item, raw in zip(batch['results'], (old, new, new), strict=True):
        assert 'durable' not in item and 'client_capture_id' not in item
        assert item['detail_href'] == f"/api/documents/{item['doc_id']}"
        detail = keyed.get(item['detail_href']).json()
        assert detail['doc_id'] == item['doc_id']
        assert detail['sha256'] == item['sha256'] == sha256(raw).hexdigest()
        assert detail['transaction_ids'] == []

    status = keyed.get(batch['status_href'])
    assert status.headers['cache-control'] == 'no-store' and status.headers['X-FN-Caller'] == 'api'
    working = status.json()
    assert working['run_id'] == run and working['scope'] == 'owned_documents'
    assert 'Generated.jpg' not in status.text and 'storage_ref' not in status.text
    assert working['state'] == 'working' and working['poll_seconds'] > 0
    assert working['total'] == working['working'] == 1
    assert working['needs_you'] == working['settled'] == 0
    doc, = working['documents']
    assert doc['doc_id'] == staged['doc_id'] and doc['sha256'] == staged['sha256']
    assert doc['status'] == 'staged' and doc['detail_href'] == staged['detail_href']
    assert keyed.get(initial['status_href']).json()['documents'][0]['doc_id'] == prior['doc_id']
    with engine.write_tx(app_env) as conn:
        assert conn.execute('SELECT count(*) FROM jobs WHERE source_document_id IN (?,?)',
                            (prior['doc_id'], staged['doc_id'])).fetchone()[0] == 2
        origins = conn.execute("SELECT count(*) FROM capture_provenance WHERE channel='api'").fetchone()[0]
        assert origins == 4
        assert {row[0] for row in conn.execute('SELECT DISTINCT event_kind FROM capture_events')} == {
            'accepted', 'durable', 'deduplicated',
        }
        repo_documents.record_extraction_failure(conn, staged['doc_id'], reason='Generated', attempts=3)
    stopped = keyed.get(batch['status_href']).json()
    assert stopped['state'] == 'needs_you' and stopped['poll_seconds'] == 0
    assert stopped['needs_you'] == 1 and stopped['documents'][0]['extraction_failed']
    assert 'Generated' not in str(stopped)


def test_duplicate_only_run_does_not_claim_a_device_capture(keyed, make_jpeg):
    raw = make_jpeg()
    ack = keyed.post('/captures', files={'file': _files(raw)[0][1]},
                     data={'client_capture_id': str(uuid4())}).json()
    response = keyed.post('/api/import-runs', files=_files(raw, raw))
    assert response.status_code == 200
    batch = response.json()
    assert len(batch['results']) == 2
    for item in batch['results']:
        assert item['status'] == 'duplicate' and item['owner_run_id'] is None
        assert item['doc_id'] == ack['source_document_id'] and item['sha256'] == ack['sha256']
    status = keyed.get(batch['status_href']).json()
    assert status['run_id'] == batch['run_id'] and status['scope'] == 'owned_documents'
    assert status['documents'] == [] and status['total'] == status['poll_seconds'] == 0
    assert status['state'] == 'done'
    assert keyed.get(f"/captures/{ack['client_capture_id']}").json()['server_state'] == 'queued'


def _snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def test_held_batch_refused_after_read_only_switch(keyed, app_env, monkeypatch, make_jpeg, tmp_path):
    assert not keyed.get('/api/queues/processing').json()['read_only']
    request = keyed.build_request('POST', '/api/import-runs', files=_files(make_jpeg()))
    request.read()
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = _snapshot(app_env)
    assert keyed.send(request).status_code == 403
    assert _snapshot(app_env) == before
    assert not (tmp_path / 'data' / 'originals').exists()

    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    receipt = keyed.send(request).json()
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = _snapshot(app_env)
    assert keyed.get(receipt['status_href']).json()['run_id'] == receipt['run_id']
    assert keyed.send(request).status_code == 403
    assert _snapshot(app_env) == before


def test_unknown_or_unauthorized_inputs_never_create_a_run(keyed, app_env, make_jpeg, tmp_path):
    path = '/api/import-runs'
    files = _files(make_jpeg())
    before = _snapshot(app_env)
    for headers in ({}, {'Authorization': f'Bearer {uuid4()}'}):
        client = TestClient(keyed.app, headers=headers)
        assert client.post(path, files=files).status_code == 401
        assert client.get(f'{path}/1').status_code == 401
    assert keyed.get(f'{path}/99999').status_code == 404
    assert keyed.get(f'{path}/{2**63}').status_code == 422
    assert keyed.get(f'{path}/1?run_id=2').status_code == 422
    assert keyed.post(f'{path}?run_id=1', files=files).status_code == 422
    for invalid in ([], [('file', files[0][1])], files + [('client_capture_id', (None, str(uuid4())))],
                    files + [('files', (None, 'Generated text'))]):
        response = keyed.post(path, files=invalid)
        assert response.status_code == 422 and 'Generated text' not in response.text
    assert _snapshot(app_env) == before
    assert not (tmp_path / 'data' / 'originals').exists()
