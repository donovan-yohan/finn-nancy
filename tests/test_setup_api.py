"""Generated households. Discovery, approval, independent readback and resumption."""
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine

MONTH = '2026-04'
PATH = f'/api/setup?month={MONTH}'
FIRST, SECOND = 'A' * 43, 'B' * 43


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
def client(empty_db, tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('DB_PATH', empty_db)
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.delenv('API_TOKEN', raising=False)
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({
        name: hashlib.sha256(token.encode()).hexdigest() for name, token in [('first', FIRST), ('second', SECOND)]
    }))
    get_settings.cache_clear()
    from app.web.app import create_app

    session = TestClient(create_app(), headers=bearer(FIRST), follow_redirects=False)
    try:
        yield session
    finally:
        session.close()
        get_settings.cache_clear()


def snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def inspect(client, path=PATH):
    result = client.get(path)
    assert result.status_code == 200 and result.headers['x-fn-caller'] == 'api'
    assert result.headers['cache-control'] == 'no-store'
    return result.json()


def test_setup_is_private_and_does_not_record_progress(client, empty_db):
    before = snapshot(empty_db)
    assert inspect(client, '/api/manage')['accounts'] == []
    data = inspect(client)
    assert data['month'] == MONTH and not data['read_only']
    assert data['home_state'] == 'fresh' and data['next_step'] == 'accounts'
    assert data['steps']['accounts']['count'] == 0
    assert data['steps']['members']['ids'] == []
    assert data['steps']['statement_policy']['status'] == 'waiting'
    assert data['statements'] == []
    for extra in ('month=', 'month=2026-13', 'month=%202026-04', 'month=2026-04&month=2026-04',
                  'month=2026-04&name=Private'):
        reply = client.get('/api/setup?' + extra)
        assert reply.status_code == 400 and 'Private' not in reply.text
        assert reply.headers['cache-control'] == 'no-store'
    assert client.get('/api/setup').status_code == 422
    assert snapshot(empty_db) == before


def test_each_agent_checks_its_own_access(client, monkeypatch):
    for path in ('/api/help', PATH):
        assert client.get(path).headers['x-fn-api-client'] == 'first'
        second = client.get(path, headers=bearer(SECOND))
        assert second.status_code == 200 and second.headers['x-fn-api-client'] == 'second'
        for token in (FIRST, SECOND):
            assert token not in second.text and hashlib.sha256(token.encode()).hexdigest() not in second.text
        assert TestClient(client.app).get(path).status_code == 401
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({'second': hashlib.sha256(SECOND.encode()).hexdigest()}))
    get_settings.cache_clear()
    for path in ('/api/help', PATH):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=bearer(SECOND)).status_code == 200
    monkeypatch.delenv('API_CLIENT_TOKEN_DIGESTS')
    get_settings.cache_clear()
    for path in ('/api/help', PATH):
        for caller in (client, TestClient(client.app)):
            reply = caller.get(path)
            assert reply.status_code == 503 and 'operator' in reply.json()['detail']
    monkeypatch.setenv('API_TOKEN', 'generated-legacy')
    get_settings.cache_clear()
    assert client.get(PATH, headers=bearer('generated-legacy')).status_code == 200


def operation(workflow, key, *inputs):
    instruction = workflow['operations'][key]
    for field in inputs:
        assert field in instruction
    return key.split()[1]


def lose_reply(client, path, **kwargs):
    # The server executes the ordinary command, but the caller never gets a receipt.
    def disconnect(response):
        raise ConnectionError('lost reply')

    client.event_hooks['response'].append(disconnect)
    try:
        with pytest.raises(ConnectionError, match='lost reply'):
            client.post(path, **kwargs)
    finally:
        client.event_hooks['response'].remove(disconnect)


