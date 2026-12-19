"""Connection-local scheduling through real sync, generated SQLite and MockTransport."""
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx
import pytest

from app.banking.auto_sync import AutoSync, SyncSchedule
from app.banking.client import BankingError
from app.db import engine
from tests.test_banking_auto_sync import assert_staging_only, page, restart, rows
from tests.test_banking_feed import banking, row  # noqa: F401


def preference(service, cid, *, enabled, interval=900):
    with engine.write_tx(service.db_path) as conn:
        conn.execute('''INSERT INTO bank_sync_schedules(connection_id,enabled,interval_seconds,revision)
            VALUES (?,?,?,1) ON CONFLICT(connection_id) DO UPDATE SET enabled=excluded.enabled,
            interval_seconds=excluded.interval_seconds,revision=revision+1''', (cid, enabled, interval))


def second_connection(service, account):
    with engine.write_tx(service.db_path) as conn:
        cid = conn.execute('''INSERT INTO bank_connections(member_id,item_id,token_ref,consent_version,state)
            SELECT member_id,'generated-other',token_ref,consent_version,state FROM bank_connections WHERE id=1''').lastrowid
        conn.execute('''INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?,'another-account','Another account','CAD','chequing')''', (cid,))
    service.bind(cid, 'another-account', account_id=account, included=True,
                 ownership='shared', role='secondary', expected_revision=0)
    return cid


