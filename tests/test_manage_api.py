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
    monkeypatch.delenv('PLAID_ORIGIN', raising=False)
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
    with engine.read_conn(app_env) as conn:
        account_key, = conn.execute('SELECT incarnation FROM activity_reference_incarnations WHERE account_id=3').fetchone()
    assert data.keys() == {'read_only', 'month', 'accounts', 'categories', 'cardholders', 'choices'}
    assert not data['read_only']
    assert data['choices'] == {
        'account_kinds': ['cash', 'chequing', 'credit', 'investment', 'savings'],
        'category_kinds': ['expense', 'income', 'transfer'],
        'brand_owners': ['finn', 'nancy', 'shared'],
        'card_accounts': [{'account_id': 3, 'account_key': account_key}],
        'card_roles': ['primary', 'supplementary'],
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
    assert card.keys() == {'id', 'card_last4', 'account_id', 'display_name', 'is_named', 'first_seen_at', 'role'}
    scoped = one(before['cardholders'], card_last4='0021', account_id=scoped_id)
    assert card['role'] is scoped['role'] is None
    assert card['is_named'] is False and card['display_name'] == ''
    for name in ('Generated Jo', ''):
        save(client, f"/manage/cardholders/{card['card_last4']}",
             {'display_name': name, 'cardholder_id': card['id'], 'account_id': ''})
        cards = inspect(client)['cardholders']
        assert one(cards, id=card['id']) == card | {'display_name': name, 'is_named': bool(name)}
        assert one(cards, id=scoped['id']) == scoped
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM capture_transport_consents').fetchone()


def test_keyed_register_and_name_from_empty_preserves_evidence_and_routing(client, app_env):
    from app.banking.rogers_message import Alert
    from app.db import repo_rogers_alerts as alerts

    source = 'a' * 64
    with engine.write_tx(app_env) as conn:
        other = conn.execute("INSERT INTO accounts(name, kind) VALUES ('Generated travel', 'credit')").lastrowid
        document = conn.execute("""INSERT INTO source_documents(kind, original_name, storage_ref, mime_type)
            VALUES ('statement', 'generated.csv', 'synthetic/generated.csv', 'text/csv')""").lastrowid
        conn.execute("""INSERT INTO statement_lines(source_document_id, account_id, posted_on, raw_description,
            amount_cents, row_hash, flow_kind) VALUES (?, 3, '2026-05-02', 'Generated purchase', -1200,
            'generated-row', 'purchase')""", (document,))
        alert = Alert('b' * 64, '2026-05-02', '0012', -1200, 'CAD', 'Generated shop')
        assert alerts.advance(conn, source, None, (1, 1), alert=alert) == 'staged'

    def unchanged_state():
        with engine.read_conn(app_env) as conn:
            routed, = alerts.list_alerts(conn, source, {'0012': other})
            unmapped, = alerts.list_alerts(conn, source, {})
            assert routed['suggested_account_id'] == other and unmapped['suggested_account_id'] is None
        return [line for line in snapshot(app_env) if not line.startswith(
            ('INSERT INTO "card_holders"', 'INSERT INTO "card_roles"'))]

    original = unchanged_state()
    guide = client.get('/api/help').json()['workflows']['manage']
    assert guide['start'] == 'GET /api/manage'
    operations = guide['operations']
    register = 'POST /manage/cardholders'
    for term in ('choices.card_accounts', 'account_id', 'account_key', 'card_last4', 'choices.card_roles',
                 'primary', 'supplementary', 'leading zeros'):
        assert term in operations[register]
    data = inspect(client)
    assert data['cardholders'] == []
    choices = data['choices']
    assert choices['card_roles'] == ['primary', 'supplementary']
    assert {row['account_id'] for row in choices['card_accounts']} == {3, other}
    cards = []
    for account_id, digits, role in [(3, '0012', 'primary'), (3, '0085', 'supplementary'),
                                     (other, '0012', 'supplementary')]:
        account = one(choices['card_accounts'], account_id=account_id)
        fields = {'account_key': account['account_key'], 'card_last4': digits, 'role': role}
        save(client, register.split()[1], fields)
        after = inspect(client)['cardholders']
        card = one(after, account_id=account_id, card_last4=digits)
        assert card['role'] == role and card['display_name'] == '' and not card['is_named']
        assert card['id'] not in {row['id'] for row in cards}
        assert len(after) == len(cards) + 1 and all(row in after for row in cards)
        cards.append(card)
    assert unchanged_state() == original
    for card, name in zip(cards, ['Generated Jo', 'Generated Kim', 'Generated Pat'], strict=True):
        before = inspect(client)['cardholders']
        save(client, f"/manage/cardholders/{card['card_last4']}", {
            'cardholder_id': card['id'], 'account_id': card['account_id'],
            'expected_name': card['display_name'], 'display_name': name})
        assert_card_change(before, inspect(client)['cardholders'], card, name)
        saved = snapshot(app_env)
        account = one(choices['card_accounts'], account_id=card['account_id'])
        save(client, '/manage/cardholders', {'account_key': account['account_key'],
                                             'card_last4': card['card_last4'], 'role': card['role']})
        assert snapshot(app_env) == saved
    assert unchanged_state() == original


def test_registered_name_checks_previous_value_and_preserves_valid_text(client, app_env):
    account, = inspect(client)['choices']['card_accounts']
    save(client, '/manage/cardholders', {'account_key': account['account_key'],
                                         'card_last4': '0000', 'role': 'supplementary'})
    card, = inspect(client)['cardholders']
    fields = {'cardholder_id': card['id'], 'account_id': card['account_id'], 'display_name': 'New'}
    path = '/manage/cardholders/0000'
    original = snapshot(app_env)
    assert client.post(path, data=fields).status_code == 409
    assert client.post(path, data=fields | {'expected_name': ['', 'New']}).status_code == 400
    assert client.post(path, data=fields | {'expected_name': '', 'name_encoding': 'hex'}).status_code == 400
    for bad in ('x' * 121, 'Al\nBo', 'Jo\r', 'Aa\x00Bb', 'A\u2028B'):
        assert client.post(path, data=fields | {'display_name': bad, 'expected_name': ''}).status_code == 400
    assert snapshot(app_env) == original
    value = 'É' * 120
    save(client, path, fields | {'display_name': value, 'expected_name': ''})
    stored, = inspect(client)['cardholders']
    assert stored['display_name'] == value
    saved = snapshot(app_env)
    for stale in ('', 'older'):
        assert client.post(path, data=fields | {'expected_name': stale}).status_code == 409
    assert snapshot(app_env) == saved
    save(client, path, fields | {'expected_name': value, 'display_name': ''})
    assert inspect(client)['cardholders'] == [card]


def test_registration_requires_one_explicit_eligible_account_and_role(client, app_env):
    path = '/manage/cardholders'
    with engine.read_conn(app_env) as conn:
        keys = {row['account_id']: row['incarnation'] for row in conn.execute(
            'SELECT account_id, incarnation FROM activity_reference_incarnations WHERE account_id IS NOT NULL')}
    fields = {'account_key': keys[3], 'card_last4': '0012', 'role': 'primary'}
    before = snapshot(app_env)
    assert client.post(path, headers={'Authorization': 'Bearer invalid'}, data=fields).status_code == 401
    assert client.post(path + '?role=primary', data=fields).status_code == 400
    for key in fields:
        assert client.post(path, data={k: v for k, v in fields.items() if k != key}).status_code == 400
        assert client.post(path, data=fields | {key: [fields[key], fields[key]]}).status_code == 400
    for invalid in ({'display_name': 'Unapproved'}, {'account_id': '3'}, {'role': ''}, {'role': 'Primary'},
                    {'role': 'secondary'}, {'account_key': ''}, {'account_key': '3'},
                    *({'card_last4': suffix} for suffix in ('', '012', '00123', '１２３４', '1 23', '0012 ', '0x12'))):
        assert client.post(path, data=fields | invalid).status_code == 400, invalid
    for key in (keys[1], keys[2], '0' * 32):
        assert client.post(path, data=fields | {'account_key': key}).status_code == 409
    assert snapshot(app_env) == before
    save(client, path, fields)
    saved = snapshot(app_env)
    for conflict in ({'card_last4': '0021'}, {'role': 'supplementary'}):
        assert client.post(path, data=fields | conflict).status_code == 409
        assert snapshot(app_env) == saved


@pytest.mark.parametrize('change', ['retire', 'noncredit', 'replace'])
def test_registration_rechecks_account_lifetime_and_kind_under_writer(client, app_env, monkeypatch, change):
    from contextlib import contextmanager

    with engine.write_tx(app_env) as conn:
        if change == 'replace':
            # The unrelated default policy normally prevents physical deletion. Keep FKs enabled.
            conn.execute('DROP TRIGGER account_statement_policy_after_account_insert')
        account = conn.execute("INSERT INTO accounts(name, kind) VALUES ('Generated joint', 'credit')").lastrowid
    selected = one(inspect(client)['choices']['card_accounts'], account_id=account)
    fields = {'account_key': selected['account_key'], 'card_last4': '0012', 'role': 'primary'}
    write = engine.write_tx
    expected = None

    @contextmanager
    def change_before_lock(db):
        nonlocal expected
        with write(db) as conn:
            if change == 'retire':
                conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (account,))
            elif change == 'noncredit':
                conn.execute("UPDATE accounts SET kind='savings' WHERE id=?", (account,))
            else:
                conn.execute('DELETE FROM accounts WHERE id=?', (account,))
                conn.execute("INSERT INTO accounts(id, name, kind) VALUES (?, 'Generated joint', 'credit')", (account,))
        expected = snapshot(db)
        with write(db) as conn:
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(engine, 'write_tx', change_before_lock)
        assert client.post('/manage/cardholders', data=fields).status_code == 409
    assert snapshot(app_env) == expected
    choices = inspect(client)['choices']['card_accounts']
    assert selected not in choices
    if change == 'replace':
        fresh = one(choices, account_id=account)
        save(client, '/manage/cardholders', fields | {'account_key': fresh['account_key']})
        assert one(inspect(client)['cardholders'], account_id=account)['role'] == 'primary'
    else:
        assert account not in {row['account_id'] for row in choices}


