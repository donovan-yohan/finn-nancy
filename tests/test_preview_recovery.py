"""Lost preview redirects are not a reason to create another capture."""
import hashlib
import json

import pytest

from app.config import get_settings
from app.db import engine
from tests.test_structured_import_api import PREVIEW, ROOT, _id, _json, _snapshot, client
from tests.test_structured_imports import _ofx


RECOVER = f'{ROOT}/recover'
CSV = (b'date,description,amount,other\n'
       b'2026-06-10,Generated purchase,-10.00,-10.00\n')


def _fields(client):
    defaults = _json(client.get(ROOT))['defaults']
    return {**defaults, 'account_id': '7', 'period_start_on': '2026-06-01',
            'period_end_on': '2026-06-30', 'statement_issued_on': '2026-07-01',
            'opening_balance': '100.00', 'closing_balance': '90.00'}


def _lookup(fields, raw=CSV):
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'fields': fields}


def _preview(client, fields, raw=CSV):
    return client.post(PREVIEW, data=fields, files={'file': ('generated.csv', raw, 'text/csv')})


def test_discover_and_inspect_original_mapping_after_lost_redirect(client, empty_db):
    guide = client.get('/api/help')
    assert guide.headers['x-fn-api-client'] == 'bookkeeping'
    workflow = guide.json()['workflows']['import_statement']
    assert workflow['start'] == f'GET {ROOT}'
    ops = workflow['operations']
    assert RECOVER in ops[f'POST {PREVIEW}']
    instructions = ops[f'POST {RECOVER}']
    for term in ('sha256', 'fields', 'defaults', 'read-only', 'equivalent', 'not proof', 'detail_href'):
        assert term in instructions
    assert 'revision' in ops['GET /api/structured-imports/{import_id}']
    assert 'expected_revision' in ops['POST /review/import/{import_id}/confirm']

    fields = _fields(client)
    # Discard Location. Both mappings yield the same rows, but are distinct attempts.
    assert _preview(client, fields).status_code == 303
    other = {**fields, 'amount_column': 'other'}
    later = _id(_preview(client, other))
    latest = _json(client.get(f'{ROOT}/{later}'))
    first = latest['supersedes_import_id']
    assert first and first != later
    before = _snapshot(empty_db)
    result = _json(client.post(RECOVER, json=_lookup(fields)))
    assert result == {'match': 'equivalent_preview', 'import_id': first,
                      'source_document_id': latest['source_document_id'], 'detail_href': f'{ROOT}/{first}'}
    assert _json(client.post(RECOVER, json=_lookup(other)))['import_id'] == later
    detail = _json(client.get(result['detail_href']))
    assert detail['rows'] == latest['rows'] and detail['can_confirm'] and not detail['evaluated_at']
    assert _snapshot(empty_db) == before

    confirm = f"/review/import/{result['import_id']}/confirm"
    assert client.post(confirm, data={'expected_revision': detail['revision']}).status_code == 303
    after = _snapshot(empty_db)
    assert _json(client.post(RECOVER, json=_lookup(fields))) == result
    receipt = _json(client.get(result['detail_href']))
    assert receipt['status'] == 'confirmed' and receipt['staged_count'] == 1
    assert receipt['rows'][0]['statement_line_id'] and not receipt['can_confirm']
    assert _json(client.get(f'{ROOT}/{later}')) == latest
    assert _snapshot(empty_db) == after


@pytest.mark.parametrize('blank', ['default_currency', 'delimiter', 'date_format', 'date_column', 'description_column'])
def test_recovery_uses_same_blank_defaults_as_multipart(client, empty_db, blank):
    fields = {**_fields(client), 'currency_column': 'currency', blank: ''}
    raw = b'date,description,amount,currency\n2026-06-10,Generated purchase,-10.00,CAD\n'
    attempt = _id(_preview(client, fields, raw))
    before = _snapshot(empty_db)
    match = _json(client.post(RECOVER, json=_lookup(fields, raw)))
    detail = _json(client.get(match['detail_href']))
    assert match['import_id'] == detail['import_id'] == attempt
    assert detail['can_confirm'] and detail['rows'][0]['amount_cents'] == -1000
    _json(client.post(RECOVER, json=_lookup({**fields, 'default_currency': 'EUR'}, raw)), 404)
    assert _snapshot(empty_db) == before


