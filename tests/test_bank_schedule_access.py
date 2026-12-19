"""A connector's client is a capability, not a public member ID or a CSRF token."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app.banking.service import CONSENT_VERSION
from app.cli import app as cli
from app.config import Settings, get_settings
from app.db import engine
from app.web.app import create_app
from tests.test_banking_auto_complete import Provider, succeeded

ORIGIN = 'https://banking.example.invalid'
GENERATED_KEY = secrets.token_urlsafe(24)
OVERVIEW = '/connections/data/overview'
SAVE = '/connections/data/auto-sync'


@pytest.fixture
def household(household_db, tmp_path, monkeypatch):
    credential = tmp_path / 'generated-credentials.json'
    credential.write_text(json.dumps({'client_id': 'generated-client', 'secret': 'generated-private'}))
    credential.chmod(0o600)
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    for name, value in {
        'API_TOKEN': GENERATED_KEY, 'DB_PATH': household_db, 'DATA_DIR': str(tmp_path),
        'PLAID_CREDENTIALS_FILE': str(credential), 'PLAID_PRIVATE_DIR': str(tmp_path / 'private'),
        'PLAID_ORIGIN': ORIGIN, 'PLAID_COMPLETION_URI': ORIGIN + '/connections',
        'STRICT_LOCAL_MODE': 'false', 'PLAID_ENABLED': 'true', 'READ_ONLY': 'false',
        'PLAID_AUTO_SYNC_ENABLED': 'true', 'PLAID_SYNC_INTERVAL_SECONDS': '3600',
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    provider = Provider()
    provider.sessions = [succeeded()]

    def connect(*, key=None, app=None, cookies=None):
        application = app or create_app()
        application.state.banking_service.transport = httpx.MockTransport(provider)
        headers = {'Authorization': f'Bearer {key}'} if key else {}
        return TestClient(application, base_url=ORIGIN, headers=headers, cookies=cookies)

    yield connect, provider
    get_settings.cache_clear()


def _headers(client):
    response = client.get(OVERVIEW)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    return {'Origin': ORIGIN, 'X-Banking-CSRF': response.json()['csrf']}


def _link(client):
    service = client.app.state.banking_service
    service.consent(1, granted=True, version=CONSENT_VERSION)
    headers = _headers(client)
    start = client.post('/connections/data/link/start', json={'member_id': 1}, headers=headers)
    assert start.status_code == 200
    assert not client.get(OVERVIEW).json()['connections']
    [result] = service.complete_pending_links()
    assert result['status'] == 'connected'
    return result['connection_id']


def _card(client):
    [connection] = client.get(OVERVIEW).json()['connections']
    return connection['auto_sync']


def _command(connection, card, **overrides):
    return dict({'connection_id': connection, 'member_id': 1, 'enabled': True, 'interval_seconds': 3600,
                 'expected_revision': card['revision'], 'expected_consent_id': card['consent_id'],
                 'expected_access_revision': card['access_revision']}, **overrides)


def _rows(path, *tables):
    with engine.read_conn(path) as conn:
        return {name: conn.execute(f'SELECT * FROM {name}').fetchall() for name in tables}


@pytest.mark.parametrize('not_ready', [True, False])
def test_manual_sync_preserves_provider_result_when_receipt_fails(household, household_db, not_ready, caplog):
    connect, _ = household
    client = connect(key=GENERATED_KEY)
    cid = _link(client)
    service = client.app.state.banking_service
    calls = []

    def provider(request):
        calls.append(request.url.path)
        if not_ready:
            return httpx.Response(200, json={'added': [], 'modified': [], 'removed': [],
                                             'has_more': False, 'next_cursor': ''})
        return httpx.Response(429, json={'error_code': 'RATE_LIMIT_EXCEEDED', 'error_message': 'private'})

    service.transport = httpx.MockTransport(provider)
    with engine.write_tx(household_db) as conn:
        conn.execute("""CREATE TRIGGER unavailable BEFORE INSERT ON bank_sync_attempts
            BEGIN SELECT RAISE(ABORT, 'synthetic receipt failure'); END""")
    response = client.post('/connections/data/sync', json={'connection_id': cid})
    if not_ready:
        assert response.status_code == 200
        assert response.json() == {'status': 'not_ready', 'observations': 0}
    else:
        assert response.status_code == 409
        assert response.json() == {'detail': 'RATE_LIMIT_EXCEEDED'}
    card = _card(client)
    assert card['outcome'] == ('not_ready' if not_ready else 'failed') and card['retry_at']
    assert card['attempt_unsaved']
    assert 'Couldn’t save this attempt' in client.get('/connections').text
    warnings = [r.getMessage() for r in caplog.records if r.name == 'uvicorn.error.banking' and r.levelname == 'WARNING']
    assert warnings == ['{"event":"bank_sync_attempt_not_saved"}']
    assert calls == ['/transactions/sync']
    assert not any(_rows(household_db, 'bank_windows', 'bank_sync_attempts', 'bank_observations').values())


@pytest.mark.parametrize('keyed', [True, False])
def test_new_exchange_grants_only_the_initiating_client_across_restart(household, household_db, keyed):
    connect, provider = household
    key = GENERATED_KEY if keyed else None
    owner = connect(key=key)
    if not keyed:
        assert 'This browser will control' in owner.get('/connections').text
    cid = _link(owner)
    before_calls = provider.calls.copy()
    before = _rows(household_db, 'bank_consents', 'bank_bindings', 'bank_windows', 'transactions', 'accounts')
    card = _card(owner)
    assert not card['enabled'] and card['interval_seconds'] == 3600 and not card['inherited']
    assert card['authorized'] and card['can_edit'] and card['can_enable']
    assert card['pairing_id'] is None and card['next_attempt_at'] is None
    assert len(owner.get(OVERVIEW).json()['connections'][0]['accounts']) == 3
    if keyed:
        assert not owner.cookies
    else:
        cookie = next(item for item in owner.cookies.jar if item.name.startswith('__Host-'))
        assert cookie.secure and cookie.path == '/' and cookie.has_nonstandard_attr('HttpOnly')
        assert cookie.expires is not None and cookie.get_nonstandard_attr('SameSite') == 'lax'
        assert cookie.value not in owner.get(OVERVIEW).text
        with engine.read_conn(household_db) as conn:
            assert cookie.value not in '\n'.join(conn.iterdump())
    foreign = connect(app=owner.app, key=None if keyed else GENERATED_KEY,
                      cookies=None if keyed else owner.cookies)
    command = _command(cid, card)
    for other in (foreign, connect(app=owner.app)):
        denied = _card(other)
        assert not denied['authorized'] and not denied['can_edit'] and denied['pairing_id']
        assert other.post(SAVE, json=command, headers=_headers(other)).status_code == 403
    assert owner.post(SAVE, json={**command, 'member_id': 2}, headers=_headers(owner)).status_code == 403
    assert not _card(owner)['enabled']

    # Losing the ephemeral CSRF session must not lose this client's editing grant.
    resumed = connect(key=key, cookies=owner.cookies)
    assert _card(resumed)['authorized']
    saved = resumed.post(SAVE, json=command, headers={} if keyed else _headers(resumed))
    assert saved.status_code == 200 and saved.json()['status'] == 'saved'
    assert saved.headers['x-fn-caller'] == ('api' if keyed else 'web_ui')
    after = _card(resumed)
    assert after['enabled'] and after['revision'] == saved.json()['revision'] > card['revision']
    assert after['state'] == 'blocked' and after['blocker'] == 'mapping' and after['next_attempt_at'] is None
    assert resumed.post(SAVE, json=command, headers=_headers(resumed)).status_code == 409
    assert provider.calls == before_calls and _rows(household_db, *before) == before


def test_browser_origin_confirmation_policy_and_consent_fences(household, household_db, monkeypatch):
    connect, provider = household
    owner = connect()
    cid = _link(owner)
    before_calls = provider.calls.copy()
    card = _card(owner)
    original = _command(cid, card)
    headers = _headers(owner)
    for bad in ({}, {'Origin': ORIGIN}, {**headers, 'Origin': 'https://untrusted.example.invalid'},
                [*headers.items(), ('Origin', 'https://untrusted.example.invalid')],
                [*headers.items(), ('X-Banking-CSRF', 'another-value')],
                [(b'Origin', ORIGIN.encode()), (b'X-Banking-CSRF', b'\xff')]):
        assert owner.post(SAVE, json=original, headers=bad).status_code == 403
    assert owner.post(SAVE, json=original, headers={**headers, 'Authorization': 'Bearer rejected'}).status_code == 401
    for patch in ({'interval_seconds': 899}, {'interval_seconds': 86401}, {'interval_seconds': True},
                  {'enabled': 1}, {'connection_id': 2**63}, {'pairing_id': 'not authority'}):
        response = owner.post(SAVE, json={**original, **patch}, headers=headers)
        assert response.status_code == 422 and 'not authority' not in response.text
    assert owner.post(SAVE + '?member_id=1', json=original, headers=headers).status_code == 422
    repeated = json.dumps(original)[:-1] + ', "enabled":true}'
    assert owner.post(SAVE, content=repeated, headers={**headers, 'Content-Type': 'application/json'}).status_code == 422
    service = owner.app.state.banking_service
    service.consent(1, granted=False, version=CONSENT_VERSION)
    assert owner.post(SAVE, json=original, headers=headers).status_code == 409
    revoked = _card(owner)
    assert not revoked['can_enable'] and revoked['blocker'] == 'consent'
    assert owner.post(SAVE, json=_command(cid, revoked), headers=headers).status_code == 409
    service.consent(1, granted=True, version=CONSENT_VERSION)
    assert owner.post(SAVE, json=original, headers=headers).status_code == 409
    refreshed = _command(cid, _card(owner))
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert not _card(owner)['can_edit']
    assert owner.post(SAVE, json=refreshed, headers=headers).status_code == 409
    assert _card(owner)['revision'] == card['revision']
    assert provider.calls == before_calls


def test_local_operator_can_recover_only_the_verified_target_and_retires_old_client(household, household_db):
    connect, provider = household
    owner = connect()
    cid = _link(owner)
    original = _card(owner)
    replacement = connect(key=GENERATED_KEY)
    target = _card(replacement)
    before_calls = provider.calls.copy()
    before = _rows(household_db, 'bank_sync_schedules', 'bank_consents', 'bank_bindings', 'bank_windows')

    def pair(member_id):
        return CliRunner().invoke(cli, [
            'pair-sync-client', '--db', household_db, '--connection-id', str(cid), '--member-id', str(member_id),
            '--pairing-id', target['pairing_id'], '--expected-access-revision', str(target['access_revision']),
            '--confirm-replacement',
        ])

    assert pair(2).exit_code != 0 and _card(owner)['authorized']
    result = pair(1)
    assert result.exit_code == 0 and target['pairing_id'] not in result.output
    assert pair(1).exit_code != 0
    assert not _card(owner)['authorized'] and _card(replacement)['authorized']
    assert owner.post(SAVE, json=_command(cid, original), headers=_headers(owner)).status_code == 403
    assert replacement.post(SAVE, json=_command(cid, target)).status_code == 409
    assert _rows(household_db, *before) == before and provider.calls == before_calls
    assert replacement.post(SAVE, json=_command(cid, _card(replacement))).status_code == 200


def test_legacy_operator_pairing_checks_the_displayed_connection_and_transcription(household, household_db, monkeypatch):
    connect, provider = household
    client = connect(key=GENERATED_KEY)
    with engine.write_tx(household_db) as conn:
        conn.execute('INSERT INTO bank_consents(member_id, version, granted) VALUES (1, ?, 1)', (CONSENT_VERSION,))
        for n in (1, 2):
            conn.execute('''INSERT INTO bank_connections(id, member_id, item_id, token_ref, consent_version, state)
                            VALUES (?, 1, ?, ?, ?, 'active')''', (n, f'item-{n}', f'ref-{n}', CONSENT_VERSION))

    def cards():
        return {c['id']: c['auto_sync'] for c in client.get(OVERVIEW).json()['connections']}

    before = cards()
    for cid, card in before.items():
        assert card['inherited'] and card['enabled'] and not card['can_edit']
        assert card['access_revision'] == card['revision'] == 0
        assert client.post(SAVE, json=_command(cid, card)).status_code == 403
    pairing = before[1]['pairing_id']
    page = client.get('/connections').text
    assert pairing in page and 'Ask the household operator to pair' in page
    assert 'Use the browser or client' not in page

    def grant(code, *, confirmed=True):
        return CliRunner().invoke(cli, [
            'pair-sync-client', '--db', household_db, '--connection-id', '1', '--member-id', '1',
            '--pairing-id', code, '--expected-access-revision', '0',
            *(['--confirm-replacement'] if confirmed else []),
        ])

    assert grant(pairing, confirmed=False).exit_code != 0
    assert grant(before[2]['pairing_id']).exit_code != 0
    assert grant(('f' if pairing[0] != 'f' else 'e') + pairing[1:]).exit_code != 0
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert grant(pairing).exit_code != 0
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    assert cards() == before
    assert grant(pairing).exit_code == 0
    assert cards()[2] == before[2]
    paired = cards()[1]
    assert paired['can_edit'] and paired['inherited'] and paired['access_revision'] == 1
    assert client.post(SAVE, json=_command(1, paired, enabled=False)).status_code == 200
    manual = cards()[1]
    assert not manual['inherited'] and not manual['enabled']
    assert cards()[2] == before[2] and not provider.calls


def test_rotated_key_does_not_inherit_edit_access(household, monkeypatch):
    connect, provider = household
    client = connect(key=GENERATED_KEY)
    cid = _link(client)
    original = _card(client)
    before = provider.calls.copy()
    monkeypatch.setenv('API_TOKEN', 'generated-replacement')
    get_settings.cache_clear()
    rotated = connect(key='generated-replacement')
    assert client.post(SAVE, json=_command(cid, original)).status_code == 401
    assert not _card(rotated)['authorized']
    assert rotated.post(SAVE, json=_command(cid, original)).status_code == 403
    assert _card(rotated)['revision'] == original['revision'] and provider.calls == before


def test_superseded_repair_cannot_transfer_the_schedule(household, household_db):
    connect, provider = household
    original = connect()
    cid = _link(original)
    authority = _rows(household_db, 'bank_sync_grants', 'bank_link_schedule_clients', 'bank_sync_schedules')
    with engine.write_tx(household_db) as conn:
        conn.execute("UPDATE bank_connections SET state='needs_repair' WHERE id=?", (cid,))
    other = connect(key=GENERATED_KEY)
    repair = other.post('/connections/data/link/start', json={'connection_id': cid, 'member_id': 1})
    assert repair.status_code == 200
    with engine.write_tx(household_db) as conn:
        conn.execute("UPDATE bank_connections SET state='active' WHERE id=?", (cid,))
    before = provider.calls.copy()
    result = other.post('/connections/data/link/finish', json={'session_id': repair.json()['session_id']})
    assert result.status_code == 200 and result.json()['status'] == 'connected'
    assert _rows(household_db, *authority) == authority
    assert _card(original)['authorized'] and not _card(other)['authorized']
    assert provider.calls == before


def test_installed_client_saves_locally_from_help_and_recovers_a_lost_reply(household, tmp_path, monkeypatch):
    import os
    from pathlib import Path
    import subprocess

    from tests.test_goal_preview_browser import _server

    connect, provider = household
    cid = _link(connect(key=GENERATED_KEY))
    before = provider.calls.copy()
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    fn = Path(__file__).resolve().parents[1] / '.venv/bin/fn'
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}

    def call(operation, fields=None, *, status=200):
        args = [str(fn), 'api', *operation.split()]
        if fields is not None:
            args.extend(['--data', '-'])
        result = subprocess.run(args, env=env, cwd=tmp_path, input=json.dumps(fields),
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == (1 if status >= 400 else 0), result.stderr
        reply = json.loads(result.stdout)
        assert reply['caller'] == 'api' and reply['status_code'] == status
        return reply['data']

    with _server() as origin:
        env.update(FN_API_URL=origin, FN_API_KEY=GENERATED_KEY)
        workflow = call('GET /api/help')['workflows']['connections']
        operation, = [op for op in workflow['operations'] if op.endswith('/auto-sync')]
        connection, = call(workflow['start'])['connections']
        card = connection['auto_sync']
        assert connection['id'] == cid and card['can_edit'] and card['can_enable']
        interval, = [o['seconds'] for o in card['intervals'] if o['seconds'] == 1800]
        request = _command(cid, card, interval_seconds=interval)
        call(operation, request)  # No client-side receipt used to confirm the save.
        after, = call(workflow['start'])['connections']
        saved = after['auto_sync']
        assert saved['revision'] == card['revision'] + 1 and saved['interval_seconds'] == interval
        assert saved['enabled'] and saved['state'] == 'blocked' and saved['blocker'] == 'network'
        assert saved['next_attempt_at'] is None and after['last_staged_at'] is None
        call(operation, request, status=409)
        assert call(workflow['start'])['connections'] == [after]
    assert provider.calls == before