def test_guided_setup_follows_served_workflows_and_recovers_exact_effects(client):
    guide = inspect(client, '/api/help')
    assert guide['guide_version'] == 12
    flows = guide['workflows']
    setup = flows['setup']
    assert setup['start'] == 'GET /api/setup'
    start = operation(setup, setup['start'], 'month=YYYY-MM', 'read_only', 'next_step') + f'?month={MONTH}'
    state = inspect(client, start)
    for step in state['steps'].values():
        flow = flows[step['workflow']]
        assert step['readback'] == flow['start'].split()[1].format(month=MONTH) + (
            f'?month={MONTH}' if step['workflow'] == 'manage' else '')
    people = flows[state['steps']['members']['workflow']]
    overview = state['steps']['members']['readback']
    assert inspect(client, overview)['members'] == []
    add = operation(people, 'POST /connections/data/member', 'name')
    lose_reply(client, add, json={'name': 'Generated Robin'})
    person, = inspect(client, overview)['members']
    assert person['name'] == 'Generated Robin' and not person['needs_name'] and person['latest_consent'] is None
    state = inspect(client, start)
    assert state['home_state'] == 'resume' and state['steps']['members']['ids'] == [person['id']]
    assert state['next_step'] == 'accounts'
    step = state['steps']['accounts']
    manage = flows[step['workflow']]
    before = inspect(client, step['readback'])
    assert before['accounts'] == [] and 'credit' in before['choices']['account_kinds']
    approved = dict(name='Generated reserve', kind='credit', institution='Synthetic', external_ref='')
    create = operation(manage, 'POST /manage/accounts', *approved)
    lose_reply(client, create, data=approved)
    account, = inspect(client, step['readback'])['accounts']
    key = account['id']
    assert approved.items() <= account.items() and account['is_active'] and account['opening'] is None
    assert account['currency'] == 'CAD' and 'CAD' in manage['operations']['POST /manage/accounts']
    state = inspect(client, start)
    assert state['home_state'] == 'ready' and state['next_step'] == 'statement_policy'
    assert state['steps']['statement_policy']['ids'] == [key]
    assert state['steps']['statement_preparation']['count'] == 0
    assert state['steps']['statement_review']['status'] == 'waiting'
    assert state['steps']['statement_evidence']['status'] == 'waiting'
    assert inspect(client, '/api/setup?month=2025-01')['home_state'] == 'ready'
    assert all(word not in str(state) for word in ('Generated', 'Synthetic', 'consent', 'digest'))

    policy = dict(effective_from_month=MONTH, configuration_state='configured', requirement_mode='required',
                  cadence='monthly', reason='Generated monthly choice')
    action = operation(manage, 'POST /manage/accounts/{account_id}/statement-policy', *policy)
    lose_reply(client, action.format(account_id=key), data=policy)
    same, = inspect(client, step['readback'])['accounts']
    saved = same['statement_policy']
    assert same['id'] == key and not same['prepared'] and same['requirement'] == 'required'
    assert saved['id'] != account['statement_policy']['id']
    assert 'The audit reason is not returned' in manage['verify']
    assert 'The audit reason is not returned' in guide['guide_markdown']
    assert saved == {k: v for k, v in policy.items() if k != 'reason'} | {
        'id': saved['id'], 'anchor_month': None, 'active_from': None, 'active_to': None}
    state = inspect(client, start)
    assert state['next_step'] == 'statement_preparation'
    row, = state['statements']
    assert row['planned'] == 'required' and row['requirement'] is None and row['lifecycle'] is None
    assert row['policy_id'] == saved['id'] and state['steps']['statement_evidence']['count'] == 0
    prepare = state['steps']['statement_preparation']
    assert prepare['ids'] == [key]
    close = flows[prepare['workflow']]
    before = inspect(client, prepare['readback'])
    planned, = before['statement_matrix']
    assert not planned['materialized'] and planned['policy_id'] == saved['id']
    fields = {'month': MONTH, 'actor': 'Generated reviewer', 'reason': 'Generated approval', 'confirm_prepare': '1'}
    path = operation(close, 'POST /close/prepare', *fields)
    assert path == before['allowed_actions']['prepare']
    lose_reply(client, path, data=fields)
    result = inspect(client, prepare['readback'])
    prepared, = result['statement_matrix']
    assert prepared['account_id'] == key and prepared['policy_id'] == saved['id']
    assert prepared['materialized'] and prepared['requirement_state'] == 'required'
    assert prepared['lifecycle_state'] == 'expected' and prepared['document_count'] == 0
    assert not result['locked'] and 'prepare' not in result['allowed_actions']
    state = inspect(client, start)
    assert state['next_step'] == 'statement_evidence' and state['steps']['statement_evidence']['ids'] == [key]
    assert state['statements'][0]['expectation_id'] == prepared['expectation_id']
    assert state['statements'][0]['prepared_policy_id'] == saved['id']
    assert inspect(client, step['readback'])['accounts'] == [same | {'prepared': True}]


@pytest.mark.parametrize('active', [False, True])
def test_named_recovery_keeps_its_identity_even_when_it_leaves_the_list(client, empty_db, active):
    with engine.write_tx(empty_db) as conn:
        key = conn.execute("""INSERT INTO household_members(name,slug,source,is_active,name_required)
                            VALUES ('Generated placeholder','generated-old','seed',?,1)""", (active,)).lastrowid
    assert key is not None
    flows = inspect(client, '/api/help')['workflows']
    step = inspect(client)['steps']['member_names']
    assert step['ids'] == [key] and step['count'] == 1
    person, = inspect(client, step['readback'])['members']
    assert person['id'] == key and person['needs_name'] and bool(person['is_active']) is active
    path = operation(flows['setup'], 'GET /api/setup/members/{member_id}', 'name', 'is_active', 'needs_name')
    exact = path.format(member_id=key)
    assert TestClient(client.app).get(exact).status_code == 401
    assert client.get(path.format(member_id=key + 1)).status_code == 404
    assert inspect(client, exact)['needs_name']
    rename = operation(flows[step['workflow']], 'POST /connections/data/member/{member_id}', 'name')
    lose_reply(client, rename.format(member_id=key), json={'name': 'Generated River'})
    assert inspect(client, exact) == {'id': key, 'name': 'Generated River', 'is_active': active, 'needs_name': False}
    assert bool(inspect(client, step['readback'])['members']) is active
    assert inspect(client)['steps']['member_names']['ids'] == []