def test_missing_or_different_choices_cannot_create_or_repair_evidence(client, empty_db, tmp_path):
    fields = _fields(client)
    before = _snapshot(empty_db)
    _json(client.post(RECOVER, json=_lookup(fields)), 404)
    assert _snapshot(empty_db) == before
    assert not any(p.is_file() for p in (tmp_path / 'data').rglob('*'))

    _id(_preview(client, fields))
    before = _snapshot(empty_db)
    for change in ({'amount_column': 'other'}, {'amount_column': 'missing'}, {'adapter_kind': 'ofx'},
                   {'account_id': '8'}, {'opening_balance': '100.01'},
                   {'statement_issued_on': ''}, {'period_start_on': '2026-06-10'}):
        _json(client.post(RECOVER, json=_lookup({**fields, **change})), 404)
    _json(client.post(RECOVER, json=_lookup(fields, CSV + b'\n')), 404)
    assert _snapshot(empty_db) == before
    with engine.read_conn(empty_db) as conn:
        storage_ref, = conn.execute('SELECT storage_ref FROM source_documents').fetchone()
    blob = tmp_path / 'data' / storage_ref
    blob.write_bytes(b'corrupt generated fixture')
    _json(client.post(RECOVER, json=_lookup(fields)), 409)
    assert blob.read_bytes() == b'corrupt generated fixture'
    blob.unlink()
    _json(client.post(RECOVER, json=_lookup(fields)), 409)
    assert not blob.exists() and _snapshot(empty_db) == before


def test_changed_review_context_and_ambiguous_attempts_stop(client, empty_db, monkeypatch):
    fields = _fields(client)
    first = _id(_preview(client, fields))
    monkeypatch.setenv('HOME_CURRENCY', 'EUR')
    get_settings.cache_clear()
    before = _snapshot(empty_db)
    _json(client.post(RECOVER, json=_lookup(fields)), 409)
    assert _snapshot(empty_db) == before
    second = _id(_preview(client, fields))
    assert first != second
    before = _snapshot(empty_db)
    _json(client.post(RECOVER, json=_lookup(fields)), 409)
    assert _snapshot(empty_db) == before


def test_recovery_works_read_only_without_enabling_confirmation(client, empty_db, monkeypatch):
    fields = {**_fields(client), 'amount_column': '', 'debit_column': 'out', 'credit_column': 'in',
              'delimiter': 'tab'}
    raw = b'date\tdescription\tout\tin\n2026-06-10\tGenerated purchase\t10.00\t\n'
    attempt = _id(_preview(client, fields, raw))
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = _snapshot(empty_db)
    match = _json(client.post(RECOVER, json=_lookup(fields, raw)))
    detail = _json(client.get(match['detail_href']))
    assert detail['import_id'] == attempt and not detail['can_confirm']
    assert detail['rows'][0]['amount_cents'] == -1000
    response = client.post(f'/review/import/{attempt}/confirm', data={'expected_revision': detail['revision']})
    assert response.status_code == 403 and _snapshot(empty_db) == before


def test_unretained_metadata_cannot_identify_a_preview(client, empty_db):
    fields = _fields(client)
    broken = CSV.replace(b'2026-06-10', b'invalid')
    _id(_preview(client, fields, broken))
    raw = _ofx(('2026-06-10', 'Generated purchase', '-10.00', 'generated-id'))
    ofx = {**fields, 'adapter_kind': 'ofx', 'closing_balance': '80.00'}
    first = _id(_preview(client, ofx, raw))
    assert _json(client.post(RECOVER, json=_lookup(ofx, raw)))['import_id'] == first
    conflict = {**ofx, 'closing_balance': '81.00'}
    assert _id(_preview(client, conflict, raw)) != first
    before = _snapshot(empty_db)
    _json(client.post(RECOVER, json=_lookup(fields, broken)), 409)
    _json(client.post(RECOVER, json=_lookup(conflict, raw)), 409)
    assert _snapshot(empty_db) == before


def test_private_body_requires_key_and_complete_unambiguous_choices(client, empty_db):
    fields = _fields(client)
    query = _lookup(fields)
    before = _snapshot(empty_db)
    request = client.build_request('POST', RECOVER, json=query)
    del request.headers['authorization']
    assert client.send(request).status_code == 401
    for invalid in ({'sha256': query['sha256']}, {**query, 'file': 'private-file'},
                    {**query, 'sha256': 'private-invalid'}, _lookup({**fields, 'adapter_kind': 'pdf'}),
                    _lookup({**fields, 'unknown': 'private-value'}), _lookup({**fields, 'account_id': True}),
                    _lookup({key: value for key, value in fields.items() if key != 'amount_column'})):
        _json(client.post(RECOVER, json=invalid), 422)
    duplicate = json.dumps(query).replace('"fields": {', '"fields": {"amount_column": "private-value",')
    _json(client.post(RECOVER, content=duplicate, headers={'content-type': 'application/json'}), 422)
    _json(client.post(RECOVER + '?unexpected=1', json=query), 422)
    assert _snapshot(empty_db) == before