def test_card_forms_require_trusted_browser_origin_even_behind_proxy(client, app_env, monkeypatch):
    origin = 'https://finance.example.invalid'
    monkeypatch.setenv('PLAID_ORIGIN', origin)
    get_settings.cache_clear()
    browser = TestClient(client.app, base_url='http://127.0.0.1:8080', follow_redirects=False)
    account, = inspect(client)['choices']['card_accounts']
    path = '/manage/cardholders'
    fields = {'account_key': account['account_key'], 'card_last4': '0012', 'role': 'primary'}
    for action in ('register', 'name'):
        if action == 'name':
            card, = inspect(client)['cardholders']
            path += '/0012'
            fields = {'account_id': 3, 'cardholder_id': card['id'], 'expected_name': '', 'display_name': 'Generated Alex'}
        before = snapshot(app_env)
        for headers in ({}, {'Origin': 'http://127.0.0.1:8080'}, {'Origin': 'null'},
                        {'Origin': 'https://other.example.invalid', 'Host': 'other.example.invalid',
                         'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'other.example.invalid'},
                        {'Origin': origin, 'Sec-Fetch-Site': 'cross-site'},
                        [('Origin', origin), ('Origin', 'https://other.example.invalid')]):
            assert browser.post(path, data=fields, headers=headers).status_code == 403
        assert snapshot(app_env) == before
        result = browser.post(path, data=fields, headers={'Origin': origin, 'Sec-Fetch-Site': 'same-origin'})
        assert result.status_code == 303 and result.headers['x-fn-caller'] == 'web_ui'
    saved, = inspect(client)['cardholders']
    assert saved['display_name'] == 'Generated Alex' and saved['role'] == 'primary'


def test_browser_cannot_fall_back_when_last_eligible_account_is_retired(client, app_env):
    origin = 'http://127.0.0.1:8080'
    browser = TestClient(client.app, base_url=origin, headers={'Origin': origin}, follow_redirects=False)
    credit, = inspect(client)['choices']['card_accounts']
    with engine.write_tx(app_env) as conn:
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (credit['account_id'],))
    before = snapshot(app_env)
    assert not inspect(client)['choices']['card_accounts']
    result = browser.post('/manage/cardholders', data={
        'account_key': credit['account_key'], 'card_last4': '0085', 'role': 'supplementary'})
    assert result.status_code == 409 and 'id="cardholders" open' in result.text
    assert '••0085' in result.text and 'Supplementary' in result.text
    assert 'active credit account' in result.text and 'action="/manage/cardholders"' not in result.text
    assert snapshot(app_env) == before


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
    origin = 'http://127.0.0.1:8080'
    for caller in (client, TestClient(client.app, base_url=origin, headers={'Origin': origin}, follow_redirects=False)):
        for suffix, data in [
            ('0021', {'display_name': 'Ambiguous'}),
            ('1000', {'display_name': 'Scoped only'}),
            ('9999', {'display_name': 'Unseen'}),
            ('1000', fields),
            ('0021', fields | {'account_id': ''}),
            ('0021', fields | {'account_id': 2}),
            ('0021', fields | {'cardholder_id': 9999}),
        ]:
            result = caller.post('/manage/cardholders/' + suffix, data=data)
            assert result.status_code == 409
            if caller is not client:
                assert 'id="cardholders" open' in result.text and result.headers['cache-control'] == 'no-store'
                assert f'Unsaved name: {data["display_name"]}' in result.text
                assert f'value="{data["display_name"]}"' not in result.text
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


