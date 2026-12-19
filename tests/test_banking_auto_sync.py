"""Generated scheduler tests: no network transport or ledger authority."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pytest

from app.banking.client import BankingError
from app.db import engine
from tests.test_banking_feed import banking as feed_banking, row  # noqa: F401


@pytest.fixture
def banking(feed_banking):
    service = feed_banking[0]
    service.auto_sync_enabled = lambda: True
    service.sync_interval_seconds = 900
    return feed_banking


def restart(service):
    from app.banking.service import BankingService

    return BankingService(db_path=service.db_path, private_dir=service.private_dir,
        credentials_file=service.credentials_file, origin=service.origin, completion_uri=service.completion_uri,
        enabled=service.enabled, strict_local=service.strict_local, read_only=service.read_only,
        auto_sync_enabled=service.auto_sync_enabled, sync_interval_seconds=service.sync_interval_seconds,
        sync_clock=service.sync_clock, transport=service.transport)


def test_operator_opt_in_uses_existing_member_grant_and_stages_only(banking, monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.web import app as web

    service, connection, _, _, calls = banking
    dispatched = threading.Event()
    existing_consent = rows(service, 'bank_consents')
    assert len(existing_consent) == 1 and existing_consent[0][3] == 1
    statement_policy = rows(service, 'account_statement_policies')
    assert statement_policy  # generated account initialization must be preserved, not counted as a poll write

    def provider(request):
        calls.append(request.url.path)
        assert json.loads(request.content)['options']['include_original_description'] is True
        dispatched.set()
        return httpx.Response(200, json=page([row()]))

    async def idle(stop):
        await stop.wait()

    async def no_warm():
        return None

    def settings(enabled):
        return Settings.model_construct(db_path=service.db_path, plaid_enabled=True, strict_local_mode=False,
            plaid_auto_sync_enabled=enabled, plaid_sync_interval_seconds=900,
            plaid_private_dir=service.private_dir, plaid_credentials_file=service.credentials_file)

    config = settings(False)
    monkeypatch.setattr(web, 'get_settings', lambda: config)
    monkeypatch.setattr(web, 'run_worker', idle)
    monkeypatch.setattr(web, 'warm', no_warm)
    for enabled in (False, True):
        config = settings(enabled)
        app = web.create_app()
        app.state.banking_service.transport = httpx.MockTransport(provider)
        with TestClient(app) as client:
            if enabled:
                assert dispatched.wait(2), 'lifespan did not dispatch a due automatic sync'
                # The provider call is not a commit receipt; await the committed overview.
                deadline = time.monotonic() + 2
                while client.get('/connections/data/overview').json()['connections'][0]['last_staged_at'] is None:
                    assert time.monotonic() < deadline
                    time.sleep(.01)
                assert client.get('/connections/data/feed').json()['rows'][0]['amount_cents'] == -1234
            status = client.get('/connections/data/overview').json()['connections'][0]['auto_sync']
            assert status['interval_seconds'] == 900 and status['inherited']
            assert status['enabled'] is enabled
            assert status['blocker'] == (None if enabled else 'server_off')
            assert bool(status['next_attempt_at']) is enabled
    assert calls == ['/transactions/sync']
    assert not rows(service, 'bank_sync_schedules')
    assert rows(service, 'bank_consents') == existing_consent  # no re-consent or extra grant on opt-in
    assert rows(service, 'account_statement_policies') == statement_policy
    assert_staging_only(service)


@pytest.mark.parametrize('gate,blocker', [
    ('opt-in', 'server_off'), ('Plaid', 'network'), ('strict-local', 'network'), ('read-only', 'read_only'),
    ('credentials', 'configuration'), ('private-directory', 'configuration'), ('consent', 'consent'),
    ('old-consent', 'consent'), ('member', 'member'), ('name-required', 'member'),
    ('excluded', 'mapping'), ('unmapped', 'mapping'),
    ('inactive-account', 'mapping'), ('repair', 'repair'), ('disconnected', 'disconnected'),
])
def test_auto_sync_refuses_before_provider(banking, gate, blocker):
    from app.banking.auto_sync import AutoSync, SyncSchedule
    from app.banking.service import CONSENT_VERSION

    service, connection, account, _, calls = banking
    if gate == 'opt-in':
        service.auto_sync_enabled = lambda: False
    elif gate == 'Plaid':
        service.enabled = lambda: False
    elif gate == 'strict-local':
        service.strict_local = lambda: True
    elif gate == 'read-only':
        service.read_only = lambda: True
    elif gate == 'credentials':
        service.credentials_file = None
    elif gate == 'private-directory':
        service.private_dir = None
    elif gate == 'consent':
        service.consent(1, granted=False, version=CONSENT_VERSION)
    elif gate == 'excluded':
        service.bind(connection, 'generated-account', account_id=account, included=False,
                     ownership='shared', role='primary', expected_revision=1)
    elif gate == 'unmapped':
        with engine.write_tx(service.db_path) as conn:
            conn.execute("INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state) "
                         "SELECT member_id,'other-generated-item',token_ref,consent_version,state FROM bank_connections")
            conn.execute("INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind) "
                         "VALUES (2,'generated-unmapped','Generated unmapped','CAD','chequing')")
            conn.execute("UPDATE bank_connections SET state='needs_repair' WHERE id=1")
    elif gate in {'member', 'name-required', 'inactive-account', 'repair', 'disconnected', 'old-consent'}:
        with engine.write_tx(service.db_path) as conn:
            conn.execute({'member': 'UPDATE household_members SET is_active=0 WHERE id=1',
                          'name-required': 'UPDATE household_members SET name_required=1 WHERE id=1',
                          'inactive-account': 'UPDATE accounts SET is_active=0',
                          'old-consent': "INSERT INTO bank_consents(member_id,version,granted) VALUES (1,'prior',1)",
                          'disconnected': "UPDATE bank_connections SET state='remove_uncertain'",
                          'repair': "UPDATE bank_connections SET state='needs_repair'"}[gate])
    target = service.overview()['connections'][-1]
    status = target['auto_sync']
    assert (status['state'], status['blocker'], status['next_attempt_at']) == ('blocked', blocker, None)
    assert not service.due_sync_connections()
    schedule = SyncSchedule(900, lambda: True)
    AutoSync(service, schedule).poll()
    with pytest.raises(BankingError):
        service.sync(target['id'], schedule=schedule)
    assert calls == []
    assert not rows(service, 'bank_sync_attempts')
    assert service.overview()['connections'][0]['last_staged_at'] is None
    assert_staging_only(service)


@pytest.mark.parametrize('gate', ['stop', 'binding', 'consent-aba'])
@pytest.mark.parametrize('more', [True, False])
def test_auto_sync_revalidates_before_next_page_and_commit(banking, gate, more):
    from app.banking.auto_sync import SyncSchedule
    from app.banking.service import CONSENT_VERSION

    service, connection, account, _, calls = banking
    stopping = threading.Event()

    def provider(req):
        calls.append(req.url.path)
        if gate == 'binding':
            service.bind(connection, 'generated-account', account_id=account, included=False,
                         ownership='shared', role='primary', expected_revision=1)
        elif gate == 'consent-aba':
            service.consent(1, granted=False, version=CONSENT_VERSION)
            service.consent(1, granted=True, version=CONSENT_VERSION)
        else:
            stopping.set()
        return httpx.Response(200, json=page([row()], more=more))

    service.transport = httpx.MockTransport(provider)
    with pytest.raises(BankingError, match='sync_consent_changed' if gate == 'consent-aba' else 'auto_sync_ineligible'):
        service.sync(connection, schedule=SyncSchedule(900, lambda: not stopping.is_set()))
    assert calls == ['/transactions/sync']
    assert service.overview()['connections'][0]['last_staged_at'] is None
    assert service.feed() == []
    assert not rows(service, 'bank_sync_attempts')
    assert_staging_only(service)


def test_scheduler_rechecks_account_after_credential_read(banking, monkeypatch):
    import app.banking.secrets as storage
    from app.banking.auto_sync import SyncSchedule

    service, connection, account, _, calls = banking
    private_read = storage.private_read

    def read_then_exclude(path):
        content = private_read(path)
        if path == service.credentials_file:
            service.bind(connection, 'generated-account', account_id=account, included=False,
                         ownership='shared', role='primary', expected_revision=1)
        return content

    monkeypatch.setattr(storage, 'private_read', read_then_exclude)
    with pytest.raises(BankingError, match='auto_sync_ineligible'):
        service.sync(connection, schedule=SyncSchedule(900, lambda: True))
    assert calls == []
    assert service.overview()['connections'][0]['last_staged_at'] is None


@pytest.mark.parametrize('change', ['withdraw', 'disable', 'none'])
def test_authority_rechecked_after_held_credentials_path_check(banking, monkeypatch, change):
    import app.banking.secrets as storage
    from app.banking.auto_sync import SyncSchedule
    from app.banking.service import CONSENT_VERSION

    service, connection, _, _, calls = banking
    at_final_path_check = threading.Event()
    release = threading.Event()
    calls_to_check = 0
    check_path = storage.check_private_path
    enabled = True
    service.enabled = lambda: enabled

    def held_check(path):
        nonlocal calls_to_check
        if path == service.credentials_file:
            calls_to_check += 1
            if calls_to_check == 2:  # first is inside private_read; second is the real pre-send path guard
                at_final_path_check.set()
                assert release.wait(5)
        return check_path(path)

    monkeypatch.setattr(storage, 'check_private_path', held_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(service.sync, connection, schedule=SyncSchedule(900, lambda: True))
        try:
            assert at_final_path_check.wait(3)
            assert calls == []
            if change == 'withdraw':
                service.consent(1, granted=False, version=CONSENT_VERSION)
            elif change == 'disable':
                enabled = False
        finally:
            release.set()
        if change == 'none':
            assert pending.result(3)['status'] == 'synced'
            assert calls == ['/transactions/sync']
            assert service.overview()['connections'][0]['last_staged_at'] is not None
        else:
            expected = 'current_member_consent_required' if change == 'withdraw' else 'egress_blocked'
            with pytest.raises(BankingError, match=expected):
                pending.result(3)
            assert calls == []
            assert service.overview()['connections'][0]['last_staged_at'] is None


def test_initial_not_ready_paces_next_attempt_without_recording_failure(banking, caplog):
    from app.banking.auto_sync import AutoSync, RETRY_SECONDS, SyncSchedule

    service, connection, _, pages, calls = banking
    pages[:] = [page(cursor=''), page()]
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]
    poller = AutoSync(service, SyncSchedule(900, lambda: True))
    poller.poll()
    assert calls == ['/transactions/sync']
    assert not rows(service, 'bank_windows')
    assert service.overview()['connections'][0]['last_staged_at'] is None
    assert 'bank_auto_sync_failed' not in caplog.text
    service = restart(service)
    poller = AutoSync(service, poller.schedule)
    assert rows(service, 'bank_sync_attempts') == [(connection, 'not_ready', now[0], now[0] + RETRY_SECONDS)]
    now[0] += RETRY_SECONDS - 1
    poller.poll()
    assert calls == ['/transactions/sync']
    now[0] += 1
    poller.poll()
    assert calls == ['/transactions/sync', '/transactions/sync']
    assert len(rows(service, 'bank_windows')) == 1
    assert not rows(service, 'bank_sync_attempts')
    assert service.overview()['connections'][0]['last_staged_at'] is not None
    assert not service.feed()


def test_retry_is_paced_and_successful_empty_window_retires_due_work(banking, caplog):
    from app.banking.auto_sync import AutoSync, RETRY_SECONDS, SyncSchedule

    service, connection, _, _, calls = banking
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]

    def provider(req):
        calls.append(req.url.path)
        if len(calls) == 1:
            return httpx.Response(429, json={'error_code': 'RATE_LIMIT_EXCEEDED', 'error_message': 'PRIVATE_RETRY_CANARY'})
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    poller = AutoSync(service, SyncSchedule(900, lambda: True))
    poller.poll()
    assert service.overview()['connections'][0]['last_staged_at'] is None
    assert 'bank_auto_sync_failed' in caplog.text
    assert 'PRIVATE_RETRY_CANARY' not in caplog.text
    service = restart(service)
    poller = AutoSync(service, poller.schedule)
    assert rows(service, 'bank_sync_attempts') == [(connection, 'failed', now[0], now[0] + RETRY_SECONDS)]
    now[0] += RETRY_SECONDS - 1
    poller.poll()
    assert len(calls) == 1
    now[0] += 1
    poller.poll()
    assert len(calls) == 2
    assert service.overview()['connections'][0]['last_staged_at'] is not None
    now[0] += service.sync_interval_seconds - 1
    # Success retires the retry; only the new committed window determines cadence.
    poller.poll()
    assert len(calls) == 2
    assert not rows(service, 'bank_sync_attempts') and not service.due_sync_connections(900)
    with pytest.raises(BankingError, match='auto_sync_not_due'):
        service.sync(connection, schedule=poller.schedule)  # a stale selected candidate cannot resend
    now[0] += 1
    assert service.due_sync_connections(900) == [connection]
    assert service.feed() == []
    assert_staging_only(service)


@pytest.mark.parametrize('scheduled_first', [False, True])
def test_auto_and_manual_share_per_connection_single_flight(banking, scheduled_first):
    from app.banking.auto_sync import SyncSchedule

    service, connection, _, _, calls = banking
    arrived = threading.Event()
    release = threading.Event()
    automatic = SyncSchedule(900, lambda: True)

    def provider(req):
        calls.append(req.url.path)
        arrived.set()
        assert release.wait(4)
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(service.sync, connection, schedule=automatic if scheduled_first else None)
        try:
            assert arrived.wait(2)
            with pytest.raises(BankingError, match='sync_in_progress'):
                service.sync(connection, schedule=None if scheduled_first else automatic)
            assert calls == ['/transactions/sync']
        finally:
            release.set()
        assert first.result(2)['status'] == 'synced'
    assert service.sync(connection)['generation'] == 2
    assert len(calls) == 2


def page(rows=None, cursor='generated-cursor', more=False):
    return {'added': rows or [], 'modified': [], 'removed': [], 'next_cursor': cursor, 'has_more': more}


def rows(service, table):
    with engine.read_conn(service.db_path) as conn:
        return [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')]


def assert_staging_only(service):
    for table in ('transactions', 'transaction_splits', 'bank_associations', 'bank_operations',
                  'statement_lines', 'account_statement_expectations', 'source_documents'):
        assert not rows(service, table), table