def test_manual_account_and_stale_policy_resume_without_overwriting_snapshots(client, empty_db, monkeypatch):
    from app.db import repo_close

    manual = TestClient(client.app, follow_redirects=False)
    add = '/manage/accounts'
    assert manual.post(add, data={'name': 'Generated savings', 'kind': 'savings'}).status_code == 303
    state = inspect(client)
    key, = state['steps']['statement_policy']['ids']
    proposal = {'effective_from_month': MONTH, 'configuration_state': 'configured', 'requirement_mode': 'required',
                'cadence': 'monthly', 'reason': 'Generated choice'}
    path = f'/manage/accounts/{key}/statement-policy'
    fields = {'month': MONTH, 'actor': 'Generated operator', 'reason': 'Generated review', 'confirm_prepare': '1'}
    assert manual.post('/close/prepare', data=fields).status_code == 303
    assert manual.post(path, data=proposal).status_code == 303
    later = inspect(client)
    row, = later['statements']
    assert row['prepared_policy_id'] == state['statements'][0]['policy_id'] != row['policy_id']
    assert row['requirement'] == 'unconfigured' and row['planned'] == 'required'
    assert later['next_step'] == 'statement_review' and later['steps']['statement_review']['ids'] == [key]
    assert later['steps']['statement_preparation']['count'] == 0
    assert later['steps']['statement_evidence']['status'] == 'waiting'
    with engine.write_tx(empty_db) as conn:
        repo_close.mark_closed(conn, MONTH, reason='Generated lock')
    locked = inspect(client)
    assert locked['locked']
    before = snapshot(empty_db)
    assert client.post(path, data=proposal).status_code == 409
    assert inspect(client) == locked
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    readonly = inspect(client)
    assert readonly['read_only'] and readonly['locked']
    assert readonly['steps']['members']['action'] == 'Review people'
    assert readonly['statements'] == locked['statements']
    assert client.post(add, data={'name': 'Generated other', 'kind': 'credit'}).status_code == 403
    assert client.post('/close/prepare', data=fields).status_code == 403
    assert snapshot(empty_db) == before


def test_active_scope_and_evidence_advance_only_from_real_expectations(client, empty_db):
    from app.db import repo_statement_expectations as policies
    from tests.test_statement_expectations import _account, _prepare, _required_policy, _statement_document

    with engine.write_tx(empty_db) as conn:
        inactive = _account(conn, name='Generated old')
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (inactive,))
    assert inspect(client)['home_state'] == 'resume'
    with engine.write_tx(empty_db) as conn:
        credit = _account(conn)
        _required_policy(conn, credit)
        _required_policy(conn, credit, effective_from_month='2090-01', cadence='annual', anchor_month=11)
        cash = _account(conn, kind='cash', name='Generated cash')
        savings = _account(conn, kind='savings', name='Generated savings')
        _required_policy(conn, savings, cadence='quarterly', anchor_month=5)
    state = inspect(client)
    assert state['steps']['accounts']['ids'] == [credit, cash, savings]
    assert state['steps']['statement_preparation']['ids'] == [credit, cash, savings]
    assert [s['planned'] for s in state['statements']] == ['required', 'exempt', 'not_due']
    future = inspect(client, '/api/setup?month=2090-04')
    assert future['future'] and future['statements'][0]['planned'] == 'not_due'
    assert future['steps']['statement_preparation']['readback'] == '/api/manage?month=2090-04'
    with engine.write_tx(empty_db) as conn:
        expectation = _prepare(conn, credit)['id']
        _prepare(conn, cash)
        _prepare(conn, savings)
        document, _ = _statement_document(conn, account_id=credit, period=MONTH, ref='setup', match_status='ignored')
    audit = {'actor': 'Generated reviewer', 'reason': 'Generated evidence'}
    for expected in ('expected', 'received', 'reviewed', 'reconciled'):
        with engine.write_tx(empty_db) as conn:
            if expected == 'received':
                policies.attach_document(conn, expectation, document, automatic=True, **audit)
            elif expected == 'reviewed':
                policies.mark_reviewed(conn, expectation, **audit)
            elif expected == 'reconciled':
                policies.mark_reconciled(conn, expectation, **audit)
        data = inspect(client)
        assert data['statements'][0]['lifecycle'] == expected
        evidence = data['steps']['statement_evidence']
        assert evidence['ids'] == ([] if expected == 'reconciled' else [credit])
        assert evidence['status'] == ('ready' if expected == 'reconciled' else 'needed')
    # An inactive account is outside Setup, but Close still includes it.
    close = inspect(client, evidence['readback'])
    assert close['statement_setup_required'] and len(close['statement_matrix']) == 4


