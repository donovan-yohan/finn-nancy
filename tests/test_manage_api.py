"""Generated HTTP journeys through the keyed Manage reader and shared forms."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_card_holders, repo_close, repo_statement_expectations as policies


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', 'generated-manage-test')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    from app.web.app import create_app

    return TestClient(create_app(), headers={'Authorization': 'Bearer generated-manage-test'},
                      follow_redirects=False)  # No lifespan, workers or providers.


def snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def inspect(client, month=None):
    response = client.get('/api/manage', params={'month': month} if month else {})
    assert response.status_code == 200 and response.headers['x-fn-caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['month'] == (month or date.today().strftime('%Y-%m'))
    return data


def one(rows, **match):
    row, = [row for row in rows if match.items() <= row.items()]
    return row


def save(client, path, fields):
    result = client.post(path, data=fields)
    assert result.status_code == 303 and result.headers['x-fn-caller'] == 'api'
    assert result.headers['location'] == '/manage'


def test_keyed_editor_is_private_read_only_and_month_specific(client, app_env, monkeypatch):
    before = snapshot(app_env)
    data = inspect(client)
    assert data.keys() == {'read_only', 'month', 'accounts', 'categories', 'cardholders', 'choices'}
    assert not data['read_only']
    assert data['choices'] == {
        'account_kinds': ['cash', 'chequing', 'credit', 'investment', 'savings'],
        'category_kinds': ['expense', 'income', 'transfer'],
        'brand_owners': ['finn', 'nancy', 'shared'],
        'statement_configurations': ['configured', 'unconfigured'],
        'statement_requirement_modes': ['required', 'no_statement'],
        'statement_cadences': ['monthly', 'quarterly', 'annual', 'none'],
    }
    assert TestClient(client.app).get('/api/manage').status_code == 401
    assert client.get('/api/manage', headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert client.post('/manage/accounts', headers={'Authorization': 'Bearer wrong'},
                       data={'name': 'Generated refused', 'kind': 'cash'}).status_code == 401
    for query in ('month=', 'month=2026-13', 'month=2026-04&month=2026-05', 'month=%202026-05', 'period=2026-05'):
        result = client.get('/api/manage?' + query)
        assert result.status_code == 400 and result.headers['cache-control'] == 'no-store'
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert inspect(client, data['month']) == data | {'read_only': True}
    assert snapshot(app_env) == before


def test_discover_create_edit_and_verify_exact_manage_rows(client, app_env):
    with engine.write_tx(app_env) as conn:
        repo_card_holders.observe(conn, '0021')
        scoped_id = conn.execute('SELECT id FROM accounts ORDER BY id LIMIT 1').fetchone()[0]
        repo_card_holders.set_name(conn, '0021', 'Generated override', account_id=scoped_id)
    guide = client.get('/api/help').json()['workflows']['manage']
    assert guide['start'] == 'GET /api/manage'
    assert '--form' in guide['operations'][guide['start']] and 'consent' in guide['handoff']
    before = inspect(client)
    choices = before['choices']
    account_fields = {'name': 'Generated card', 'kind': 'credit', 'institution': 'Generated issuer',
                      'external_ref': 'generated-reference'}
    assert account_fields['kind'] in choices['account_kinds']
    save(client, '/manage/accounts', account_fields)
    account = one(inspect(client)['accounts'], **account_fields)
    assert account.keys() == {'id', 'name', 'kind', 'institution', 'external_ref', 'currency', 'is_active',
                              'opening', 'statement_policy', 'latest_statement_policy', 'prepared', 'requirement'}
    assert account['id'] not in {row['id'] for row in before['accounts']}
    assert account['currency'] == 'CAD' and account['is_active'] == 1 and account['opening'] is None
    assert account['statement_policy']['effective_from_month'] is None
    path = f"/manage/accounts/{account['id']}"
    save(client, path, account_fields | {'is_active': '0', 'name': 'Retired card'})
    assert one(inspect(client)['accounts'], id=account['id']) == account | {'is_active': 0, 'name': 'Retired card'}

    fields = {'name': 'Generated outings', 'kind': 'expense', 'brand_owner': 'shared', 'color': '#123456'}
    assert fields['kind'] in choices['category_kinds'] and fields['brand_owner'] in choices['brand_owners']
    save(client, '/manage/categories', fields)
    category = one(inspect(client)['categories'], **fields)
    updated = {'name': 'Generated outings 2', 'brand_owner': 'nancy', 'color': '#2468AC'}
    save(client, f"/manage/categories/{category['id']}", updated)
    assert one(inspect(client)['categories'], id=category['id']) == {'id': category['id'], 'kind': 'expense', **updated}

    card = one(before['cardholders'], card_last4='0021', account_id=None)
    assert card.keys() == {'id', 'card_last4', 'account_id', 'display_name', 'is_named', 'first_seen_at'}
    scoped = one(before['cardholders'], card_last4='0021', account_id=scoped_id)
    assert card['is_named'] is False and card['display_name'] == ''
    for name in ('Generated Jo', ''):
        save(client, f"/manage/cardholders/{card['card_last4']}",
             {'display_name': name, 'cardholder_id': card['id'], 'account_id': ''})
        cards = inspect(client)['cardholders']
        assert one(cards, id=card['id']) == card | {'display_name': name, 'is_named': bool(name)}
        assert one(cards, id=scoped['id']) == scoped
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM capture_transport_consents').fetchone()


def _colliding_cards(db):
    with engine.write_tx(db) as conn:
        repo_card_holders.set_name(conn, '0021', 'Generated household')
        repo_card_holders.observe(conn, '0021', account_id=1)
        repo_card_holders.set_name(conn, '0021', 'Generated sibling', account_id=2)
        repo_card_holders.observe(conn, '1000', account_id=1)


def assert_card_change(before, after, card, name):
    expected = {row['id']: row for row in before}
    expected[card['id']] = card | {'display_name': name, 'is_named': bool(name)}
    assert len(after) == len(expected)
    assert {row['id']: row for row in after} == expected


def test_cardholder_save_requires_one_observed_identity(client, app_env):
    _colliding_cards(app_env)
    before = inspect(client)['cardholders']
    card = one(before, card_last4='0021', account_id=1)
    fields = {'cardholder_id': card['id'], 'account_id': card['account_id'], 'display_name': 'Generated Jo'}
    path = f"/manage/cardholders/{card['card_last4']}"
    original = snapshot(app_env)
    for caller in (client, TestClient(client.app, follow_redirects=False)):
        for suffix, data in [
            ('0021', {'display_name': 'Ambiguous'}),
            ('1000', {'display_name': 'Scoped only'}),
            ('9999', {'display_name': 'Unseen'}),
            ('1000', fields),
            ('0021', fields | {'account_id': ''}),
            ('0021', fields | {'account_id': 2}),
            ('0021', fields | {'cardholder_id': 9999}),
        ]:
            assert caller.post('/manage/cardholders/' + suffix, data=data).status_code == 409
        for invalid in ({'display_name': 'Partial', 'account_id': 1},
                        {'display_name': 'Partial', 'cardholder_id': card['id']},
                        fields | {'cardholder_id': ''}, fields | {'display_name': ['First', 'Second']},
                        fields | {'account_id': [2, 1]}, fields | {'cardholder_id': [1, card['id']]}):
            assert caller.post(path, data=invalid).status_code == 400
        assert snapshot(app_env) == original
    for name in ('Generated Jo', ''):
        save(client, path, fields | {'display_name': name})
        assert_card_change(before, inspect(client)['cardholders'], card, name)


def test_cardholder_rechecks_identity_when_the_writer_is_acquired(client, app_env, monkeypatch):
    from contextlib import contextmanager

    _colliding_cards(app_env)
    before = inspect(client)['cardholders']
    card = one(before, card_last4='0021', account_id=1)
    write = engine.write_tx

    @contextmanager
    def replace_before_lock(db):
        with write(db) as conn:
            conn.execute('UPDATE card_holders SET id=700 WHERE id=?', (card['id'],))
        with write(db) as conn:
            yield conn

    monkeypatch.setattr(engine, 'write_tx', replace_before_lock)
    response = client.post('/manage/cardholders/0021', data={
        'cardholder_id': card['id'], 'account_id': 1, 'display_name': 'Stale name'})
    assert response.status_code == 409
    assert one(inspect(client)['cardholders'], id=700) == card | {'id': 700}


def test_browser_saves_only_the_selected_cardholder(client, app_env, tmp_path, monkeypatch):
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server

    _colliding_cards(app_env)
    data = inspect(client)
    before = data['cardholders']
    card = one(before, card_last4='0021', account_id=1)
    account = one(data['accounts'], id=card['account_id'])
    with _server() as origin, _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=1280, height=960, deviceScaleFactor=1, mobile=False)
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Page.navigate', url=origin + '/manage')
        tab.click("document.querySelector('#cardholders > summary')")
        tab.until("document.querySelector('#cardholders').open")
        tab.evaluate("""new Promise(requestAnimationFrame).then(() => Promise.all(
            document.querySelector('#cardholders').getAnimations().map(animation => animation.finished)))""")
        tab.evaluate("document.querySelector('#cardholders').scrollIntoView({behavior:'instant'})")
        tab.sample('manage-cardholders')
        row = ("[...document.querySelectorAll('#cardholders tbody tr')].find(tr => "
               f"tr.cells[0].textContent.includes('0021') && tr.cells[2].textContent.includes({account['name']!r}))")
        tab.click(row + ".querySelector('input[name=display_name]')")
        tab.call('Input.insertText', text='Generated Jo')
        tab.click(row + ".querySelector('button')")
        tab.until("location.pathname === '/manage' && document.querySelector('#cardholders')?.open === false")
        assert_card_change(before, inspect(client)['cardholders'], card, 'Generated Jo')
        assert tab.evaluate(row + ".querySelector('input[name=display_name]').value") == 'Generated Jo'
        assert tab.evaluate("""[...document.querySelectorAll('#cardholders label')].every(label =>
            label.control === label.closest('form').elements.display_name)""")
        monkeypatch.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        tab.call('Page.reload', ignoreCache=True)
        tab.until("document.body?.innerText.includes('Manage is read-only.')")
        tab.click("document.querySelector('#cardholders > summary')")
        tab.until("document.querySelector('#cardholders').innerText.includes('Generated Jo')")
        assert not tab.evaluate("!!document.querySelector('.manage-settings form')")
        tab.evaluate("""new Promise(requestAnimationFrame).then(() => Promise.all(
            document.querySelector('#cardholders').getAnimations().map(animation => animation.finished)))""")
        tab.evaluate("document.querySelector('#cardholders').scrollIntoView({behavior:'instant'})")
        tab.sample('manage-read-only')


def test_opening_and_policy_reread_survive_shared_refusals(client, app_env):
    month = '2026-05'
    save(client, '/manage/accounts', {'name': 'Generated reserve', 'kind': 'credit'})
    account = one(inspect(client, month)['accounts'], name='Generated reserve')
    key = account['id']
    path = f'/manage/accounts/{key}'

    def reread(period=month):
        return one(inspect(client, period)['accounts'], id=key)

    save(client, path + '/opening', {'amount': '-12.34', 'posted_on': '2026-05-01'})
    opening = reread()['opening']
    assert opening == {'transaction_id': opening['transaction_id'], 'amount_cents': -1234, 'posted_on': '2026-05-01'}
    with engine.read_conn(app_env) as conn:
        txn = conn.execute('SELECT account_id, amount_cents, posted_on FROM transactions WHERE id=?',
                           (opening['transaction_id'],)).fetchone()
        assert tuple(txn) == (key, -1234, '2026-05-01')
        assert [row[0] for row in conn.execute('SELECT amount_cents FROM transaction_splits WHERE transaction_id=?',
                                                (opening['transaction_id'],))] == [-1234]
    save(client, path + '/opening', {'amount': '0.00', 'posted_on': '2026-05-02'})
    assert reread()['opening'] == opening | {'amount_cents': 0, 'posted_on': '2026-05-02'}
    with engine.write_tx(app_env) as conn:
        policies.prepare_account_period(conn, account_id=key, month=month, actor='fixture', reason='generated')
    policy = {'effective_from_month': month, 'configuration_state': 'configured', 'requirement_mode': 'required',
              'cadence': 'quarterly', 'anchor_month': 5, 'active_from': '2026-05-09', 'active_to': '2027-01-11'}
    fields = policy | {'reason': 'Generated private audit reason'}
    save(client, path + '/statement-policy', fields)
    effective = reread()['statement_policy']
    assert effective == policy | {'id': effective['id']}
    assert effective['id'] != account['statement_policy']['id']
    with engine.read_conn(app_env) as conn:
        audit = conn.execute("SELECT reason FROM statement_expectation_audit WHERE policy_id=? AND event_kind='policy_recorded'",
                             (effective['id'],)).fetchall()
        assert [row[0] for row in audit] == [fields['reason']]
    assert reread()['prepared'] and reread()['requirement'] == 'unconfigured'
    assert not reread('2026-08')['prepared'] and reread('2026-08')['requirement'] == 'required'
    save(client, path + '/statement-policy', fields | {'effective_from_month': '2090-01',
                                                       'requirement_mode': 'no_statement', 'active_to': ''})
    future = reread('2090-01')['statement_policy']
    assert future['cadence'] == 'none' and future['anchor_month'] is None
    assert reread()['latest_statement_policy'] == future and reread()['statement_policy'] == effective
    assert reread('2090-01')['requirement'] == 'exempt'

    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, month, reason='Generated close')
    before = snapshot(app_env)
    saved = reread()
    for caller in (client, TestClient(client.app, follow_redirects=False)):
        assert caller.post(path + '/opening', data={'amount': '8.00', 'posted_on': '2026-06-03'}).status_code == 409
        assert caller.post(path + '/statement-policy', data=fields | {'cadence': 'monthly'}).status_code == 409
        invalid = fields | {'effective_from_month': '2026-06', 'anchor_month': ''}
        assert caller.post(path + '/statement-policy', data=invalid).status_code == 400
        assert reread() == saved and snapshot(app_env) == before


@pytest.mark.parametrize('consented', [False, True])
def test_read_only_manage_preserves_details_without_editors(client, app_env, monkeypatch, consented):
    from tests.test_design_manage import Page

    _colliding_cards(app_env)
    browser = TestClient(client.app, follow_redirects=False)
    if consented:
        assert browser.post('/manage/capture-transports/telegram', data={
            'decision': 'consented', 'acknowledge': '1'}).status_code == 303
    save(client, '/manage/accounts/1/opening', {'amount': '-12.34', 'posted_on': '2026-05-03'})
    data = inspect(client)
    before = snapshot(app_env)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    for caller in (client, browser):
        response = caller.get('/manage')
        assert response.status_code == 200
        text = response.text
        assert not [form for form in Page(text).tags('form') if form.get('action', '').startswith('/manage/')]
        assert 'read-only' in text and 'Blocked by strict-local mode.' in text
        assert ('Telegram consent recorded.' if consented else 'No current Telegram consent.') in text
        assert 'Capture reliability' in text and 'Statement policies are read-only.' in text
        assert one(data['accounts'], id=1)['name'] in text and '-$12.34' in text and '2026-05-03' in text
        assert data['categories'][0]['name'] in text and 'Generated sibling' in text and '••0021' in text
    assert inspect(client) == data | {'read_only': True}
    assert snapshot(app_env) == before


def test_read_only_refuses_manage_forms_before_opening_a_writer(client, app_env, monkeypatch):
    with engine.write_tx(app_env) as conn:
        account = conn.execute('SELECT id FROM accounts ORDER BY id LIMIT 1').fetchone()[0]
        category = conn.execute("SELECT id FROM categories WHERE name != 'Uncategorized' LIMIT 1").fetchone()[0]
        repo_card_holders.observe(conn, '0021')
    account_fields = {'name': 'Generated cash', 'kind': 'cash'}
    category_fields = {'name': 'Generated expense', 'brand_owner': 'shared', 'color': '#112233'}
    forms = {
        '/manage/accounts': account_fields,
        f'/manage/accounts/{account}': {**account_fields, 'is_active': '0'},
        f'/manage/accounts/{account}/opening': {'amount': '-12.34', 'posted_on': '2026-05-03'},
        f'/manage/accounts/{account}/statement-policy': {
            'configuration_state': 'unconfigured', 'effective_from_month': '2026-05', 'reason': 'Generated'},
        '/manage/categories': {**category_fields, 'kind': 'expense'},
        f'/manage/categories/{category}': category_fields,
        '/manage/cardholders/0021': {'display_name': 'Generated Jo'},
        '/manage/capture-transports/telegram': {'decision': 'revoked'},
    }
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = snapshot(app_env)
    monkeypatch.setattr(engine, 'write_tx', lambda *_: pytest.fail('read-only Manage opened a writer'))
    browser = TestClient(client.app, follow_redirects=False)
    for caller in (client, browser):
        for path, fields in forms.items():
            result = caller.post(path, data=fields)
            assert result.status_code == 403 and result.json()['detail'] == 'read_only', path
    assert snapshot(app_env) == before


def test_installed_cli_follows_manage_help_and_checks_a_refused_rename(client, app_env, tmp_path):
    import json
    import os
    from pathlib import Path
    import socket
    import subprocess
    import threading
    import time

    import uvicorn

    from app.db import repo_ledger

    with engine.write_tx(app_env) as conn:
        repo_ledger.ensure_uncategorized(conn)
    _colliding_cards(app_env)
    fn = Path(__file__).resolve().parents[1] / '.venv/bin/fn'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}
        env.update(FN_API_URL=f'http://127.0.0.1:{listener.getsockname()[1]}', FN_API_KEY='generated-manage-test')
        server = uvicorn.Server(uvicorn.Config(client.app, lifespan='off', access_log=False, log_config=None, ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)

        def call(operation, status=200, fields=None):
            args = [str(fn), 'api', *operation.split()]
            if fields is not None:
                args.extend(['--form', '--data', '-'])
            result = subprocess.run(args, input=json.dumps(fields), env=env, cwd=tmp_path,
                                    capture_output=True, text=True, timeout=20)
            assert result.returncode == (1 if status >= 400 else 0), result.stderr
            envelope = json.loads(result.stdout)
            assert envelope['caller'] == 'api' and envelope['status_code'] == status
            return envelope['data']

        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            guide = call('GET /api/help')['workflows']['manage']
            data = call(guide['start'])
            cards = data['cardholders']
            card = one(cards, card_last4='0021', account_id=1)
            operation, = [op for op in guide['operations'] if op.endswith('/cardholders/{card_last4}')]
            call(operation.format(card_last4=card['card_last4']), 303, {
                'cardholder_id': card['id'], 'account_id': card['account_id'], 'display_name': 'Generated Jo'})
            assert_card_change(cards, call(guide['start'])['cardholders'], card, 'Generated Jo')
            category = one(data['categories'], name='Uncategorized')
            operation, = [op for op in guide['operations'] if op.endswith('/categories/{category_id}')]
            target = operation.format(category_id=category['id'])
            color = '#123456' if category['color'] != '#123456' else '#654321'
            fields = {'name': category['name'], 'color': color, 'brand_owner': category['brand_owner']}
            call(target, 303, fields)
            assert one(call(guide['start'])['categories'], id=category['id']) == category | fields
            error = call(target, 400, fields | {'name': 'Generated rename'})
            assert error['detail'] == 'cannot rename Uncategorized'
            assert one(call(guide['start'])['categories'], id=category['id']) == category | fields
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
