"""Cash-only bank evidence through real intake and keyed month reads."""
from contextlib import closing

import pytest

from app.db import engine
from app.reconcile import intake
from tests.month_case import FEB, JAN, banking, reader
from tests.test_banking_schedules import second_connection
from tests.test_intake_integrity import statement
from tests.test_intake_links import ingest, observation
from tests.test_month_household import report


@pytest.mark.parametrize('hold', [None, 'account_out_of_scope', 'access_interrupted', 'closed_period'])
def test_historical_debit_survives_intake_holds(banking, reader, hold):
    ingest(banking, observation('loan', 'LOAN PAYMENT', -11_000, day='2026-01-10'))
    with closing(reader()) as client:
        before = report(client, JAN, metric='unallocated')
        [debit] = before['rows']
        assert debit['account_id'] == banking[2] and debit['amount_cents'] == -11_000
        with engine.write_tx(banking[0].db_path) as conn:
            if hold == 'access_interrupted':
                conn.execute("UPDATE bank_connections SET state='needs_repair' WHERE id=?", (banking[1],))
            elif hold == 'closed_period':
                conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (JAN,))
            else:
                conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (banking[2],))
        if hold:
            assert intake.recover(banking[0])
            assert intake.recover(banking[0])
        after = report(client, JAN, metric='cash_change')
        [issue] = after['coverage']['rows']
        assert issue['reason'] == (hold or 'unsupported_breakdown') and issue['blocking']
        assert after['cash_accounts'] == [banking[2]]
        assert after['figures']['cash_change']['cents'] == -11_000
        assert after['cash']['bridge']['unexplained_cents'] == -11_000
        assert after['figures']['net_spending']['cents'] is None
        scoped = report(client, JAN, metric='unallocated', cash_account=banking[2])
        assert scoped['rows'] == [debit]
        html = client.get('/month', params={'month': JAN}).text
        reason = (hold or 'unsupported_breakdown').replace('_', ' ').capitalize()
        assert f'{reason} · 1 row · Not counted as income or spending · -$110.00 CAD known' in html
        cash = html.split('data-figure="cash_change"', 1)[1].split('</a>', 1)[0]
        assert 'Cash change' in cash and '-$110.00' in cash


def test_interrupted_recheck_preserves_only_verified_cash(banking, reader, monkeypatch):
    def interrupt(*_):
        raise RuntimeError('validation interrupted')

    ingest(banking, observation('loan', 'LOAN PAYMENT', -11_000))
    with closing(reader()) as client:
        [debit] = report(client, JAN, metric='unallocated')['rows']
        with monkeypatch.context() as fault:
            fault.setattr(intake.sources, 'validate', interrupt)
            assert not intake.recover(banking[0])
            assert not intake.recover(banking[0])
        retry = report(client, JAN, metric='unallocated')
        [issue] = retry['coverage']['rows']
        assert issue['state'] == 'retry' and issue['reason'] == 'posting_interrupted'
        assert issue['blocking'] and not issue['included']
        assert client.get('/api/finance/coverage', params={'month': JAN}).json()['rows'] == [issue]
        assert retry['figures']['cash_change']['cents'] == -11_000
        assert retry['cash']['bridge']['unexplained_cents'] == -11_000
        assert retry['figures']['net_spending']['cents'] is None
        assert retry['rows'] == [debit]

        assert intake.recover(banking[0])
        recovered = report(client, JAN, metric='unallocated')
        [current] = recovered['rows']
        assert current['sources'] == debit['sources']
        assert recovered['figures']['cash_change']['cents'] == -11_000
        assert recovered['coverage']['rows'][0]['reason'] == 'unsupported_breakdown'

        with monkeypatch.context() as fault:
            fault.setattr(intake.sources, 'validate', interrupt)
            changed = observation('loan', 'LOAN PAYMENT', -12_000)
            ingest(banking, changed=[changed], cursor='changed')
        replacement = report(client, JAN, metric='unallocated')
        [pending] = replacement['coverage']['rows']
        assert pending['state'] == 'retry' and pending['revision'] != issue['revision']
        assert not replacement['rows'] and replacement['figures']['cash_change']['cents'] is None
        assert replacement['figures']['net_spending']['cents'] is None