def test_browser_registers_and_names_cards_from_empty_without_scripts(client, app_env, tmp_path):
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server

    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE accounts SET name='Generated joint' WHERE id=3")
        other = conn.execute("INSERT INTO accounts(name, kind) VALUES ('Generated joint', 'credit')").lastrowid
    before = inspect(client)
    assert not before['cardholders']
    with _server() as origin, _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=320, height=760, deviceScaleFactor=1, mobile=True)
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Emulation.setScriptExecutionDisabled', value=True)
        tab.call('Page.navigate', url=origin + '/manage')
        tab.click("document.querySelector('#cardholders > summary')")
        tab.until("document.querySelector('#cardholders').open")
        form = "document.querySelector('#cardholders form[action=\"/manage/cardholders\"]')"
        assert tab.evaluate(f'!!{form}'), 'Register a first card without a prior statement observation'
        assert tab.evaluate(f'''[...{form}.elements].filter(e => e.name).map(e =>
            [e.name, e.value, e.required, e.labels[0].textContent.trim()])''') == [
            ['account_key', '', True, 'Credit account'], ['card_last4', '', True, 'Last four digits'],
            ['role', '', True, 'Card role']]
        assert tab.evaluate(f'{form}.elements.card_last4.type') == 'text'
        tab.evaluate("document.querySelector('#cardholders').scrollIntoView({behavior:'instant'})")
        tab.sample('manage-register-empty')

        def register(account, suffix, role):
            options = tab.evaluate(f'[...{form}.elements.account_key.options].map(o => [o.text, o.value])')
            key, = [key for label, key in options if f'Ledger #{account}' in label and 'Generated joint' in label]
            assert one(before['choices']['card_accounts'], account_id=account)['account_key'] == key
            tab.evaluate(f'{form}.elements.account_key.value = {key!r}')
            tab.click(form + '.elements.card_last4')
            tab.call('Input.insertText', text=suffix)
            tab.evaluate(f'{form}.elements.role.value = {role!r}')
            tab.click(form + ".querySelector('button')")

        def in_view(selector):
            # Native fragment scrolling and autofocus can start after document load.
            tab.until(f'''(() => {{
                const el = document.querySelector({selector!r});
                if (!el || document.readyState !== 'complete') return false;
                const r = el.getBoundingClientRect(), previous = window.lastTop;
                window.lastTop = r.top;
                return previous === r.top && r.top >= 0 && r.bottom <= innerHeight && r.height > 0
                    && el.contains(document.elementFromPoint(r.left + r.width/2, r.top + r.height/2));
            }})()''')

        def arrived(count):
            tab.until(f'''location.pathname === '/manage' && document.readyState === 'complete'
                && document.querySelector('#cardholders')?.open
                && document.querySelectorAll('#cardholders tbody tr').length === {count}''')
            assert tab.evaluate('document.documentElement.scrollWidth === innerWidth')
            in_view('#cardholders tr:target [data-label=Name]')

        register(3, '12345', 'primary')
        assert tab.evaluate(f'{form}.elements.card_last4.validity.patternMismatch')
        assert not inspect(client)['cardholders']
        tab.key('Escape', 'Escape', 27)
        tab.evaluate(f"{form}.elements.card_last4.value = ''")
        register(3, '0012', 'primary')
        arrived(1)
        register(3, '0085', 'primary')
        tab.until("document.querySelector('#cardholders[open] [role=alert]')?.innerText.includes('primary')")
        in_view('#cardholders [role=alert]')
        assert tab.evaluate("document.activeElement === document.querySelector('#cardholders [role=alert]')")
        assert tab.evaluate(f'Object.fromEntries(new FormData({form}))') == {
            'account_key': one(before['choices']['card_accounts'], account_id=3)['account_key'],
            'card_last4': '0085', 'role': 'primary'}
        assert len(inspect(client)['cardholders']) == 1
        tab.sample('manage-register-conflict')
        tab.evaluate(f"{form}.elements.role.value = 'supplementary'")
        tab.click(form + ".querySelector('button')")
        arrived(2)
        register(other, '0012', 'primary')
        arrived(3)
        expected = [(3, '0012', 'primary', 'Generated Jo'), (3, '0085', 'supplementary', 'Generated Kim'),
                    (other, '0012', 'primary', 'Generated Lee')]

        def reload_and_check(*, named):
            tab.evaluate('window.beforeReload = true')
            tab.call('Page.reload', ignoreCache=True)
            tab.until('!window.beforeReload')
            arrived(3)
            data = inspect(client)
            assert data['accounts'] == before['accounts'] and len(data['cardholders']) == 3
            for account, suffix, role, name in expected:
                card = one(data['cardholders'], account_id=account, card_last4=suffix)
                assert card['role'] == role and card['display_name'] == (name if named else '')
                row = f"document.getElementById('cardholder-{card['id']}')"
                assert tab.evaluate(f'''(() => {{
                    const row = {row}, link = row.querySelector('[data-label=Name] a');
                    const scope = row.querySelector('[data-label=Account]');
                    return [scope.innerText.includes('Ledger #{account}'),
                        scope.getBoundingClientRect().bottom <= link.getBoundingClientRect().top,
                        row.querySelector('[data-label=Card]').innerText.includes('••{suffix}'),
                        row.querySelector('[data-label=Role]').innerText.includes('{role.capitalize()}'),
                        link.textContent.includes('Ledger #{account}'), row.querySelector('[data-card-name]').innerText];
                }})()''') == [True, True, True, True, True, card['display_name'] or 'Unnamed card']

        reload_and_check(named=False)
        for account, suffix, _, name in expected:
            card = one(inspect(client)['cardholders'], account_id=account, card_last4=suffix)
            row = f"document.getElementById('cardholder-{card['id']}')"
            tab.click(row + ".querySelector('[data-label=Name] a')")
            tab.until(f"!!{row}?.querySelector('[name=display_name]')")
            # A native form post must not throw away another card's draft.
            assert tab.evaluate("document.querySelectorAll('#cardholders form').length") == 1
            assert tab.evaluate(f"{row}.querySelector('[name=display_name]').labels[0].innerText.includes('Ledger #{account}')")
            in_view('#cardholders tr:target [name=display_name]')
            tab.click(row + ".querySelector('input[name=display_name]')")
            tab.call('Input.insertText', text=name)
            tab.click(row + ".querySelector('button')")
            tab.until(f'''location.hash === '#cardholder-{card['id']}' && document.querySelector('#cardholders')?.open
                && {row}?.querySelector('[data-card-name]')?.innerText === {name!r}''')
            in_view('#cardholders tr:target [data-label=Name]')
        reload_and_check(named=True)
        tab.sample('manage-register-named')
        saved = snapshot(app_env)
        register(3, '0085', 'supplementary')
        tab.until("document.querySelector('#cardholders tr:target [role=status]')?.innerText.includes('already registered')")
        arrived(3)
        assert tab.evaluate("document.querySelector('#cardholders tr:target [data-card-name]').innerText") == 'Generated Kim'
        assert tab.evaluate("document.querySelector('#cardholders tr:target [role=status]').innerText.includes('do not rename')")
        assert not tab.evaluate("!!document.querySelector('#cardholders [name=display_name], #cardholders tr:target a[href*=edit_card]')")
        tab.sample('manage-register-duplicate')
        assert snapshot(app_env) == saved
        tab.call('Emulation.setDeviceMetricsOverride', width=768, height=900, deviceScaleFactor=1, mobile=False)
        assert tab.evaluate("[...document.querySelectorAll('#cardholders thead th')].map(th => th.innerText)") == [
            'Card', 'Account', 'Role', 'Name', 'First seen',
        ]
        assert tab.evaluate('''[...document.querySelectorAll(
            '#cardholders tr :is([data-label=Card], [data-label=Role])')].map(el => {
            const text = document.createRange();
            text.selectNodeContents(el);
            return text.getClientRects().length;
        })''') == [1, 1] * len(expected)


