"""Generated Plaid windows retain evidence without replaying an accepted decision."""
import json
from types import SimpleNamespace

import httpx
import pytest

from app import reconcile
from app.banking.client import BankingError
from app.banking.schedules import RETRY_SECONDS
from app.banking.service import CONSENT_VERSION
from app.db import engine
from app.reconcile.posting_rules import reference_hash
from tests.test_automatic_intake import reader, transactions  # noqa: F401
from tests.test_banking_feed import banking, book, row  # noqa: F401
from tests.test_review_api import _get, _path


def page(cursor, **changes):
    return {'added': [], 'modified': [], 'removed': [], 'next_cursor': cursor, 'has_more': False, **changes}


@pytest.mark.parametrize('kind,field,value', [
    ('added', 'transaction_id', '   '),
    ('added', 'transaction_id', ' generated-txn'),
    ('added', 'transaction_id', 'generated txn'),
    ('added', 'transaction_id', 'generated\u200btxn'),
    ('modified', 'transaction_id', 'generated-txn\u00a0'),
    ('removed', 'transaction_id', 'generated-txn '),
    ('added', 'pending_transaction_id', ' prior-hold'),
    ('added', 'account_id', 'generated-account '),
])
def test_ambiguous_provider_identity_rejects_before_next_page(banking, kind, field, value):
    service, connection, _, pages, calls = banking
    sale = row(transaction_code='purchase')
    bad = {field: value} if kind == 'removed' else {**sale, field: value}
    pages[:] = [page('bad', has_more=True, **{kind: [bad]}), page('unneeded')]
    with pytest.raises(BankingError, match='^invalid_provider_transaction$'):
        service.sync(connection)
    assert calls == ['/transactions/sync']
    with engine.read_conn(service.db_path) as conn:
        assert tuple(conn.execute('SELECT cursor,generation FROM bank_connections').fetchone()) == ('', 0)
        assert not conn.execute('SELECT 1 FROM bank_observations').fetchall()
        assert not conn.execute('SELECT 1 FROM transactions').fetchall()
        [failure] = conn.execute('SELECT * FROM bank_intake_failures').fetchall()
        assert failure['reason'] == 'invalid_provider_transaction'
        assert value not in tuple(failure)
        if field == 'transaction_id':
            assert failure['subject_hash'] == ''
    pages[:] = [page('corrected', added=[sale])]
    assert service.sync(connection)['generation'] == 1
    assert calls == ['/transactions/sync'] * 2
    with engine.read_conn(service.db_path) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transactions')] == [-1234]


@pytest.mark.parametrize('kind,change', [
    ('added', {'amount': 56.78}),
    ('added', {'pending': True}),
    ('added', {'transaction_code': 'refund'}),
    ('added', {'original_description': 'PrivateRevision'}),
    ('modified', {'amount': 56.78}),
    ('removed', {}),
])
def test_conflicting_window_never_selects_the_last_delivery(banking, kind, change, caplog):
    service, connection, _, pages, calls = banking
    service.sync_clock = lambda: 1700000000
    sale = row(transaction_id='PrivateSubject', transaction_code='purchase')
    pages[0]['added'] = [sale]
    service.sync(connection)
    [accepted] = service.feed()
    assert accepted['transaction_id'] and not accepted['needs_review']
    other = {'transaction_id': 'PrivateSubject'} if kind == 'removed' else {**sale, **change}
    pages.extend([page('half', added=[sale], has_more=True),
                  page('conflict', has_more=True, **{kind: [other]}), page('unneeded')])
    with pytest.raises(BankingError, match='^invalid_provider_transaction$') as error:
        service.sync(connection)
    assert calls == ['/transactions/sync'] * 3
    assert service.feed() == [accepted]
    with engine.read_conn(service.db_path) as conn:
        assert tuple(conn.execute('SELECT cursor,generation FROM bank_connections').fetchone()) == ('cursor-one', 1)
        assert conn.execute('SELECT count(*) FROM bank_observations').fetchone()[0] == 1
        assert tuple(conn.execute('SELECT outcome,retry_at FROM bank_sync_attempts').fetchone()) == (
            'failed', 1700000000 + RETRY_SECONDS)
        [failure] = conn.execute('SELECT * FROM bank_intake_failures').fetchall()
        assert failure['generation'] == 1 and len(failure['subject_hash']) == 64
        assert 'Private' not in json.dumps(dict(failure)) + str(error.value) + caplog.text
    pages[:] = [page('recovered', added=[sale])]
    assert service.sync(connection)['generation'] == 2
    assert service.feed() == [accepted]