def test_coverage_keeps_the_verified_installment_not_its_replacement(banking, reader):
    payment = observation('loan', 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00', -11_000)
    ingest(banking, payment)
    changed = observation('loan', 'LOAN PAYMENT', -12_000, day='2026-02-01')
    ingest(banking, changed=[changed], cursor='changed')
    with closing(reader()) as client:
        january = report(client, JAN, metric='net_spending')
        [interest] = january['rows']
        [accepted] = january['coverage']['rows']
        assert accepted['transaction_id'] == interest['id'] and interest['contribution_cents'] == 1_000
        assert january['figures']['cash_change']['cents'] == accepted['amount_cents'] == -11_000
        assert accepted['reason'] == 'source_changed' and accepted['blocking'] and accepted['included']
        assert client.get('/api/finance/coverage', params={'month': JAN}).json()['rows'] == [accepted]
        html = client.get('/month', params={'month': JAN}).text
        assert 'Source changed · 1 row · Counts as household activity · -$110.00 CAD known' in html

        february = report(client, FEB)
        [replacement] = february['coverage']['rows']
        assert replacement['reason'] == 'source_changed' and replacement['amount_cents'] == -12_000
        assert replacement['blocking'] and not replacement['included'] and not february['rows']
        html = client.get('/month', params={'month': FEB}).text
        assert 'Source changed · 1 row · Not counted as income or spending · -$120.00 CAD known' in html


def test_inactive_account_cannot_reuse_proof_from_a_prior_observation(banking, reader):
    ingest(banking, observation('loan', 'LOAN PAYMENT', -11_000, day='2026-01-10'))
    with closing(reader()) as client:
        [original] = report(client, JAN, metric='unallocated')['rows']
        with engine.write_tx(banking[0].db_path) as conn:
            conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (banking[2],))
        update = observation('loan', 'LOAN PAYMENT', -12_000, day='2026-01-10')
        ingest(banking, changed=[update], cursor='change')
        assert intake.recover(banking[0])
        after = report(client, JAN, metric='unallocated')
        [issue] = after['coverage']['rows']
        assert issue['reason'] == 'account_out_of_scope' and issue['amount_cents'] == -12_000
        assert issue['revision'] != original['sources'][0]['revision']
        assert not after['rows'] and not after['cash_accounts']
        assert after['figures']['net_spending']['cents'] is None