def test_native_card_editor_preserves_exact_legacy_line_breaks(client, app_env, tmp_path):
    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server

    account, = inspect(client)['choices']['card_accounts']
    save(client, '/manage/cardholders', {'account_key': account['account_key'],
                                         'card_last4': '0012', 'role': 'primary'})
    card, = inspect(client)['cardholders']

    def legacy_name(value):
        with engine.write_tx(app_env) as conn:
            conn.execute('UPDATE card_holders SET display_name=? WHERE id=?', (value, card['id']))

    with _server() as origin, _browser(tmp_path) as tab:
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Emulation.setScriptExecutionDisabled', value=True)
        legacy_name(' \t\u00a0')
        tab.call('Page.navigate', url=origin + '/manage?section=cardholders')
        tab.until("!!document.querySelector('#cardholders [data-card-name]')")
        assert tab.evaluate("document.querySelector('#cardholders [data-card-name]').innerText") == 'Unnamed card'
        assert '1 unnamed' in tab.evaluate("document.querySelector('#cardholders summary').innerText")
        editor = f"/manage?section=cardholders&edit_card={card['id']}#cardholder-{card['id']}"
        form = "document.querySelector('#cardholders form.manage-cardholder')"
        for previous, replacement, stale in [('Al\nBo', 'New name', False), ('Al\rBo', '', False),
                                             ('É\r\nB\'s & C', 'New', False), ('Al\nBo', 'Stale', True)]:
            legacy_name(previous)
            tab.call('Page.navigate', url=origin + editor)
            tab.until(f'!!{form}')
            tab.evaluate(f'{form}.elements.display_name.value = {replacement!r}')
            if stale:
                legacy_name('Al\r\nBo')  # Same normalized form value, different stored name.
            tab.click(form + ".querySelector('button')")
            tab.until("!!document.querySelector('#cardholders [role=alert], #cardholders tr:target [data-card-name]')")
            assert tab.evaluate("!!document.querySelector('#cardholders [role=alert]')") is stale
            assert inspect(client)['cardholders'][0]['display_name'] == ('Al\r\nBo' if stale else replacement)

        # Check name and bookmarked editor links open this same native GET.
        tab.call('Emulation.setScriptExecutionDisabled', value=False)
        tab.call('Page.navigate', url=origin + editor)
        tab.until(f"document.readyState === 'complete' && !!{form}")
        tab.click(f'{form}.elements.display_name')
        tab.call('Input.insertText', text='Discard me')
        tab.key('Escape', 'Escape', 27)
        tab.until("!location.search.includes('edit_card=') && "
                  f"document.activeElement?.matches('#cardholder-{card['id']} a.manage-name-link')")
        assert inspect(client)['cardholders'][0]['display_name'] == 'Al\r\nBo'