def test_new_sale_requires_one_version_but_keeps_exact_cross_page_replays(banking):
    service, connection, _, pages, calls = banking
    sale = row(transaction_code='purchase')
    pages[:] = [page('conflict', added=[{**sale, 'amount': 56.78}, sale])]
    with pytest.raises(BankingError, match='^invalid_provider_transaction$'):
        service.sync(connection)
    assert not service.feed()
    with engine.read_conn(service.db_path) as conn:
        assert not conn.execute('SELECT 1 FROM transactions').fetchall()
    pages.extend([page('first', added=[sale], has_more=True), page('last', added=[sale])])
    assert service.sync(connection) == {'status': 'synced', 'observations': 2, 'generation': 1}
    assert calls == ['/transactions/sync'] * 3
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM bank_observations').fetchone()[0] == 2
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transactions')] == [-1234]
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-1234]


def test_exact_replay_appends_evidence_but_keeps_accepted_observation(banking, caplog):
    service, connection, _, pages, calls = banking
    original = row(original_description='PrivateOriginal', merchant_entity_id='PrivateEntity',
                   counterparties=[{'type': 'merchant', 'name': 'PrivateParty'}],
                   transaction_code='Private_Code', payment_meta={'reference_number': 'PRIVATE123'})
    pages[0]['added'] = [original]
    subject, txn = book(service)
    [accepted] = service.feed()
    assert accepted['transaction_id'] == txn and not accepted['needs_review']
    pages.append(page('replay', added=[original]))
    receipt = service.sync(connection)
    assert receipt == {'status': 'synced', 'observations': 1, 'generation': 2}
    assert service.feed() == [accepted]
    assert calls == ['/transactions/sync', '/transactions/sync']
    public = json.dumps([receipt, accepted, service.review_plan(subject)]) + caplog.text
    assert 'private' not in public.lower()
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM bank_observations').fetchone()[0] == 2
        assert conn.execute('SELECT count(*) FROM bank_observation_private_evidence').fetchone()[0] == 2
        assert conn.execute('SELECT count(*) FROM bank_associations').fetchone()[0] == 1
        facts = conn.execute('SELECT source_code,reference_hash,consent_id FROM bank_posting_facts').fetchall()
        assert len(facts) == 2 and facts[0] == facts[1]
        digest = reference_hash('PRIVATE123')
        assert digest and digest not in public
        assert tuple(facts[0]) == ('plaid:private_code', digest, conn.execute('SELECT id FROM bank_consents').fetchone()[0])


@pytest.mark.parametrize('change', [
    {'original_description': 'Generated original'}, {'merchant_entity_id': 'entity'},
    {'counterparties': [{'type': 'merchant', 'name': 'Generated party'}]},
    {'transaction_code': 'purchase'}, {'payment_meta': {'reference_number': 'EXAMPLE001'}},
    {'pending': True}, {'pending_transaction_id': 'prior-hold'},
])
def test_replayed_a_after_b_is_a_new_revision_not_a_return_to_accepted(banking, change):
    service, connection, _, pages, _ = banking
    subject, txn = book(service)
    [accepted] = service.feed()
    for cursor, version in [('changed', row(**change)), ('restored', row())]:
        pages.append(page(cursor, added=[version]))
        service.sync(connection)
        [current] = service.feed()
        assert current['id'] == subject and current['transaction_id'] == txn and current['needs_review']
        with engine.read_conn(service.db_path) as conn:
            assert current['observation_id'] == conn.execute('SELECT max(id) FROM bank_observations').fetchone()[0]
            assert conn.execute('SELECT observation_id FROM v_bank_associations').fetchone()[0] == accepted['observation_id']


