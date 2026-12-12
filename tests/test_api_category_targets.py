"""Generated-data parity between the keyed one-month plan and Insights."""
from __future__ import annotations

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_category_targets as targets, repo_period_policy as periods
from tests.test_goals import _account, _budget, _category, _expense, _insert_goal


@pytest.fixture
def client(tmp_path, empty_db, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('HOME_CURRENCY', 'CAD')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('API_TOKEN', 'synthetic-target-test')
    monkeypatch.setattr(targets, 'next_month', lambda: '2027-01')
    get_settings.cache_clear()
    from app.web.app import create_app

    with engine.write_tx(empty_db) as conn:
        cat = _category(conn, 'Generated groceries')
        _budget(conn, cat, 10000)
        _budget(conn, cat, 11000, '2027-01')
        _insert_goal(conn, target_month='2027-12')
        _expense(conn, account_id=_account(conn), category_id=cat, posted_on='2026-06-02',
                 amount_cents=15000, external_id='source')
    http = TestClient(create_app(), headers={'Authorization': 'Bearer synthetic-target-test'})
    try:
        yield http
    finally:
        http.close()
        get_settings.cache_clear()


def _accounting(path):
    with engine.read_conn(path) as conn:
        return {table: [tuple(r) for r in conn.execute(f'SELECT * FROM {table}')]
                for table in ('budgets', 'goals', 'goal_ledger', 'transactions', 'transaction_splits')}


def test_help_to_saved_plan_and_live_readback(client, empty_db):
    guide = client.get('/api/help').json()
    workflow = guide['workflows']['planning']
    assert workflow['interface'] == 'json'
    method, root = workflow['start'].split()
    assert method == 'GET' and root == '/api/category-targets'
    for read in (f'GET {root}/{{category_key}}/{{source_month}}/spending', f'POST {root}/preview',
                 f'GET {root}/{{category_key}}/{{target_month}}'):
        instructions = workflow['operations'][read]
        assert '4,000,000' in instructions and 'direct keyed HTTP' in instructions and 'without redirects' in instructions
    paths = client.get(guide['openapi_path']).json()['paths']
    for op in (workflow['start'], f'GET {root}/{{category_key}}/{{source_month}}/spending',
               f'POST {root}/preview', f'POST {root}/save', f'GET {root}/{{category_key}}/{{target_month}}'):
        assert op in workflow['operations']
        method, path = op.split()
        contract = paths[path][method.lower()]
        assert '$ref' in contract['responses']['200']['content']['application/json']['schema']
        if method == 'POST':
            assert '$ref' in contract['requestBody']['content']['application/json']['schema']

    before = _accounting(empty_db)
    assert '2026-06' in client.get(root).json()['months']
    index = client.get(root, params={'month': '2026-06'})
    assert index.status_code == 200 and index.headers['x-fn-caller'] == 'api'
    assert index.headers['cache-control'] == 'no-store'
    listing = index.json()
    assert listing['targets'] == []
    card, = listing['overruns']
    assert card['name'] == 'Generated groceries' and card['can_plan'] and card['comparable']
    key, source, month = card['category_key'], listing['selected_month'], listing['target_month']
    assert (source, month) == ('2026-06', '2027-01')
    evidence = client.get(f'{root}/{key}/{source}/spending').json()
    split, = evidence['splits']
    assert evidence['source_actual_cents'] == split['net_cents'] == 15000
    assert evidence['source_budget_cents'] == 10000
    with engine.read_conn(empty_db) as conn:
        assert tuple(conn.execute('SELECT id, transaction_id FROM transaction_splits').fetchone()) == (
            split['split_id'], split['transaction_id'])
        shown = targets.preview(conn, key, source, month, 'CAD')
    draft = dict(category_key=key, source_month=source, target_month=month,
                 currency=listing['currency'], amount='125.03')
    preview = client.post(f'{root}/preview', json=draft).json()
    assert preview['token'] == shown['token'] and preview['splits'] == [split]
    assert preview['amount_cents'] == 12503 and preview['existing_cents'] is None
    assert (preview['standing_cents'], preview['monthly_cents']) == (10000, 11000)
    assert preview['revision'] == 0 and preview['can_save']
    with engine.read_conn(empty_db) as conn:
        assert targets.list_targets(conn) == []
    command = dict(draft, token=preview['token'], confirm=True)
    saved = client.post(f'{root}/save', json=command)
    assert saved.status_code == 200 and saved.json()['revision'] == 1
    assert client.post(f'{root}/save', json=command).json() == saved.json()
    result = f'{root}/{key}/{month}'
    current = client.get(result).json()
    assert current['actual_cents'] is None and current['delta_cents'] is None
    assert current['plan']['source_observed_cents'] == 15000
    assert current['plan']['reviewed_token'] == preview['token']
    listed, = client.get(root).json()['targets']
    assert (listed['category_key'], listed['target_month'], listed['amount_cents'], listed['revision']) == (
        key, month, 12503, 1)
    with engine.read_conn(empty_db) as conn:
        assert current['plan'] == targets.result(conn, key, month)['plan']
    page = client.get(f'/insights/targets/{key}/{month}?revision=1')
    assert 'Target saved: Generated groceries for January 2027' in page.text and '$125.03 CAD' in page.text
    assert f'/insights/targets/{key}/{month}' in client.get('/insights?month=2026-06').text
    assert _accounting(empty_db) == before

    with engine.write_tx(empty_db) as conn:
        txn = _expense(conn, account_id=conn.execute('SELECT id FROM accounts').fetchone()[0],
                       category_id=card['category_id'], posted_on='2027-01-05', amount_cents=13000,
                       external_id='observed')
    observed = client.get(result).json()
    assert observed['actual_cents'] == 13000 and observed['delta_cents'] == 497
    assert observed['splits'][0]['transaction_id'] == txn
    assert '$4.97 over target' in client.get(f'/insights/targets/{key}/{month}').text
    with engine.write_tx(empty_db) as conn:
        conn.execute("UPDATE accounts SET currency='EUR'")
        periods.close_period(conn, month, snapshot={}, exceptions=[], actor='test',
                             reason='generated close', operation_key='close-result')
    incompatible = client.get(result).json()
    assert incompatible['state'] == 'clean_closed' and not incompatible['compatible']
    assert incompatible['actual_cents'] is None and incompatible['delta_cents'] is None
    assert incompatible['splits'][0]['currency'] == 'EUR' and incompatible['plan'] == current['plan']
    assert 'Final result unavailable' in client.get(f'/insights/targets/{key}/{month}').text


ROOT = '/api/category-targets'
LISTING = ROOT + '?month=2026-06'
PREVIEW = ROOT + '/preview'
SAVE = ROOT + '/save'


def _draft(client):
    index = client.get(LISTING).json()
    return dict(category_key=index['overruns'][0]['category_key'], source_month=index['selected_month'],
                target_month=index['target_month'], currency=index['currency'], amount='0')


def _confirm(client, draft):
    return dict(draft, token=client.post(PREVIEW, json=draft).json()['token'], confirm=True)


def test_only_an_explicit_well_typed_authorized_command_can_save(client, empty_db):
    draft = _draft(client)
    command = _confirm(client, draft)
    key = draft['category_key']
    with closing(TestClient(client.app)) as anonymous:
        for path in (LISTING, f'{ROOT}/{key}/2026-06/spending', f'{ROOT}/{key}/2027-01'):
            assert anonymous.get(path).status_code == 401
        assert anonymous.post(PREVIEW, json=draft).status_code == 401
        assert anonymous.post(SAVE, json=command).status_code == 401
    empty = client.get(ROOT, params={'month': '2001-01'}).raise_for_status().json()
    assert empty['selected_month'] == '2001-01' and empty['overruns'] == [] and empty['currency_reviews'] == []
    for month in ('2026-13', '2026-6', '2026-00', '0000-01', ' 2026-06'):
        assert client.get(ROOT, params={'month': month}).status_code == 422
        assert client.post(PREVIEW, json=dict(draft, source_month=month)).status_code == 422
        assert client.post(SAVE, json=dict(command, target_month=month)).status_code == 422
    assert client.get(ROOT + '?month=2026-05&month=2026-06').status_code == 422
    for field in ('confirm', 'token', 'target_month', 'amount', 'currency'):
        assert client.post(SAVE, json={k: v for k, v in command.items() if k != field}).status_code == 422
    for changes in ({'confirm': False}, {'confirm': 1}, {'confirm': 'true'}, {'amount': -2},
                    {'amount': '1.123'}, {'amount': '-1'}, {'amount': '92233720368547758.08'},
                    {'amount': 0.0}, {'amount': '1e3'}, {'auto_fund': True}, {'token': ''}):
        assert client.post(SAVE, json=command | changes).status_code == 422
    assert client.post(PREVIEW, json=dict(draft, amount='-1')).status_code == 422
    for changes in ({'target_month': '2026-06'}, {'target_month': '2027-02'},
                    {'source_month': '2026-05'}, {'currency': 'EUR'}):
        assert client.post(PREVIEW, json=draft | changes).status_code == 409
        assert client.post(SAVE, json=command | changes).status_code == 409
    assert client.post(SAVE, json=dict(command, token='0' * 64)).status_code == 409
    assert client.get(f'{ROOT}/{key}/2027-01').status_code == 404
    with engine.read_conn(empty_db) as conn:
        assert not targets.list_targets(conn)
    assert client.post(SAVE, json=command).status_code == 200
    assert client.get(f'{ROOT}/{key}/2027-01').json()['plan']['amount_cents'] == 0


def test_stale_comparison_replacement_and_exact_recovery(client, empty_db):
    draft = _draft(client)
    stale = _confirm(client, draft)
    with engine.write_tx(empty_db) as conn:
        cat = conn.execute('SELECT category_id FROM budgets').fetchone()[0]
        _budget(conn, cat, 11500, '2027-01')
    assert client.post(SAVE, json=stale).status_code == 409
    first = _confirm(client, draft)
    assert client.post(SAVE, json=first).json()['revision'] == 1
    assert client.post(SAVE, json=dict(first, amount='12.34')).status_code == 409
    new = dict(draft, amount='12.34')
    shown = client.post(PREVIEW, json=new).json()
    assert shown['existing_cents'] == 0 and shown['existing_currency'] == 'CAD'
    assert shown['revision'] == 1 and shown['monthly_cents'] == 11500
    second = dict(new, token=shown['token'], confirm=True)
    receipt = client.post(SAVE, json=second).json()
    assert receipt['revision'] == 2
    with engine.write_tx(empty_db) as conn:
        _budget(conn, cat, 20000)
    assert client.get(LISTING).json()['overruns'] == []
    assert client.post(PREVIEW, json=new).status_code == 409
    assert client.post(SAVE, json=second).json() == receipt
    assert client.post(SAVE, json=first).status_code == 409
    listed, = client.get(LISTING).json()['targets']
    assert listed['revision'] == 2 and listed['amount_cents'] == 1234


def test_ambiguous_confirmation_cannot_write(client, empty_db):
    draft = _draft(client)
    command = _confirm(client, draft)
    for path, fields, duplicate in [(SAVE, command, '"confirm":false'),
                                    (SAVE, command, '"amount":"75"'),
                                    (PREVIEW, draft, '"target_month":"2029-10"')]:
        body = '{' + duplicate + ',' + json.dumps(fields)[1:]
        assert client.post(path, content=body, headers={'Content-Type': 'application/json'}).status_code == 422
    with engine.read_conn(empty_db) as conn:
        assert not targets.list_targets(conn)


def test_read_only_close_reopen_and_month_change(client, empty_db, monkeypatch):
    draft = _draft(client)
    command = _confirm(client, draft)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    read_only = client.get(LISTING).json()
    assert read_only['read_only'] and not read_only['overruns'][0]['can_plan']
    preview = client.post(PREVIEW, json=draft).json()
    assert not preview['can_save'] and preview['token'] is None
    assert client.post(SAVE, json=command).status_code == 403
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    with engine.write_tx(empty_db) as conn:
        periods.close_period(conn, '2027-01', snapshot={}, exceptions=[], actor='test',
                             reason='generated close', operation_key='close')
    locked = client.get(LISTING).json()
    assert locked['target_locked'] and not locked['overruns'][0]['can_plan']
    assert client.post(PREVIEW, json=draft).status_code == 409
    assert client.post(SAVE, json=command).status_code == 409
    with engine.write_tx(empty_db) as conn:
        assert periods.current_state(conn, '2027-01') == 'clean_closed'
        periods.reopen_period(conn, '2027-01', actor='test', reason='generated reopen', operation_key='reopen')
    assert client.post(SAVE, json=command).status_code == 409
    reopened = _confirm(client, draft)
    monkeypatch.setattr(targets, 'next_month', lambda: '2027-02')
    assert client.post(SAVE, json=reopened).status_code == 409
    with engine.read_conn(empty_db) as conn:
        assert not targets.list_targets(conn)


def test_mixed_currency_is_inspection_only(client, empty_db):
    draft = _draft(client)
    command = _confirm(client, draft)
    with engine.write_tx(empty_db) as conn:
        cat = conn.execute('SELECT category_id FROM budgets').fetchone()[0]
        conn.execute("UPDATE accounts SET currency='EUR'")
        _expense(conn, account_id=_account(conn), category_id=cat, posted_on='2026-06-05',
                 amount_cents=101, external_id='generated-cad')
    listing = client.get(LISTING).raise_for_status().json()
    assert listing['overruns'] == []
    review, = listing['currency_reviews']
    assert review['category_key'] == draft['category_key'] and not review['can_plan'] and not review['comparable']
    key = draft['category_key']
    evidence = client.get(f'{ROOT}/{key}/2026-06/spending').json()
    assert evidence['source_actual_cents'] is None
    assert [(s['net_cents'], s['currency']) for s in evidence['splits']] == [(15000, 'EUR'), (101, 'CAD')]
    assert client.post(PREVIEW, json=draft).status_code == 409
    assert client.post(SAVE, json=command).status_code == 409
    with engine.read_conn(empty_db) as conn:
        assert not targets.list_targets(conn)
