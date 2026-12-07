"""Generated account-group navigation, form authority and durable readback."""
from __future__ import annotations

from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine
from tests.test_account_groups import _account, _post, _statement
from tests.test_design_adoption import Markup

BASE = 'http://household.example.invalid'
GROUPS = '/statements/account-groups'
ORIGIN = {'Origin': BASE}
KEY = 'synthetic-account-groups-key'


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', KEY)
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    from app.web.app import create_app

    return TestClient(create_app(), base_url=BASE, follow_redirects=False)


def _members(page):
    assert page.status_code == 200
    return [attrs['value'] for tag, attrs in Markup(page.text).elements
            if tag == 'input' and attrs.get('name') == 'member' and attrs.get('type') == 'checkbox']


def _submit(client, path, fields, headers=None):
    return client.post(path, content=urlencode(fields), headers={
        'Content-Type': 'application/x-www-form-urlencoded', **(headers or {}),
    })


def _revision(page):
    assert page.status_code == 200
    versions = [attrs['value'] for tag, attrs in Markup(page.text).elements
                if tag == 'input' and attrs.get('name') == 'revision']
    assert len(versions) == 1
    return versions[0]


def test_account_group_is_reachable_and_saved_without_writing_ledger(client, app_env):
    root = client.get('/statements')
    assert root.status_code == 200
    assert ('a', GROUPS) in [(tag, attrs.get('href')) for tag, attrs in Markup(root.text).elements]
    index = client.get(GROUPS)
    assert index.status_code == 200 and index.headers['cache-control'] == 'no-store'
    assert 'Create group' in index.text
    tokens = _members(client.get(GROUPS + '/new'))
    assert len(tokens) >= 2 and len(set(tokens)) == len(tokens)

    with engine.read_conn(app_env) as conn:
        before = [tuple(row) for row in conn.execute('SELECT * FROM transactions ORDER BY id')]
    saved = _submit(client, GROUPS, [('name', 'Cash & bills'), ('member', tokens[0]), ('member', tokens[1])], ORIGIN)
    assert saved.status_code == 303
    url = saved.headers['location']
    assert url.startswith(GROUPS + '/')
    detail = client.get(url)
    assert detail.status_code == 200 and 'Cash &amp; bills' in detail.text
    assert 'No balance available' in detail.text
    assert client.get(url + '?through=2026-02-30').status_code == 400
    assert 'Cash &amp; bills' in client.get(GROUPS).text

    edit = client.get(url + '/edit')
    revision = _revision(edit)
    edited = _submit(client, url, {'name': 'Utilities reserve', 'member': tokens[1], 'revision': revision}, ORIGIN)
    assert edited.status_code == 303
    assert _submit(client, url, {'name': 'Stale rename', 'member': tokens[0], 'revision': revision}, ORIGIN).status_code == 409
    assert 'Utilities reserve' in client.get(url).text
    remove = client.get(url + '/remove')
    assert 'Utilities reserve' in remove.text
    assert client.get(url).status_code == 200
    assert _submit(client, url + '/remove', {'revision': _revision(remove)}, ORIGIN).status_code == 303
    assert client.get(url).status_code == 404 and 'Utilities reserve' not in client.get(GROUPS).text
    with engine.read_conn(app_env) as conn:
        assert [tuple(row) for row in conn.execute('SELECT * FROM transactions ORDER BY id')] == before


