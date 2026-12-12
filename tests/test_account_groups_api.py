"""Keyed account-group workflows on generated ledger and statement evidence."""
from __future__ import annotations

import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_statement_expectations
from tests.test_account_groups import _account, _post, _statement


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
    from app.web.app import create_app

    client = TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)
    try:
        yield client
    finally:
        client.close()
        get_settings.cache_clear()


def _json(response, status=200):
    assert response.status_code == status
    assert response.headers['content-type'] == 'application/json'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-fn-api-client'] == 'bookkeeping'
    assert not any(term in response.text for term in (
        'generated/', 'storage_ref', 'external_ref', 'generated-private', 'incarnation', 'operation_key',
    ))
    return response.json()


def _discover(client):
    help_response = client.get('/api/help')
    assert help_response.status_code == 200 and help_response.headers['x-fn-caller'] == 'api'
    workflow = help_response.json()['workflows']['account_groups']
    assert workflow['interface'] == 'json'
    method, root = workflow['start'].split()
    assert method == 'GET' and root == '/api/account-groups'
    operations = workflow['operations']
    assert 'member_keys' in operations[f'POST {root}']
    assert 'through' in operations[f'GET {root}/{{group_id}}']
    assert 'revision' in operations[f'POST {root}/{{group_id}}']
    assert 'revision' in operations[f'POST {root}/{{group_id}}/remove']
    assert 'receipt' in workflow['verify']
    return root


def test_keyed_account_group_round_trip_and_dated_evidence(client, empty_db):
    with engine.write_tx(empty_db) as conn:
        debt, _ = _account(conn, 'Generated card', kind='credit')
        credit, _ = _account(conn, 'Generated card', kind='credit')
        conn.execute("UPDATE accounts SET external_ref='generated-private' WHERE id=?", (debt,))
        _post(conn, debt, '2025-01-03', -30_000)
        _post(conn, credit, '2025-01-03', 4_000)
        debt_doc = _statement(conn, debt, '2025-01-31', -30_000, printed=30_000)
        credit_doc = _statement(conn, credit, '2025-02-01', 4_000)

    root = _discover(client)
    initial = _json(client.get(root))
    assert initial['groups'] == [] and initial['read_only'] is False
    accounts = {a['account_id']: a for a in initial['accounts']}
    keys = [accounts[credit]['key'], accounts[debt]['key']]
    assert len(set(keys)) == 2
    draft = {'name': 'Generated cards', 'member_keys': keys}
    receipt = _json(client.post(root, json=draft), 201)
    group_id = receipt['group']['id']
    saved = dict(draft, id=group_id, revision=1)
    assert receipt == {'status': 'created', 'group': saved}
    assert _json(client.get(root))['groups'] == [saved]
    detail = f'{root}/{group_id}'
    ui = f'/statements/account-groups/{group_id}'
    cutoff = '?through=2025-01-31'
    partial = _json(client.get(detail + cutoff))
    assert partial['group'] == saved and partial['through'] == '2025-01-31'
    assert partial['coverage'] == 'partial' and partial['available_count'] == 1
    assert partial['rows'][0] == {
        'member': accounts[credit], 'reason': 'no_assertion', 'source_document_id': None,
        'asof_date': None, 'signed_cents': None, 'review_path': None,
    }
    assert partial['totals'][0]['card_credit_cents'] == 0
    ui_partial = client.get(ui + cutoff)
    assert ui_partial.status_code == 200 and 'Partial subtotal' in ui_partial.text
    assert f'/review/statement/{credit_doc}' not in ui_partial.text

    full = _json(client.get(detail + '?through=2025-02-02'))
    assert full['coverage'] == 'complete' and full['member_count'] == full['available_count'] == 2
    assert full['totals'] == [{
        'currency': 'CAD', 'mode': 'credit', 'member_count': 2, 'available_count': 2,
        'min_asof_date': '2025-01-31', 'max_asof_date': '2025-02-01',
        'signed_cents': None, 'owed_cents': 30_000, 'card_credit_cents': 4_000,
    }]
    page = client.get(ui + '?through=2025-02-02')
    assert page.status_code == 200 and '300.00' in page.text and '40.00' in page.text
    workflows = client.get('/api/help').raise_for_status().json()['workflows']
    statement = workflows['correct_statement']['start']
    assert statement == 'GET /api/review/statements/{doc_id}'
    for row, (account, doc, day, amount) in zip(full['rows'], [
        (credit, credit_doc, '2025-02-01', 4_000), (debt, debt_doc, '2025-01-31', -30_000),
    ], strict=True):
        assert row == {
            'member': accounts[account], 'reason': 'available', 'source_document_id': doc,
            'asof_date': day, 'signed_cents': amount, 'review_path': f'/review/statement/{doc}',
        }
        assert row['review_path'] in page.text
        human = client.get(row['review_path'])
        assert human.status_code == 200 and human.headers['content-type'].startswith('text/html')
        evidence = _json(client.get(statement.split()[1].format(doc_id=row['source_document_id'])))
        assert evidence['doc_id'] == doc and evidence['review']['account_id'] == account
        assert evidence['review']['period_end_on'] == day
    assert 'correct_statement' in workflows['account_groups']['operations']['GET /api/account-groups/{group_id}']

    edit = {'name': 'Generated debt only', 'member_keys': keys[1:], 'revision': saved['revision']}
    replacement = _json(client.post(detail, json=edit))
    updated = dict(edit, id=group_id, revision=2)
    assert replacement == {'status': 'replaced', 'group': updated}
    readback = _json(client.get(detail + cutoff))
    assert readback['group'] == updated and readback['rows'] == full['rows'][1:]
    assert readback['coverage'] == 'complete'
    page = client.get(ui)
    assert updated['name'] in page.text and f'/review/statement/{credit_doc}' not in page.text
    removed = _json(client.post(detail + '/remove', json={'revision': readback['group']['revision']}))
    assert removed == {'status': 'removed', 'group': updated}
    _json(client.get(detail), 404)
    assert _json(client.get(root)) == initial
    assert client.get(ui).status_code == 404


