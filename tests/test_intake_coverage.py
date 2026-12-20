"""Keyed, query-only coverage is diagnostic. It never fabricates missing ledger rows."""
from app.db import engine, repo_statement_expectations
from app.reconcile import intake
from tests.test_automatic_intake import detail, reader, transactions
from tests.test_banking_feed import banking, row
from tests.test_intake_links import ingest


PATH = '/api/finance/coverage'


def coverage(reader, month='2026-06'):
    response = reader().get(PATH, params={'month': month})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.headers['x-fn-caller'] == 'api'
    assert 'generated-account' not in response.text
    assert 'private-canary' not in response.text
    return response.json()


def test_coverage_is_explicit_and_keyed(banking, reader):
    client = reader()
    assert client.get(PATH).status_code == 422
    for month in ('2026-6', '0000-01', '2026-13', '2026-01-01'):
        assert client.get(PATH, params={'month':month}).status_code == 422
    assert client.get(PATH+'?month=2026-06&month=2026-05').status_code == 422
    assert 'GET '+PATH in client.get('/api/help').json()['workflows']['transactions']['operations']
    client.headers.clear()
    assert client.get(PATH, params={'month':'2026-06'}).status_code == 401


def test_source_gaps_are_not_row_defects_and_broad_purchases_are_not_failures(banking, reader):
    service, _, account, *_ = banking
    with engine.write_tx(service.db_path) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=account, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')
    rows = [row(transaction_code='purchase', transaction_id='private-canary', amount=25.00),
            row(transaction_id='authorized', pending=True), row(transaction_id='unknown', amount=10),
            row(transaction_id='usd', iso_currency_code='USD'), row(transaction_id='usd-2', iso_currency_code='USD'),
            row(transaction_id='sign', transaction_code='purchase', amount=-15)]
    ingest(banking, *rows)
    ingest(banking, *rows, cursor='second')
    june = coverage(reader)
    assert (june['start_on'], june['end_on']) == ('2026-06-01', '2026-06-30')
    assert {s['reason'] for s in june['sources']} == {'missing_statement', 'observed_range_short'}
    assert len(june['rows']) == 6 and not june['complete']
    by_reason = {d['reason']: d for d in june['groups']}
    assert set(by_reason) == {'pending', 'unknown_flow', 'currency_review', 'sign_conflict', 'broad_purchase'}
    foreign = by_reason['currency_review']
    assert (foreign['count'], foreign['currency'], foreign['amount_cents']) == (2, 'USD', -2468)
    broad = by_reason['broad_purchase']
    assert broad['included'] and not broad['blocking'] and broad['amount_cents'] == -2500
    assert not any(r['included'] for r in june['rows'] if r['reason'] != 'broad_purchase')
    assert not coverage(reader, '2026-05')['rows']
    [sale] = transactions(reader(), account)
    posting = detail(reader(), sale)['posting']
    assert posting['sources'][0]['source'] == 'bank'
    assert posting['sources'][0]['is_current']
    [event] = posting['history']
    assert event['state'] == 'posted' and event['actor'] == 'system:intake'
    assert event['created_at'] and event['reason'] == 'source_code'
    assert 'private-canary' not in str(posting)
    ingest(banking, removed=[{'transaction_id':'private-canary'}], cursor='third')
    after = coverage(reader)
    assert len([r for r in after['rows'] if r['reason']=='source_changed']) == 1
    assert len(transactions(reader(), account)) == 1
    assert not detail(reader(), sale)['posting']['sources'][0]['is_current']


def test_coverage_reads_never_perform_recovery(banking, reader, monkeypatch):
    service, _, account, *_ = banking
    with monkeypatch.context() as patch:
        patch.setattr(intake, 'after_bank', lambda *_: None)
        ingest(banking, row(transaction_code='purchase'))
    for _ in range(2):
        [interrupted] = coverage(reader)['rows']
        assert (interrupted['reason'], interrupted['state']) == ('awaiting_posting', 'retry')
        assert not transactions(reader(), account)
    assert intake.recover(service)
    [broad] = coverage(reader)['rows']
    assert broad['reason'] == 'broad_purchase'
    [entry] = transactions(reader(), account)
    assert entry['id'] == broad['transaction_id']


def test_unmatched_credit_is_not_income_and_pairing_is_readable(banking, reader):
    ingest(banking, row(transaction_id='refund', amount=-10, name='REFUND ORIGINAL:BUYONE'))
    [issue] = coverage(reader)['rows']
    assert issue['reason'] == 'missing_relationship' and not issue['included']
    ingest(banking, row(name='POS PURCHASE BOX REF:BUYONE', amount=20), cursor='pair')
    [remaining] = coverage(reader)['rows']
    assert remaining['reason'] == 'broad_purchase'
    [edge] = detail(reader(), {'id': issue['transaction_id']})['posting']['relationships']
    assert edge['target_transaction_id'] == remaining['transaction_id']
    assert edge['relationship_kind'] == 'refund_of' and edge['status'] == 'active'