@pytest.mark.parametrize('sale_day', ['2026-01-15', '2026-01-10'])
def test_distinct_purchase_cannot_replace_or_hide_a_loan(banking, reader, sale_day):
    loan = observation('loan', 'LOAN PAYMENT', -11_000, day='2026-01-10')
    sale = observation('sale', 'POS PURCHASE GENERATED BOOKS REF:BOOK0060', -11_000, day=sale_day)
    ingest(banking, loan, cursor='loan')
    with reader() as client:
        [proof] = report(client, JAN, metric='unallocated')['rows']
        ingest(banking, sale, cursor='purchase')
        before = report(client, JAN, metric='cash_change')
        assert before['figures']['cash_change']['cents'] == -22_000
        assert before['figures']['net_spending']['cents'] == 11_000
        assert before['cash']['bridge']['unexplained_cents'] == -11_000
        assert sorted(r['meaning'] for r in before['rows']) == ['purchase', 'unallocated']
        [held] = report(client, JAN, metric='bridge_unexplained')['rows']
        assert held['sources'] == proof['sources'] and not held['splits']

        fixed = {**loan, 'name': 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00'}
        for cursor in ('allocated', 'replay'):
            ingest(banking, changed=[fixed], cursor=cursor)
            after = report(client, JAN, metric='cash_change')
            assert after['figures']['cash_change']['cents'] == -22_000
            assert after['figures']['net_spending']['cents'] == 12_000
            assert after['figures']['unallocated']['count'] == 0
            assert after['cash']['bridge']['unexplained_cents'] == 0
            assert sorted(r['meaning'] for r in after['rows']) == ['debt_payment', 'purchase']
            [payment] = [r for r in after['rows'] if r['meaning'] == 'debt_payment']
            assert payment['sources'][0]['source_id'] == proof['source_id']
            assert [s['amount_cents'] for s in payment['splits']] == [-10_000, -1_000]


def test_equal_unallocated_debits_keep_their_own_sources_through_replay(banking, reader):
    first, second = [observation(key, 'LOAN PAYMENT', -11_000) for key in ('a', 'b')]
    ingest(banking, first, second)
    with reader() as client:
        both = report(client, JAN, metric='unallocated')
        assert both['figures']['cash_change']['cents'] == -22_000
        assert both['cash']['bridge']['unexplained_cents'] == -22_000
        assert both['figures']['net_spending']['cents'] is None
        assert len(both['rows']) == 2
        ids = {r['source_id'] for r in both['rows']}
        assert len(ids) == 2
        ingest(banking, second, first, cursor='repeated')
        assert report(client, JAN, metric='unallocated')['rows'] == both['rows']

        fixed = {**second, 'name': 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00'}
        ingest(banking, changed=[fixed], cursor='allocated')
        partial = report(client, JAN, metric='cash_change')
        assert partial['figures']['cash_change']['cents'] == -22_000
        assert partial['cash']['bridge']['unexplained_cents'] == -11_000
        assert sorted(r['meaning'] for r in partial['rows']) == ['debt_payment', 'unallocated']
        assert {r['sources'][0]['source_id'] for r in partial['rows']} == ids


@pytest.mark.parametrize(('name', 'identity'), [
    ('LOAN PAYMENT REF:BOOK0060', {}),
    ('LOAN PAYMENT', {'payment_meta': {'reference_number': 'book0060'}}),
    ('LOAN PAYMENT', {'pending_transaction_id': 'shared-auth'}),
    ('LOAN PAYMENT', {'pending_transaction_id': 'sale'}),
])
def test_shared_identity_with_a_booked_posting_is_not_a_second_debit(banking, reader, name, identity):
    sale = observation('sale', 'POS PURCHASE GENERATED BOOKS REF:BOOK0060', -11_000,
                       pending_transaction_id='shared-auth')
    ingest(banking, sale)
    ingest(banking, observation('other', name, -11_000, **identity), cursor='competing')
    with reader() as client:
        result = report(client, JAN, metric='cash_change')
        assert result['figures']['unallocated']['count'] == 0
        assert result['figures']['cash_change']['cents'] == -11_000
        assert [r['meaning'] for r in result['rows']] == ['purchase']
        assert not result['coverage']['complete']


def test_shared_reference_is_not_proof_of_two_unallocated_debits(banking, reader):
    first = observation('first', 'LOAN PAYMENT REF:LOAN0001', -11_000)
    second = observation('second', 'LOAN PAYMENT', -11_000, payment_meta={'reference_number': 'LOAN0001'})
    ingest(banking, first, second)
    with reader() as client:
        unclear = report(client, JAN, metric='unallocated')
        assert not unclear['rows'] and unclear['figures']['cash_change']['cents'] is None
        assert len(unclear['coverage']['rows']) == 2
        changed = {**second, 'payment_meta': {'reference_number': 'LOAN0002'}}
        ingest(banking, changed=[changed], cursor='distinct')
        assert report(client, JAN)['figures']['cash_change']['cents'] == -22_000


def test_superseded_purchase_cannot_establish_a_distinct_current_posting(banking, reader):
    sale = observation('sale', 'POS PURCHASE GENERATED BOOKS', -11_000)
    ingest(banking, sale)
    ingest(banking, changed=[{**sale, 'name': 'LOAN PAYMENT'}], cursor='changed')
    ingest(banking, observation('loan', 'LOAN PAYMENT', -11_000), cursor='competing')
    with reader() as client:
        data = report(client, JAN, metric='cash_change')
        [prior] = data['rows']
        assert prior['meaning'] == 'purchase' and prior['source_changed']
        assert data['figures']['cash_change']['cents'] == -11_000
        assert data['figures']['unallocated']['count'] == 0
        assert {r['reason'] for r in data['coverage']['rows']} == {'unsupported_breakdown', 'source_changed'}
        html = client.get('/month', params={'month': JAN}).text
        assert 'Source changed · 1 row · Counts as household activity' in html
        assert 'Unsupported breakdown · 1 row · Not counted as income or spending' in html


def test_secondary_confirmation_of_a_statement_is_not_primary_identity(banking, reader):
    service, _, account, pages, calls = banking
    other = second_connection(service, account)
    name = 'POS PURCHASE GENERATED BOOKS'
    statement(banking, name, -11_000)
    ingest((service, other, account, pages, calls),
           observation('sale', name, -11_000, 'another-account', '2026-06-10'))
    ingest(banking, observation('loan', 'LOAN PAYMENT', -11_000, day='2026-06-15'))
    with reader() as client:
        data = report(client, '2026-06', metric='cash_change')
        [purchase] = data['rows']
        assert {p['source'] for p in purchase['sources']} == {'bank', 'statement'}
        assert data['figures']['cash_change']['cents'] == -11_000
        assert data['figures']['unallocated']['count'] == 0


@pytest.mark.parametrize('corroborated', [False, True])
def test_only_a_statement_linked_to_the_distinct_purchase_can_be_set_aside(banking, reader, corroborated):
    sale = 'POS PURCHASE GENERATED BOOKS'
    ingest(banking, observation('sale', sale, -11_000, day='2026-06-10'),
           observation('loan', 'LOAN PAYMENT', -11_000, day='2026-06-10'))
    statement(banking, sale if corroborated else 'LOAN PAYMENT', -11_000)
    with reader() as client:
        data = report(client, '2026-06')
        [purchase] = data['rows']
        assert len(purchase['sources']) == (2 if corroborated else 1)
        assert data['figures']['cash_change']['cents'] == (-22_000 if corroborated else -11_000)
        assert data['figures']['unallocated']['count'] == (1 if corroborated else 0)