def test_missing_receipts_recover_by_read_not_replay(client, empty_db):
    with engine.write_tx(empty_db) as conn:
        _account(conn, 'Generated savings')
        _account(conn, 'Generated chequing')
    root = _discover(client)
    choices = _json(client.get(root))['accounts']
    keys = [a['key'] for a in choices]
    draft = {'name': 'Reserve', 'member_keys': keys}

    # Deliberately discard each response body, including the new ID.
    assert client.post(root, json=draft).status_code == 201
    saved, = _json(client.get(root))['groups']
    assert (saved['name'], saved['member_keys']) == ('Reserve', keys)
    detail = f"{root}/{saved['id']}"
    assert _json(client.get(detail))['group'] == saved
    _json(client.post(root, json=dict(draft, name='RESERVE')), 409)
    change = {'name': 'Bills', 'member_keys': keys[::-1], 'revision': saved['revision']}
    assert client.post(detail, json=change).status_code == 200
    revised = _json(client.get(detail))['group']
    assert revised == dict(change, id=saved['id'], revision=2)
    _json(client.post(detail, json=dict(change, name='Lost edit')), 409)
    _json(client.post(detail + '/remove', json={'revision': saved['revision']}), 409)
    assert _json(client.get(root))['groups'] == [revised]
    remove = {'revision': revised['revision']}
    assert client.post(detail + '/remove', json=remove).status_code == 200
    assert _json(client.get(root))['groups'] == []
    _json(client.get(detail), 404)
    _json(client.post(detail, json=change), 404)
    _json(client.post(detail + '/remove', json=remove), 404)