def test_standalone_setup_does_not_mix_reads_across_a_concurrent_save(empty_db, monkeypatch):
    from app.db import repo_budgets
    from app.setup import setup_status
    from tests.test_statement_expectations import _account

    read_members = repo_budgets.household_members

    def save_after_first_read(conn):
        members = read_members(conn)
        with engine.write_tx(empty_db) as other:
            _account(other)
            repo_budgets.create_household_member(other, name='Generated concurrent member')
        return members

    with engine.read_conn(empty_db) as conn:
        with monkeypatch.context() as patch:
            patch.setattr(repo_budgets, 'household_members', save_after_first_read)
            first = setup_status(conn, MONTH, read_only=False)
        assert first.steps['members'].count == first.steps['accounts'].count == 0
        second = setup_status(conn, MONTH, read_only=False)
        assert second.steps['members'].count == second.steps['accounts'].count == 1


def test_home_snapshot_can_be_reused_without_committing_its_owner(empty_db):
    from app.setup import setup_status
    from tests.test_statement_expectations import _account

    with engine.read_conn(empty_db) as conn:
        conn.execute('BEGIN')
        assert conn.execute('SELECT count(*) FROM accounts').fetchone()[0] == 0
        with engine.write_tx(empty_db) as other:
            key = _account(other)
        assert setup_status(conn, MONTH, read_only=False).home_state == 'fresh'
        assert conn.in_transaction
        conn.rollback()
        assert setup_status(conn, MONTH, read_only=False).steps['accounts'].ids == [key]
        assert not conn.in_transaction and conn.total_changes == 0


def test_installed_client_resumes_manual_work_without_another_create(client, tmp_path):
    import os
    from pathlib import Path
    import subprocess

    from tests.test_goal_preview_browser import _server

    fn = Path(__file__).resolve().parents[1] / '.venv/bin/fn'
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}

    def call(request, fields=None):
        args = [str(fn), 'api', *request.split()]
        if fields:
            args.extend(['--form', '--data', '-'])
        result = subprocess.run(args, env=env, cwd=tmp_path, input=json.dumps(fields),
                                capture_output=True, text=True, check=True, timeout=20)
        reply = json.loads(result.stdout)
        assert reply['status_code'] == (303 if fields else 200) and reply['caller'] == 'api'
        return reply['data']

    with _server() as origin:
        env.update(FN_API_URL=origin, FN_API_KEY=SECOND)
        guide = call('GET /api/help')
        assert guide['guide_version'] == 12
        setup = guide['workflows']['setup']['start'] + '?month=' + MONTH
        before = call(setup)
        assert before['next_step'] == 'accounts'
        # While the agent waits for approval, a household member completes the step.
        manual = TestClient(client.app, follow_redirects=False)
        assert manual.post('/manage/accounts', data={'name': 'Generated wallet', 'kind': 'cash'}).status_code == 303
        state = call(setup)
        assert state['next_step'] == 'statement_preparation'
        account, = call('GET ' + before['steps']['accounts']['readback'])['accounts']
        assert account['kind'] == 'cash' and account['opening'] is None and account['requirement'] == 'exempt'
        assert state['steps']['accounts']['ids'] == [account['id']]
        step = state['steps']['statement_preparation']
        close = 'GET ' + step['readback']
        plan = call(close)
        row, = plan['statement_matrix']
        assert row['account_id'] == account['id'] and not row['materialized']
        prepare = 'POST ' + plan['allowed_actions']['prepare']
        assert 'confirm_prepare' in guide['workflows'][step['workflow']]['operations'][prepare]
        call(prepare, {'month': MONTH, 'actor': 'Generated reviewer', 'reason': 'Generated plan', 'confirm_prepare': 1})
        saved, = call(close)['statement_matrix']
        assert saved['materialized'] and saved['expectation_id'] and saved['policy_id'] == row['policy_id']
        assert saved['account_id'] == account['id'] and saved['requirement_state'] == 'exempt'
        resumed = call(setup)
        assert resumed['home_state'] == 'ready' and resumed['steps']['statement_evidence']['status'] == 'not_required'
        assert resumed['statements'][0]['expectation_id'] == saved['expectation_id']
        assert call('GET ' + before['steps']['accounts']['readback'])['accounts'] == [account | {'prepared': True}]