def test_single_tap_edits_cardholder_name_in_place(client, app_env, tmp_path, monkeypatch):
    from threading import Event

    from tests.test_budget_phone_browser import _browser
    from tests.test_goal_preview_browser import _server
    from tests.test_upload_ack_browser import _press

    _colliding_cards(app_env)
    before = inspect(client)['cardholders']
    card = one(before, card_last4='0021', account_id=2)
    row = f"#cardholder-{card['id']}"
    cell = f'{row} [data-label=Name]'
    field = f'{cell} input[name=display_name]'
    with _server() as origin, _browser(tmp_path) as tab:
        tab.call('Emulation.setDeviceMetricsOverride', width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call('Emulation.setTouchEmulationEnabled', enabled=True)
        tab.call('Network.setBypassServiceWorker', bypass=True)
        tab.call('Page.navigate', url=origin + '/manage?section=cardholders')
        tab.until("document.readyState === 'complete' && document.querySelector('#cardholders')?.open")
        tab.evaluate('window.manageURL = location.href')
        registration_digits = "document.querySelector('#card-last4')"
        tab.click(registration_digits)
        tab.call('Input.insertText', text='008')

        # The stacked label sits beside the tap target, not inside it.
        assert tab.evaluate(f'''(() => {{
            const cell = document.querySelector('{cell}'), link = cell.querySelector('a');
            cell.scrollIntoView({{block:'center', behavior:'instant'}});
            const box = cell.getBoundingClientRect(), target = link.getBoundingClientRect();
            return target.height >= 48 && target.width >= 48 && target.left > box.left &&
                document.elementFromPoint(box.left + 1, target.top + target.height / 2) === cell;
        }})()''')

        def replace_name(draft):
            assert tab.evaluate('window.manageURL === location.href')
            assert tab.evaluate(f"document.activeElement.matches('{field}')"), 'Name input did not receive focus'
            assert tab.evaluate('document.activeElement.value') == card['display_name']
            tab.call('Input.insertText', text=draft)
            assert tab.evaluate('document.activeElement.value') == draft

        for spot in ('value', 'whitespace'):
            # Measure the text, not the span, which may fill the entire cell.
            x, y, hit = tab.evaluate(f'''(() => {{
                const cell = document.querySelector('{cell}'), range = document.createRange();
                cell.scrollIntoView({{block:'center', behavior:'instant'}});
                range.selectNodeContents(cell.querySelector('[data-card-name]'));
                const text = range.getBoundingClientRect();
                const edge = {"text.left" if spot == "value" else "cell.getBoundingClientRect().right"};
                const x = (text.right + edge)/2, y = (text.top + text.bottom)/2;
                window.tapped = false;
                addEventListener('click', () => window.tapped = true, {{capture:true, once:true}});
                return [x, y, cell.contains(document.elementFromPoint(x, y))];
            }})()''')
            assert hit, spot
            tab.call('Input.dispatchTouchEvent', type='touchStart', touchPoints=[{'x': x, 'y': y}])
            tab.call('Input.dispatchTouchEvent', type='touchEnd', touchPoints=[])
            tab.until('window.tapped || !window.manageURL')
            replace_name('Discard me')
            if spot == 'value':
                tab.key('Escape', 'Escape', 27)
            else:
                _press(tab, f'{row} [data-label=Role]', touch=True)
                tab.until(f"!document.activeElement.matches('{field}')")
                sibling = one(before, card_last4='0021', account_id=1)
                sibling_name = f"#cardholder-{sibling['id']} [data-card-name]"
                tab.evaluate(f"document.querySelector('{sibling_name}').scrollIntoView({{block:'center', behavior:'instant'}})")
                _press(tab, sibling_name, touch=True)
                assert tab.evaluate("document.querySelectorAll('#cardholders [name=display_name]').length") == 1
                assert tab.evaluate(f"document.querySelector('{field}')?.value") == 'Discard me'
                assert inspect(client)['cardholders'] == before
                tab.evaluate(f"document.querySelector('{field}').scrollIntoView({{block:'center', behavior:'instant'}})")
                _press(tab, f'{cell} form :is(a, button[type=button])', touch=True)
            tab.until(f"document.activeElement.matches('{cell} a')")
            assert tab.evaluate("document.activeElement.querySelector('[data-card-name]').innerText") == card['display_name']
            assert tab.evaluate(registration_digits + '.value') == '008'
            assert inspect(client)['cardholders'] == before

        tab.evaluate(registration_digits + ".value = ''")
        # Holding the activation key must not also submit the newly focused input.
        tab.evaluate("window.submits = 0; addEventListener('submit', () => window.submits++, true)")
        for repeat in (False, True):
            tab.call('Input.dispatchKeyEvent', type='keyDown', key='Enter', code='Enter', text='\r',
                     unmodifiedText='\r', windowsVirtualKeyCode=13, autoRepeat=repeat)
        tab.call('Input.dispatchKeyEvent', type='keyUp', key='Enter', code='Enter', windowsVirtualKeyCode=13)
        assert tab.evaluate('window.submits') == 0
        # Hold the real POST after the browser has serialized the submitted value.
        received, release = Event(), Event()
        set_name = repo_card_holders.set_name

        def delayed_save(*args, **kwargs):
            received.set()
            assert release.wait(15)
            return set_name(*args, **kwargs)

        monkeypatch.setattr(repo_card_holders, 'set_name', delayed_save)
        replace_name('Generated Kim')
        tab.evaluate("document.activeElement.addEventListener('input', () => { sessionStorage.lateEdit = 'yes'; })")
        try:
            tab.key('Enter', 'Enter', 13)
            assert received.wait(10)
            tab.call('Input.insertText', text=' too late')
        finally:
            release.set()
        tab.until(f"location.hash === '{row}' && document.querySelector('{cell} [data-card-name]')?.innerText === 'Generated Kim'")
        assert tab.evaluate("sessionStorage.lateEdit !== 'yes'"), 'Name accepted edits after submission'
        assert_card_change(before, inspect(client)['cardholders'], card, 'Generated Kim')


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
               "tr.querySelector('[data-label=Card]').textContent.includes('0021') && "
               f"tr.querySelector('[data-label=Account]').textContent.includes({account['name']!r}))")
        tab.click(row + ".querySelector('[data-label=Name] a')")
        tab.until(f"!!({row})?.querySelector('[name=display_name]')")
        tab.click(row + ".querySelector('input[name=display_name]')")
        tab.call('Input.insertText', text='Generated Jo')
        tab.click(row + ".querySelector('button')")
        tab.until(f"location.pathname === '/manage' && location.hash === '#cardholder-{card['id']}' "
                  "&& document.querySelector('#cardholders tr:target [data-card-name]')?.innerText === 'Generated Jo'")
        assert_card_change(before, inspect(client)['cardholders'], card, 'Generated Jo')
        tab.click(row + ".querySelector('[data-label=Name] a')")
        tab.until(f"({row})?.querySelector('[name=display_name]')?.value === 'Generated Jo'")
        assert tab.evaluate("document.querySelector('#cardholders tbody label').control === "
                            "document.querySelector('#cardholders [name=display_name]')")
        # A second click in the cell can land directly on Save.
        assert tab.evaluate(row + ".querySelector('button').disabled")
        tab.call('Input.insertText', text='My draft')
        save(client, '/manage/cardholders/0021', {'cardholder_id': card['id'], 'account_id': 1,
                                                  'expected_name': 'Generated Jo', 'display_name': 'New Jo'})
        tab.click(row + ".querySelector('button')")
        tab.until("document.querySelector('#cardholders [role=alert]')?.innerText.includes('name changed')")
        assert 'Unsaved name: My draft' in tab.evaluate("document.querySelector('#cardholders [role=alert]').innerText")
        assert tab.evaluate(row + ".querySelector('[data-card-name]').innerText") == 'New Jo'
        assert_card_change(before, inspect(client)['cardholders'], card, 'New Jo')
        tab.click(row + ".querySelector('[data-label=Name] a')")
        tab.until(f"({row})?.querySelector('[name=display_name]')?.value === 'New Jo'")
        monkeypatch.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        tab.call('Input.insertText', text='Not saved')
        tab.key('Enter', 'Enter', 13)
        tab.until("document.querySelector('#cardholders [role=alert]')?.innerText.includes('read-only')")
        assert_card_change(before, inspect(client)['cardholders'], card, 'New Jo')
        tab.until("location.pathname === '/manage'")
        tab.call('Page.reload', ignoreCache=True)
        tab.until("document.body?.innerText.includes('Manage is read-only.')")
        assert tab.evaluate("document.querySelector('#cardholders').open")
        tab.until("document.querySelector('#cardholders').innerText.includes('New Jo')")
        assert not tab.evaluate("!!document.querySelector('#cardholders tbody :is(a, template, input)')")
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
    credit, = inspect(client)['choices']['card_accounts']
    save(client, '/manage/cardholders', {
        'account_key': credit['account_key'], 'card_last4': '0085', 'role': 'supplementary'})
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
        assert '••0085' in text and 'Supplementary' in text
    assert inspect(client) == data | {'read_only': True}
    assert snapshot(app_env) == before