@pytest.mark.parametrize('interruption', [None, 'withdrawal', 'prior_version'])
def test_only_uninterrupted_grant_keeps_staged_sale_eligible_on_binding(banking, reader, interruption):
    service, connection, account, pages, calls = banking
    service.bind(connection, 'generated-account', account_id=account, included=False,
                 ownership='shared', role='primary', expected_revision=1)
    sale = row(transaction_code='purchase')
    pages[0]['added'] = [sale]
    service.sync(connection)
    client = reader()
    assert not transactions(client, account)
    workflow = client.get('/api/help').json()['workflows']['connections']
    overview = _path(workflow, workflow['start'])
    consent = _path(workflow, 'POST /connections/data/consent')
    snapshot = _get(client, overview)
    original = next(m['latest_consent'] for m in snapshot['members'] if m['id'] == 1)
    grant = {'member_id': 1, 'version': snapshot['consent_version'], 'granted': True}
    if interruption == 'withdrawal':
        assert client.post(consent, json=dict(grant, granted=False)).json() == {'status': 'withdrawn'}
    elif interruption == 'prior_version':
        with engine.write_tx(service.db_path) as conn:
            conn.execute("INSERT INTO bank_consents(member_id,version,granted) VALUES (1,'prior',1)")
    if interruption:
        with pytest.raises(BankingError, match='current_member_consent_required'):
            service.sync(connection)
    assert client.post(consent, json=grant).json() == {'status': 'granted'}
    current = next(m['latest_consent'] for m in _get(client, overview)['members'] if m['id'] == 1)
    service.bind(connection, 'generated-account', account_id=account, included=True,
                 ownership='shared', role='primary', expected_revision=2)
    assert calls == ['/transactions/sync']
    if interruption:
        assert current['id'] > original['id'] and current['granted']
        assert not transactions(client, account)
        pages.append(page('fresh', added=[sale]))
        service.sync(connection)
        assert calls == ['/transactions/sync'] * 2
    [posted] = transactions(client, account)
    assert posted['amount_cents'] == -1234
    if not interruption:
        assert current == original


def test_consent_kind_and_removal_are_revisions_even_when_the_amount_matches(banking):
    service, connection, _, pages, _ = banking
    _, txn = book(service)
    service.consent(1, granted=False, version=CONSENT_VERSION)
    service.consent(1, granted=True, version=CONSENT_VERSION)
    pages.extend([page('regranted', added=[row()]), page('modified', modified=[row()]),
                  page('removed', removed=[{'transaction_id': 'generated-txn'}])])
    [previous] = service.feed()
    for kind in ('added', 'modified', 'removed'):
        service.sync(connection)
        [current] = service.feed()
        assert current['kind'] == kind and current['observation_id'] != previous['observation_id']
        assert current['transaction_id'] == txn and current['needs_review']
        previous = current
    with engine.read_conn(service.db_path) as conn:
        grants = [r[0] for r in conn.execute('SELECT id FROM bank_consents WHERE granted=1 ORDER BY id')]
        assert [tuple(r) for r in conn.execute('''SELECT source_code,reference_hash,consent_id
            FROM bank_posting_facts ORDER BY observation_id''')] == [('', '', grants[0])] + [('', '', grants[1])] * 3
        assert [tuple(r) for r in conn.execute('SELECT id,amount_cents FROM transactions')] == [(txn, -1234)]


@pytest.mark.parametrize('change,reason', [
    ({'amount': '1.001'}, 'invalid_provider_transaction'),
    ({'amount': '1.00000000000000000000000000001'}, 'invalid_provider_transaction'),
    ({'amount': '1e9999999'}, 'invalid_provider_transaction'),
    ({'pending': 0}, 'invalid_provider_transaction'),
    ({'account_id': 'unregistered'}, 'unknown_provider_account_sync_accounts_first'),
])
def test_rejected_window_retains_cursor_and_safe_diagnostic_until_recovery(banking, change, reason, caplog):
    service, connection, _, pages, calls = banking
    pages[0]['added'] = []
    service.sync_clock = lambda: 1700000000
    service.sync(connection)
    bad = row(transaction_id='PrivateSubject', name='PrivateName', **change)
    pages.extend([page('half', added=[row(original_description='PrivateOriginal')], has_more=True),
                  page('invalid', modified=[bad])])
    with pytest.raises(BankingError, match=f'^{reason}$') as error:
        service.sync(connection)
    assert calls == ['/transactions/sync'] * 3
    with engine.read_conn(service.db_path) as conn:
        assert tuple(conn.execute('SELECT cursor,generation FROM bank_connections').fetchone()) == ('cursor-one', 1)
        assert not conn.execute('SELECT 1 FROM bank_observations').fetchall()
        assert not conn.execute('SELECT 1 FROM bank_posting_facts').fetchall()
        assert not conn.execute('SELECT 1 FROM bank_observation_private_evidence').fetchall()
        assert tuple(conn.execute('SELECT outcome,retry_at FROM bank_sync_attempts').fetchone()) == (
            'failed', 1700000000 + RETRY_SECONDS)
        [failure] = conn.execute('SELECT * FROM bank_intake_failures').fetchall()
        assert (failure['connection_id'], failure['generation'], failure['reason']) == (connection, 1, reason)
        assert (failure['provider_account_id'], failure['posted_on'], failure['currency']) == (
            bad['account_id'], '2026-06-12', 'CAD')
        assert len(failure['subject_hash']) == 64
        assert 'Private' not in json.dumps(dict(failure)) + str(error.value) + caplog.text
    pages.append(page('recovered', added=[row(), row(transaction_id='PrivateSubject')]))
    assert service.sync(connection)['generation'] == 2
    with engine.read_conn(service.db_path) as conn:
        assert not conn.execute('SELECT 1 FROM bank_sync_attempts').fetchall()
        assert [tuple(r) for r in conn.execute('SELECT generation FROM bank_intake_failures')] == [(1,)]
        assert conn.execute('SELECT count(*) FROM bank_posting_facts').fetchone()[0] == 2