def test_group_authority_and_strict_input_refusals_preserve_definition(client, empty_db, monkeypatch):
    with engine.write_tx(empty_db) as conn:
        _account(conn, 'Generated cash')
    root = _discover(client)
    account, = _json(client.get(root))['accounts']
    key = account['key']
    draft = {'name': 'First', 'member_keys': [key]}
    group = _json(client.post(root, json=draft), 201)['group']
    detail = f"{root}/{group['id']}"
    remove = detail + '/remove'
    rename = dict(draft, name='Updated', revision=group['revision'])
    writes = [(root, dict(draft, name='New')), (detail, rename), (remove, {'revision': 1})]
    unkeyed = TestClient(client.app)
    for headers in ({}, {'Authorization': 'Bearer invalid'}):
        for path in (root, detail):
            assert unkeyed.get(path, headers=headers).status_code == 401
        for path, body in writes:
            assert unkeyed.post(path, json=body, headers=headers).status_code == 401
    for selection in ([], key, [key, key], [account['account_id']], [False], ['a' * 32], [key] * 33):
        _json(client.post(detail, json=dict(rename, member_keys=selection)), 422)
    for revision in (True, '1', 1.0, 0, None):
        _json(client.post(detail, json=dict(rename, revision=revision)), 422)
        _json(client.post(remove, json={'revision': revision}), 422)
    _json(client.post(detail, json=draft), 422)
    _json(client.post(remove, json=rename), 422)
    _json(client.post(root, json=dict(draft, name='   ')), 422)
    _json(client.post(root, json=dict(draft, name='generated-private', extra=True)), 422)
    for query in ('through=2025-02-30', 'through=9999-12-31', 'through=20250101', 'through=',
                  'through=2025-01-01&through=2025-01-02', 'thru=2025-01-31'):
        _json(client.get(detail + '?' + query), 400)
    _json(client.post(remove, content='{"revision":2,"revision":1}',
                      headers={'Content-Type': 'application/json'}), 422)
    _json(client.post(remove + '?revision=2', json={'revision': 1}), 422)
    _json(client.post(remove, data={'revision': 1}), 415)
    _json(client.post(remove, content=b'{"revision":', headers={'Content-Type': 'application/json'}), 422)
    _json(client.post(root, json=dict(draft, name='x' * 16_384)), 413)
    assert _json(client.get(detail))['group'] == group

    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    for path, body in writes:
        _json(client.post(path, json=body), 403)
    index = _json(client.get(root))
    assert index['read_only'] is True and index['groups'] == [group]
    assert _json(client.get(detail))['group'] == group


def test_cash_zero_and_unusable_evidence_are_not_interchangeable(client, empty_db):
    with engine.write_tx(empty_db) as conn:
        cash, _ = _account(conn, 'Generated cash')
        foreign, _ = _account(conn, 'Generated foreign', currency='USD')
        prior = _statement(conn, cash, '2025-01-31', -125)
        latest = _statement(conn, cash, '2025-02-28', 0)
        foreign_doc = _statement(conn, foreign, '2025-02-12', 8_000, currency='USD')
    root = _discover(client)
    keys = [a['key'] for a in _json(client.get(root))['accounts']]
    draft = {'name': 'Shared cash', 'member_keys': keys}
    group = _json(client.post(root, json=draft), 201)['group']
    detail = f"{root}/{group['id']}"
    jan = _json(client.get(detail + '?through=2025-01-31'))
    assert jan['totals'][0]['mode'] == 'cash' and jan['totals'][0]['signed_cents'] == -125
    assert jan['rows'][0]['source_document_id'] == prior
    cutoff = detail + '?through=2025-02-28'
    feb = _json(client.get(cutoff))
    assert feb['coverage'] == 'partial' and feb['home_currency'] == 'CAD'
    assert [(t['currency'], t['signed_cents']) for t in feb['totals']] == [('CAD', 0), ('USD', None)]
    assert [(r['reason'], r['source_document_id'], r['signed_cents']) for r in feb['rows']] == [
        ('available', latest, 0), ('unsupported_currency', foreign_doc, None),
    ]
    with engine.write_tx(empty_db) as conn:
        _, detached = repo_statement_expectations.detach_document_source(
            conn, latest, actor='fixture', reason='revoked evidence',
        )
        assert detached
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (foreign,))
    current = _json(client.get(cutoff))
    assert current['coverage'] == 'unavailable' and current['available_count'] == 0
    assert current['group'] == group
    assert [r['reason'] for r in current['rows']] == ['untrusted_source', 'inactive_account']
    assert all(r['review_path'] is None and r['source_document_id'] is None for r in current['rows'])
    assert all(t['signed_cents'] is None for t in current['totals'])
    assert [a['key'] for a in _json(client.get(root))['accounts']] == keys[:1]
    _json(client.post(root, json=dict(draft, name='Cannot add retired')), 422)
    retained = _json(client.post(detail, json=dict(draft, revision=group['revision'])))
    assert retained['group']['member_keys'] == keys