def test_read_only_refuses_manage_forms_before_opening_a_writer(client, app_env, monkeypatch):
    with engine.write_tx(app_env) as conn:
        account = conn.execute('SELECT id FROM accounts ORDER BY id LIMIT 1').fetchone()[0]
        category = conn.execute("SELECT id FROM categories WHERE name != 'Uncategorized' LIMIT 1").fetchone()[0]
        repo_card_holders.observe(conn, '0021')
    account_fields = {'name': 'Generated cash', 'kind': 'cash'}
    credit, = inspect(client)['choices']['card_accounts']
    category_fields = {'name': 'Generated expense', 'brand_owner': 'shared', 'color': '#112233'}
    forms = {
        '/manage/accounts': account_fields,
        f'/manage/accounts/{account}': {**account_fields, 'is_active': '0'},
        f'/manage/accounts/{account}/opening': {'amount': '-12.34', 'posted_on': '2026-05-03'},
        f'/manage/accounts/{account}/statement-policy': {
            'configuration_state': 'unconfigured', 'effective_from_month': '2026-05', 'reason': 'Generated'},
        '/manage/categories': {**category_fields, 'kind': 'expense'},
        f'/manage/categories/{category}': category_fields,
        '/manage/cardholders': {'account_key': credit['account_key'], 'card_last4': '0021', 'role': 'primary'},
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
    origin = 'http://127.0.0.1:8080'
    headers = {'Accept': 'text/html', 'Origin': origin, 'Sec-Fetch-Site': 'same-origin'}
    browser = TestClient(client.app, base_url=origin, follow_redirects=False)
    for path in ('/manage/cardholders', '/manage/cardholders/0021'):
        result = browser.post(path, data=forms[path], headers=headers)
        assert result.status_code == 403 and result.headers['Cache-Control'] == 'no-store'
        assert 'read-only' in result.text and 'role="alert"' in result.text and 'Generated Jo' not in result.text
        for caller, source in ((client, origin), (browser, 'https://untrusted.example.invalid')):
            refused = caller.post(path, data=forms[path], headers={**headers, 'Origin': source})
            assert refused.status_code == 403 and refused.json()['detail'] == 'read_only'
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
            credit, = data['choices']['card_accounts']
            operation, = [op for op in guide['operations'] if op.endswith('/cardholders')]
            call(operation, 303, {'account_key': credit['account_key'], 'card_last4': '0009', 'role': 'primary'})
            data = call(guide['start'])
            cards = data['cardholders']
            registered = one(cards, account_id=credit['account_id'], card_last4='0009')
            assert registered['role'] == 'primary' and not registered['is_named']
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