def test_account_group_writes_use_current_bearer_or_same_origin_and_honor_read_only(client, monkeypatch):
    token = _members(client.get(GROUPS + '/new'))[0]
    fields = {'name': 'Generated reserve', 'member': token}
    assert _submit(client, GROUPS, fields).status_code == 403
    assert _submit(client, GROUPS, fields, {'Origin': 'http://other.example.invalid'}).status_code == 403
    assert _submit(client, GROUPS, fields, ORIGIN | {'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert _submit(client, GROUPS, fields, ORIGIN | {'Authorization': 'Bearer wrong'}).status_code == 401
    assert _submit(client, GROUPS, list(fields.items()) + [('member', token)], ORIGIN).status_code == 400
    assert _submit(client, GROUPS, fields | {'member': '0' * 32}, ORIGIN).status_code == 400
    auth = {'Authorization': f'Bearer {KEY}'}
    created = _submit(client, GROUPS, fields, auth)
    assert created.status_code == 303
    url = created.headers['location']
    edit = client.get(url + '/edit')
    revision = _revision(edit)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert _submit(client, GROUPS, fields | {'name': 'No create'}, auth).status_code == 403
    assert _submit(client, url, fields | {'name': 'No change', 'revision': revision}, ORIGIN).status_code == 403
    assert _submit(client, url + '/remove', {'revision': revision}, auth).status_code == 403
    assert 'Generated reserve' in client.get(url).text


def test_cards_show_separate_owed_and_credit_with_exact_source_and_cutoff(client, app_env):
    with engine.write_tx(app_env) as conn:
        debt, debt_key = _account(conn, 'Generated debt card', kind='credit')
        credit, credit_key = _account(conn, 'Generated overpaid card', kind='credit')
        _post(conn, debt, '2025-01-03', -30_000)
        _post(conn, credit, '2025-01-03', 4_000)
        owed_doc = _statement(conn, debt, '2025-01-31', -30_000, printed=30_000)
        credit_doc = _statement(conn, credit, '2025-02-01', 4_000)

    created = _submit(client, GROUPS, [('name', 'Generated cards'),
                                      ('member', debt_key), ('member', credit_key)], ORIGIN)
    assert created.status_code == 303
    url = created.headers['location']
    detail = client.get(url)
    assert detail.status_code == 200
    assert '300.00' in detail.text and '40.00' in detail.text and '260.00' not in detail.text
    assert 'amount owed' in detail.text.lower() and 'card credits' in detail.text.lower()
    links = {attrs.get('href') for tag, attrs in Markup(detail.text).elements if tag == 'a'}
    for doc_id, account_name in ((owed_doc, 'Generated debt card'), (credit_doc, 'Generated overpaid card')):
        link = f'/review/statement/{doc_id}'
        assert link in links
        evidence = client.get(link)
        assert evidence.status_code == 200 and account_name in evidence.text

    partial = client.get(url + '?through=2025-01-31')
    assert partial.status_code == 200 and 'partial' in partial.text.lower()
    assert 'Generated overpaid card' in partial.text and f'/review/statement/{credit_doc}' not in partial.text
    assert '300.00' in partial.text and '40.00' not in partial.text


def test_duplicate_name_edit_preserves_draft_without_advancing_revision(client):
    first, second, *_ = _members(client.get(GROUPS + '/new'))
    a = _submit(client, GROUPS, {'name': 'Generated cash', 'member': first}, ORIGIN)
    b = _submit(client, GROUPS, {'name': 'Generated reserve', 'member': first}, ORIGIN)
    assert a.status_code == b.status_code == 303
    url = a.headers['location']
    through = '?through=2025-01-31'
    revision = _revision(client.get(url + '/edit' + through))
    draft = {'name': 'Generated reserve', 'member': second, 'revision': revision}
    conflict = _submit(client, url + through, draft, ORIGIN)
    assert conflict.status_code == 409 and 'already has that name' in conflict.text
    fields = [attrs for tag, attrs in Markup(conflict.text).elements if tag == 'input']
    assert any(f.get('name') == 'name' and f.get('value') == draft['name'] for f in fields)
    assert [f['value'] for f in fields if f.get('name') == 'member' and 'checked' in f] == [second]
    assert _revision(client.get(url + '/edit')) == revision
    corrected = _submit(client, url + through, draft | {'name': 'Corrected draft'}, ORIGIN)
    assert corrected.status_code == 303 and corrected.headers['location'] == url + through


def test_stale_remove_preserves_the_displayed_cutoff(client):
    member = _members(client.get(GROUPS + '/new'))[0]
    fields = {'name': 'Generated reserve', 'member': member}
    created = _submit(client, GROUPS, fields, ORIGIN)
    assert created.status_code == 303
    url = created.headers['location']
    cutoff = '?through=2025-01-31'
    revision = _revision(client.get(url + '/remove' + cutoff))
    changed = _submit(client, url, fields | {'name': 'Renamed reserve', 'revision': revision}, ORIGIN)
    assert changed.status_code == 303
    refused = _submit(client, url + '/remove' + cutoff, {'revision': revision}, ORIGIN)
    assert refused.status_code == 409
    assert url + cutoff in [a.get('href') for tag, a in Markup(refused.text).elements if tag == 'a']
    assert 'Renamed reserve' in client.get(url + cutoff).text


def test_identical_account_labels_have_a_ledger_reference_not_a_bank_reference(client, app_env):
    refs = ('generated-external-alpha', 'generated-external-bravo')
    for ref in refs:
        created = _submit(client, '/manage/accounts', {
            'name': 'Generated duplicate', 'institution': 'Example Bank',
            'kind': 'chequing', 'external_ref': ref,
        }, ORIGIN)
        assert created.status_code == 303
    with engine.read_conn(app_env) as conn:
        accounts = conn.execute('''SELECT a.id, i.incarnation FROM accounts a
            JOIN activity_reference_incarnations i ON i.account_id=a.id
            WHERE a.name='Generated duplicate' ORDER BY a.id''').fetchall()
    assert len(accounts) == 2

    picker = client.get(GROUPS + '/new')
    assert set(row['incarnation'] for row in accounts) <= set(_members(picker))
    manage = client.get('/manage')
    assert manage.status_code == 200
    for row in accounts:
        label = f"Ledger #{row['id']}"
        assert label in picker.text and label in manage.text

    selected = _submit(client, GROUPS, {'name': 'Chosen duplicate', 'member': accounts[1]['incarnation']}, ORIGIN)
    assert selected.status_code == 303
    detail = client.get(selected.headers['location'])
    assert detail.status_code == 200
    assert f"Ledger #{accounts[1]['id']}" in detail.text
    assert f"Ledger #{accounts[0]['id']}<" not in detail.text
    assert all(ref not in picker.text and ref not in detail.text for ref in refs)