def test_malformed_fields_do_not_become_diagnostics_or_sql_parameters(banking):
    service, connection, _, pages, _ = banking
    for invalid in [None, row(transaction_id=[], account_id='bad\nfield', iso_currency_code=['CAD'], date='bad')]:
        pages[:] = [page('invalid', added=[invalid])]
        with pytest.raises(BankingError, match='invalid_provider_transaction'):
            service.sync(connection)
    with engine.read_conn(service.db_path) as conn:
        assert [tuple(r) for r in conn.execute('''SELECT provider_account_id,posted_on,currency,subject_hash
            FROM bank_intake_failures''')] == [('', '', '', '')] * 2
        assert not conn.execute('SELECT 1 FROM bank_windows').fetchall()


def test_rejected_result_cannot_publish_under_regranted_consent(banking):
    service, connection, _, _, calls = banking

    def provider(request):
        calls.append(request.url.path)
        service.consent(1, granted=False, version=CONSENT_VERSION)
        service.consent(1, granted=True, version=CONSENT_VERSION)
        return httpx.Response(200, json=page('invalid', added=[row(amount='invalid')]))

    service.transport = httpx.MockTransport(provider)
    with pytest.raises(BankingError, match='sync_consent_changed'):
        service.sync(connection)
    assert calls == ['/transactions/sync']
    with engine.read_conn(service.db_path) as conn:
        assert not conn.execute('SELECT 1 FROM bank_sync_attempts').fetchall()
        assert not conn.execute('SELECT 1 FROM bank_intake_failures').fetchall()


def test_only_included_bind_and_committed_windows_request_local_reconciliation(monkeypatch, request):
    snapshots = []

    def observe(service, connection_id):
        with engine.read_conn(service.db_path) as conn:
            snapshots.append(tuple(conn.execute('''SELECT c.id,c.generation,b.revision,
                (SELECT count(*) FROM bank_posting_facts) FROM bank_connections c
                JOIN bank_accounts a ON a.connection_id=c.id JOIN v_bank_bindings b ON b.bank_account_id=a.id
                WHERE c.id=?''', (connection_id,)).fetchone()))

    monkeypatch.setattr(reconcile, 'intake', SimpleNamespace(after_bank=observe), raising=False)
    service, connection, account, pages, calls = request.getfixturevalue('banking')
    assert snapshots == [(connection, 0, 1, 0)]
    service.bind(connection, 'generated-account', account_id=account, included=False,
                 ownership='shared', role='primary', expected_revision=1)
    pages[:] = [page(''), page('bad', added=[row(amount='1_2.34')]), page('good', added=[row()]), page('empty')]
    assert service.sync(connection)['status'] == 'not_ready'
    with pytest.raises(BankingError, match='invalid_provider_transaction'):
        service.sync(connection)
    assert snapshots == [(connection, 0, 1, 0)]
    service.sync(connection)
    service.sync(connection)
    service.bind(connection, 'generated-account', account_id=account, included=True,
                 ownership='shared', role='primary', expected_revision=2)
    assert snapshots[1:] == [(connection, 1, 2, 1), (connection, 2, 2, 1), (connection, 2, 3, 1)]
    assert calls == ['/transactions/sync'] * 4