@pytest.mark.parametrize('persisted', [True, False])
@pytest.mark.parametrize('manual', [True, False])
def test_clock_jump_cannot_bypass_elapsed_retry_floor(banking, persisted, manual):
    service, cid, _, pages, calls = banking
    service.auto_sync_enabled = lambda: True
    clocks = [datetime(2026, 6, 12, tzinfo=UTC).timestamp(), 100.0]
    service.sync_clock = lambda: clocks[0]
    service.sync_monotonic = lambda: clocks[1]
    if not persisted:
        with engine.write_tx(service.db_path) as conn:
            conn.execute("""CREATE TRIGGER unavailable BEFORE INSERT ON bank_sync_attempts
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    pages[:] = [page(cursor=''), page()]
    schedule = SyncSchedule(3600, lambda: True)
    poller = AutoSync(service, schedule)
    if manual:
        assert service.sync(cid)['status'] == 'not_ready'
    else:
        poller.poll()
    assert bool(rows(service, 'bank_sync_attempts')) == persisted
    clocks[0] += 900
    clocks[1] += 60
    assert not service.due_sync_connections()
    assert service.overview()['connections'][0]['auto_sync']['next_attempt_at'] == '2026-06-12T00:29:00Z'
    with pytest.raises(BankingError, match='auto_sync_not_due'):
        service.sync(cid, schedule=schedule)
    clocks[0] += 839.875
    clocks[1] += 839.875
    poller.poll()
    assert calls == ['/transactions/sync']
    clocks[0] += 0.125
    clocks[1] += 0.125
    poller.poll()
    assert calls == ['/transactions/sync'] * 2
    assert len(rows(service, 'bank_windows')) == 1 and not rows(service, 'bank_sync_attempts')
    assert_staging_only(service)


def test_single_connection_schedule_uses_index_without_unixepoch(banking):
    from app.banking import schedules

    service, cid, _, _, _ = banking
    service.auto_sync_enabled = lambda: True
    assert service.sync(cid)['status'] == 'synced'
    with engine.read_conn(service.db_path) as conn:
        # Older SQLite builds have strftime, but no unixepoch function.
        conn.create_function('unixepoch', 1, None)
        statements = []
        conn.set_trace_callback(statements.append)
        plan = schedules.current(service, conn, cid)
        conn.set_trace_callback(None)
        assert plan.due_at > int(service.sync_clock())
        [query] = statements
        details = [row['detail'] for row in conn.execute('EXPLAIN QUERY PLAN ' + query)]
        assert any('SEARCH c USING INTEGER PRIMARY KEY' in line for line in details), details


def test_one_schedule_per_connection_with_independent_failure_and_cadence(banking):
    service, first, account, _, calls = banking
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]
    service.sync_monotonic = service.sync_clock
    second = second_connection(service, account)
    with engine.write_tx(service.db_path) as conn:
        conn.execute('''INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
            VALUES (?,'extra','Extra account','CAD','chequing')''', (first,))
    service.bind(first, 'extra', account_id=account, included=True,
                 ownership='shared', role='secondary', expected_revision=0)
    preference(service, first, enabled=True, interval=901)
    opted_in, legacy = [c['auto_sync'] for c in service.overview()['connections']]
    assert opted_in['enabled'] and not legacy['enabled']
    assert opted_in['blocker'] == legacy['blocker'] == 'server_off'
    assert not service.due_sync_connections()
    service.auto_sync_enabled = lambda: True
    assert service.due_sync_connections() == [first, second]

    def provider(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(503, json={'error_code': 'PRIVATE_ERROR'})
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    poller = AutoSync(service, SyncSchedule(3600, lambda: True))
    poller.poll()
    assert calls == ['/transactions/sync'] * 2
    opted_in, legacy = service.overview()['connections']
    assert len(opted_in['accounts']) == 2 and opted_in['last_staged_at'] is None
    assert opted_in['auto_sync']['outcome'] == 'failed'
    assert opted_in['auto_sync']['next_attempt_at'] == '2026-06-12T00:15:00Z'
    assert legacy['last_staged_at'] == '2026-06-12T00:00:00Z'
    assert legacy['auto_sync']['next_attempt_at'] == '2026-06-12T01:00:00Z'
    now[0] += 900
    assert service.due_sync_connections() == [first]
    poller.poll()
    assert len(calls) == 3 and not rows(service, 'bank_sync_attempts')
    assert service.overview()['connections'][0]['auto_sync']['next_attempt_at'] == '2026-06-12T00:30:01Z'
    now[0] += 900
    assert not service.due_sync_connections()
    now[0] += 1
    assert service.due_sync_connections() == [first]
    poller.poll()
    assert len(calls) == 4
    assert rows(service, 'bank_sync_schedules') == [(first, 1, 901, 1)]
    assert_staging_only(service)


def test_manual_preference_blocks_only_its_connection(banking):
    service, first, account, _, calls = banking
    service.auto_sync_enabled = lambda: True
    second = second_connection(service, account)
    preference(service, first, enabled=False)
    consent = rows(service, 'bank_consents')

    def provider(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    manual, legacy = [c['auto_sync'] for c in service.overview()['connections']]
    assert (manual['state'], manual['blocker'], manual['next_attempt_at']) == ('off', None, None)
    assert (manual['enabled'], manual['inherited'], manual['revision']) == (False, False, 1)
    assert (legacy['state'], legacy['enabled'], legacy['inherited'], legacy['revision']) == ('scheduled', True, True, 0)
    assert service.due_sync_connections() == [second]
    with pytest.raises(BankingError, match='auto_sync_ineligible'):
        service.sync(first, schedule=SyncSchedule(3600, lambda: True))
    AutoSync(service, SyncSchedule(3600, lambda: True)).poll()
    assert calls == ['/transactions/sync']
    assert [window[1] for window in rows(service, 'bank_windows')] == [second]
    assert service.sync(first)['status'] == 'synced'
    assert [window[1] for window in rows(service, 'bank_windows')] == [second, first]
    assert rows(service, 'bank_consents') == consent
    assert_staging_only(service)


def test_selected_connection_cannot_adopt_new_preference_on_next_item(banking):
    service, first, account, _, calls = banking
    service.auto_sync_enabled = lambda: True
    second = second_connection(service, account)
    preference(service, second, enabled=True)

    def provider(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            preference(service, second, enabled=False)
            preference(service, second, enabled=True)
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    poller = AutoSync(service, SyncSchedule(3600, lambda: True))
    poller.poll()
    assert calls == ['/transactions/sync']
    assert [window[1] for window in rows(service, 'bank_windows')] == [first]
    assert not rows(service, 'bank_sync_attempts')
    poller.poll()
    assert [window[1] for window in rows(service, 'bank_windows')] == [first, second]


@pytest.mark.parametrize('result', ['next_page', 'commit', 'failed', 'not_ready', 'repair'])
def test_off_then_on_invalidates_automatic_page_and_publication(banking, result):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    preference(service, cid, enabled=True)

    def provider(request):
        calls.append(request.url.path)
        preference(service, cid, enabled=False)
        preference(service, cid, enabled=True)
        if result in {'failed', 'repair'}:
            code = 'ITEM_LOGIN_REQUIRED' if result == 'repair' else 'RATE_LIMIT_EXCEEDED'
            return httpx.Response(400, json={'error_code': code})
        return httpx.Response(200, json=page(cursor='' if result == 'not_ready' else 'next', more=result == 'next_page'))

    service.transport = httpx.MockTransport(provider)
    with pytest.raises(BankingError, match='auto_sync_ineligible'):
        service.sync(cid, schedule=SyncSchedule(3600, lambda: True))
    assert calls == ['/transactions/sync']
    assert not rows(service, 'bank_windows')
    assert not rows(service, 'bank_sync_attempts')
    connection = service.overview()['connections'][0]
    assert (connection['state'], connection['generation'], connection['auto_sync']['revision']) == ('active', 0, 3)
    assert_staging_only(service)


@pytest.mark.parametrize('change', ['withdraw', 'regrant', 'generation', 'inactive', 'unnamed', 'network', 'read_only'])
def test_manual_dispatch_rechecks_final_snapshot_with_server_schedule_off(banking, monkeypatch, change):
    from app.banking import schedules, secrets
    from app.banking.service import CONSENT_VERSION

    service, cid, _, _, calls = banking
    assert not service.auto_sync_enabled()
    read, current = secrets.private_read, schedules.current
    ready = False

    def prepared(path):
        nonlocal ready
        data = read(path)
        ready = path == service.credentials_file
        return data

    def fresh_plan(*args):
        nonlocal ready
        if ready:  # After the earlier consent and connection reads, before the final plan SELECT.
            ready = False
            if change in {'withdraw', 'regrant'}:
                service.consent(1, granted=False, version=CONSENT_VERSION)
                if change == 'regrant':
                    service.consent(1, granted=True, version=CONSENT_VERSION)
            elif change == 'network':
                service.strict_local = lambda: True
            elif change == 'read_only':
                service.read_only = lambda: True
            else:
                with engine.write_tx(service.db_path) as conn:
                    conn.execute({'generation': 'UPDATE bank_connections SET generation=generation+1',
                                  'inactive': 'UPDATE household_members SET is_active=0 WHERE id=1',
                                  'unnamed': 'UPDATE household_members SET name_required=1 WHERE id=1'}[change])
        return current(*args)

    monkeypatch.setattr(secrets, 'private_read', prepared)
    monkeypatch.setattr(schedules, 'current', fresh_plan)
    with pytest.raises(BankingError):
        service.sync(cid)
    assert not calls and not rows(service, 'bank_windows') and not rows(service, 'bank_sync_attempts')


@pytest.mark.parametrize('manual', [True, False])
@pytest.mark.parametrize('result', ['failed', 'not_ready', 'repair'])
def test_unwritable_attempt_keeps_local_cooldown_until_retry_or_success(banking, monkeypatch, manual, result):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]
    service.sync_monotonic = service.sync_clock
    poller = AutoSync(service, SyncSchedule(3600, lambda: True))
    write = engine.write_tx

    @contextmanager
    def cannot_commit(path):
        with write(path) as conn:
            yield conn
            raise sqlite3.OperationalError('synthetic rollback')

    def provider(request):
        calls.append(request.url.path)
        if len(calls) > 1:
            return httpx.Response(200, json=page())
        if result == 'not_ready':
            return httpx.Response(200, json=page(cursor=''))
        return httpx.Response(400, json={'error_code': 'ITEM_LOGIN_REQUIRED' if result == 'repair' else 'UNKNOWN'})

    service.transport = httpx.MockTransport(provider)
    with monkeypatch.context() as patch:
        patch.setattr(engine, 'write_tx', cannot_commit)
        if not manual:
            poller.poll()
        elif result == 'not_ready':
            assert service.sync(cid)['status'] == 'not_ready'
        else:
            code = 'ITEM_LOGIN_REQUIRED' if result == 'repair' else 'provider_request_failed'
            with pytest.raises(BankingError, match=code):
                service.sync(cid)
    assert not rows(service, 'bank_sync_attempts') and not rows(service, 'bank_windows')
    now[0] += 60
    poller.poll()
    assert calls == ['/transactions/sync']
    status = service.overview()['connections'][0]['auto_sync']
    assert status['outcome'] == ('not_ready' if result == 'not_ready' else 'failed')
    assert status['attempt_unsaved']
    assert status['next_attempt_at'] == status['retry_at'] == '2026-06-12T00:15:00Z'
    now[0] += 839
    assert not service.due_sync_connections()
    if manual:
        assert service.sync(cid)['status'] == 'synced'
    else:
        now[0] += 1
        poller.poll()
    assert calls == ['/transactions/sync'] * 2
    status = service.overview()['connections'][0]['auto_sync']
    assert status['outcome'] is status['retry_at'] is None
    assert not status['attempt_unsaved']
    assert len(rows(service, 'bank_windows')) == 1
    assert_staging_only(service)


@pytest.mark.parametrize('new_result', ['not_ready', 'synced'])
def test_local_cooldown_is_per_connection_and_yields_to_newer_receipt(banking, monkeypatch, new_result):
    from app.banking import schedules

    service, cid, account, _, _ = banking
    service.auto_sync_enabled = lambda: True
    other = second_connection(service, account)
    service.sync_clock = lambda: datetime(2026, 6, 12, tzinfo=UTC).timestamp()
    newer = restart(service)

    def fail_write(*args):
        raise sqlite3.OperationalError('temporary database failure')

    service.transport = httpx.MockTransport(lambda req: httpx.Response(503, json={'error_code': 'UNKNOWN'}))
    with monkeypatch.context() as patch:
        patch.setattr(schedules, 'record', fail_write)
        with pytest.raises(BankingError, match='provider_request_failed'):
            service.sync(cid)
    assert service.due_sync_connections() == [other]
    assert service.overview()['connections'][0]['auto_sync']['outcome'] == 'failed'
    cursor = '' if new_result == 'not_ready' else 'newer'
    newer.transport = httpx.MockTransport(lambda req: httpx.Response(200, json=page(cursor=cursor)))
    assert newer.sync(cid)['status'] == new_result
    actual = service.overview()['connections'][0]
    assert actual['auto_sync'] == newer.overview()['connections'][0]['auto_sync']
    assert actual['auto_sync']['outcome'] == ('not_ready' if new_result == 'not_ready' else None)
    assert service.due_sync_connections() == [other]
    assert_staging_only(service)


@pytest.mark.parametrize('change', ['revision', 'clock', 'server'])
def test_due_and_revision_rechecked_after_credential_read(banking, monkeypatch, change):
    from app.banking import secrets

    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    preference(service, cid, enabled=True)
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]
    assert service.sync(cid)['status'] == 'synced'
    now[0] += 900
    assert service.due_sync_connections() == [cid]
    read = secrets.private_read

    def read_then_toggle(path):
        data = read(path)
        if path == service.credentials_file:
            if change == 'clock':
                now[0] -= 1
            elif change == 'server':
                service.auto_sync_enabled = lambda: False
            else:
                preference(service, cid, enabled=False)
                preference(service, cid, enabled=True)
        return data

    monkeypatch.setattr(secrets, 'private_read', read_then_toggle)
    with pytest.raises(BankingError, match='auto_sync_not_due' if change == 'clock' else 'auto_sync_ineligible'):
        service.sync(cid, schedule=SyncSchedule(3600, lambda: True))
    assert calls == ['/transactions/sync']
    assert len(rows(service, 'bank_windows')) == 1 and not rows(service, 'bank_sync_attempts')


@pytest.mark.parametrize('manual', [True, False])
def test_safe_retry_preserves_last_success_and_only_committed_success_clears_it(banking, manual, caplog):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    now = [datetime(2026, 6, 12, tzinfo=UTC).timestamp()]
    service.sync_clock = lambda: now[0]
    preference(service, cid, enabled=True)

    def provider(request):
        calls.append(request.url.path)
        if len(calls) == 2:
            return httpx.Response(429, json={'error_code': 'RATE_LIMIT_EXCEEDED', 'error_message': 'PRIVATE_MESSAGE'})
        return httpx.Response(200, json=page())

    service.transport = httpx.MockTransport(provider)
    assert service.sync(cid)['generation'] == 1
    staged = service.overview()['connections'][0]['last_staged_at']
    now[0] += 900
    if manual:
        with pytest.raises(BankingError, match='RATE_LIMIT_EXCEEDED'):
            service.sync(cid)
    else:
        AutoSync(service, SyncSchedule(3600, lambda: True)).poll()
    assert calls == ['/transactions/sync'] * 2
    connection = service.overview()['connections'][0]
    assert connection['last_staged_at'] == staged == '2026-06-12T00:00:00Z'
    status = connection['auto_sync']
    assert status['outcome'] == 'failed'
    assert status['attempted_at'] == '2026-06-12T00:15:00Z'
    assert not status['attempt_unsaved']
    assert status['retry_at'] == status['next_attempt_at'] == '2026-06-12T00:30:00Z'
    assert rows(service, 'bank_sync_attempts') == [(cid, 'failed', now[0], now[0] + 900)]
    for canary in ('PRIVATE_MESSAGE', 'RATE_LIMIT_EXCEEDED'):
        assert canary not in str(status) and canary not in caplog.text
    # Use the later of the new cadence and the pending retry, even after off/on.
    preference(service, cid, enabled=True, interval=7200)
    status = service.overview()['connections'][0]['auto_sync']
    assert status['retry_at'] == '2026-06-12T00:30:00Z'
    assert status['next_attempt_at'] == '2026-06-12T02:00:00Z'
    preference(service, cid, enabled=False)
    preference(service, cid, enabled=True)
    now[0] += 899
    AutoSync(service, SyncSchedule(3600, lambda: True)).poll()
    assert len(calls) == 2
    # The retry floor applies to the scheduler, not a deliberate manual retry.
    assert service.sync(cid)['generation'] == 2
    assert not rows(service, 'bank_sync_attempts')
    status = service.overview()['connections'][0]['auto_sync']
    assert status['outcome'] is status['attempted_at'] is status['retry_at'] is None
    assert status['next_attempt_at'] == '2026-06-12T00:44:59Z'
    assert_staging_only(service)


@pytest.mark.parametrize('manual', [True, False])
@pytest.mark.parametrize('winner', ['success', 'not_ready'])
def test_late_error_cannot_overwrite_a_newer_result_from_another_service(banking, manual, winner):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    newer = restart(service)

    def winning_provider(request):
        calls.append('newer')
        return httpx.Response(200, json=page(cursor='newer' if winner == 'success' else ''))

    def late_provider(request):
        calls.append('original')
        result = newer.sync(cid)
        assert result['status'] == ('synced' if winner == 'success' else 'not_ready')
        return httpx.Response(400, json={'error_code': 'ITEM_LOGIN_REQUIRED'})

    service.transport = httpx.MockTransport(late_provider)
    newer.transport = httpx.MockTransport(winning_provider)
    with pytest.raises(BankingError, match='stale_connection|stale_sync_window|auto_sync_ineligible'):
        service.sync(cid, schedule=None if manual else SyncSchedule(3600, lambda: True))
    assert calls == ['original', 'newer']
    connection = service.overview()['connections'][0]
    assert connection['state'] == 'active'
    assert connection['auto_sync']['outcome'] == (None if winner == 'success' else 'not_ready')
    assert (connection['last_staged_at'] is not None) == (winner == 'success')
    assert not service.due_sync_connections()
    assert_staging_only(service)


def test_repeated_manual_failure_in_one_second_supersedes_an_inflight_result(banking):
    service, cid, _, _, calls = banking
    service.sync_clock = lambda: datetime(2026, 6, 12, tzinfo=UTC).timestamp()
    newer = restart(service)

    def unavailable(request):
        calls.append('failed')
        return httpx.Response(503, json={'error_code': 'RATE_LIMIT_EXCEEDED'})

    def held(request):
        calls.append('held')
        with pytest.raises(BankingError, match='RATE_LIMIT_EXCEEDED'):
            newer.sync(cid)
        return httpx.Response(200, json=page(cursor=''))

    newer.transport = httpx.MockTransport(unavailable)
    with pytest.raises(BankingError, match='RATE_LIMIT_EXCEEDED'):
        newer.sync(cid)
    service.transport = httpx.MockTransport(held)
    with pytest.raises(BankingError, match='stale_sync_window'):
        service.sync(cid)
    assert calls == ['failed', 'held', 'failed']
    status = service.overview()['connections'][0]['auto_sync']
    assert status['outcome'] == 'failed' and status['retry_at'] >= '2026-06-12T00:15:00Z'
    assert status['state'] == 'blocked' and status['blocker'] == 'server_off'
    assert not rows(service, 'bank_windows')


def test_activation_rollback_only_records_a_safe_retry(banking):
    service, cid, _, pages, calls = banking
    service.auto_sync_enabled = lambda: True
    pages[:] = [page([row(), row(account_id='unknown', transaction_id='invalid-account')])]
    poller = AutoSync(service, SyncSchedule(3600, lambda: True))
    poller.poll()
    assert calls == ['/transactions/sync']
    assert not rows(service, 'bank_windows') and not rows(service, 'bank_observations')
    assert not rows(service, 'bank_subjects')
    connection = service.overview()['connections'][0]
    assert connection['generation'] == 0 and connection['last_staged_at'] is None
    assert connection['auto_sync']['outcome'] == 'failed' and not service.due_sync_connections()
    assert_staging_only(service)


@pytest.mark.parametrize('response', ['not_ready', 'repair', 'failed', 'success'])
def test_read_only_while_in_flight_never_opens_a_writer(banking, monkeypatch, response):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True

    def provider(request):
        calls.append(request.url.path)
        service.read_only = lambda: True
        if response in {'not_ready', 'success'}:
            return httpx.Response(200, json=page(cursor='' if response == 'not_ready' else 'final'))
        return httpx.Response(400, json={'error_code': 'ITEM_LOGIN_REQUIRED' if response == 'repair' else 'UNKNOWN'})

    service.transport = httpx.MockTransport(provider)
    monkeypatch.setattr(engine, 'write_tx', lambda *args: pytest.fail('read-only writer'))
    with pytest.raises(BankingError, match='read_only'):
        service.sync(cid, schedule=SyncSchedule(3600, lambda: True))
    assert calls == ['/transactions/sync']
    assert not rows(service, 'bank_sync_attempts') and not rows(service, 'bank_windows')
    assert service.overview()['connections'][0]['auto_sync']['blocker'] == 'read_only'


@pytest.mark.parametrize('statement', ['INSERT INTO bank_observations', 'INSERT INTO bank_sync_attempts'])
def test_read_only_during_publication_rolls_back_the_whole_writer(banking, monkeypatch, statement):
    service, cid, _, _, calls = banking
    service.auto_sync_enabled = lambda: True
    write_tx = engine.write_tx

    def go_read_only(sql):
        if sql.startswith(statement):
            service.read_only = lambda: True

    @contextmanager
    def observed_write(*args):
        with write_tx(*args) as conn:
            conn.set_trace_callback(go_read_only)
            yield conn

    def provider(request):
        calls.append(request.url.path)
        if statement == 'INSERT INTO bank_sync_attempts':
            return httpx.Response(400, json={'error_code': 'ITEM_LOGIN_REQUIRED'})
        return httpx.Response(200, json=page([row()]))

    service.transport = httpx.MockTransport(provider)
    monkeypatch.setattr(engine, 'write_tx', observed_write)
    with pytest.raises(BankingError, match='read_only'):
        service.sync(cid, schedule=SyncSchedule(3600, lambda: True))
    assert calls == ['/transactions/sync'] and service.read_only()
    assert not rows(service, 'bank_sync_attempts') and not rows(service, 'bank_windows')
    assert not rows(service, 'bank_observations')
    connection = service.overview()['connections'][0]
    assert (connection['state'], connection['generation']) == ('active', 0)


def test_repaired_connection_does_not_keep_requesting_repair(banking):
    service, cid, _, _, _ = banking
    service.auto_sync_enabled = lambda: True
    service.transport = httpx.MockTransport(lambda req: httpx.Response(400, json={'error_code': 'ITEM_LOGIN_REQUIRED'}))
    with pytest.raises(BankingError, match='ITEM_LOGIN_REQUIRED'):
        service.sync(cid)
    status = service.overview()['connections'][0]['auto_sync']
    assert status['state'] == 'blocked' and status['outcome'] == status['blocker'] == 'repair'
    assert status['next_attempt_at'] is status['retry_at'] is None
    assert not service.due_sync_connections()
    with engine.write_tx(service.db_path) as conn:
        conn.execute("UPDATE bank_connections SET state='active',generation=generation+1 WHERE id=?", (cid,))
    status = service.overview()['connections'][0]['auto_sync']
    assert status['state'] == 'scheduled' and status['blocker'] is status['outcome'] is None
    assert service.due_sync_connections() == [cid]
