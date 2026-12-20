"""Evidence changes must not clear, duplicate or hide a previously accepted effect."""
from dataclasses import replace
import sqlite3

import pytest

from app.db import engine, repo_ledger, repo_period_policy, repo_statement_expectations
from app.ingest.structured.service import confirm_import, preview_import
from app.reconcile import intake
from app.reconcile.engine import reconcile_document
from tests.test_automatic_intake import detail, reader
from tests.test_banking_feed import banking
from tests.test_intake_coverage import coverage
from tests.test_intake_links import bind_account, edges, ingest, observation
from tests.test_intake_recovery import rows
from tests.test_structured_imports import CSV_MAPPING, _csv, _metadata


pytestmark = pytest.mark.usefixtures('reader')


def statement(banking, name, cents):
    service, _, account, *_ = banking
    with engine.write_tx(service.db_path) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=account, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')
    value = ('-' if cents < 0 else '') + f'{abs(cents)//100}.{abs(cents)%100:02d}'
    raw = _csv(('2026-06-10', name, value, 'CAD', 'posted', 'generated'))
    attempt = preview_import(raw=raw, original_name='statement.csv', declared_mime='text/csv', account_id=account,
                             adapter_kind='mapped_csv', mapping=CSV_MAPPING,
                             metadata=replace(_metadata(), closing_balance_cents=10_000+cents)).imported
    assert confirm_import(attempt['id'], expected_revision=attempt['revision'])['status']=='confirmed'
    return attempt['source_document_id']


def test_charged_interest_posts_once_and_remains_distinct_from_income(banking):
    ingest(banking, observation('charged', 'INTEREST CHARGE', -53))
    assert intake.recover(banking[0])
    assert rows(banking, 'SELECT kind,amount_cents,interest_cents,principal_cents FROM movement_details') == [
        ('interest_charge', -53, 53, 0)]
    assert rows(banking, 'SELECT amount_cents FROM transaction_splits') == [(-53,)]
    assert rows(banking, 'SELECT state FROM intake_events') == [('posted',)]


@pytest.mark.parametrize('source_first', [True,False])
@pytest.mark.parametrize(('first','second','cents'), [
    ('LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00 REF:LOAN01',
     'LOAN PAYMENT PRINCIPAL 90.00 INTEREST 20.00 REF:LOAN01', -11000),
    ('REFUND ORIGINAL:FIRST1 REF:EVENT1', 'REFUND ORIGINAL:SECOND2 REF:EVENT1', 1000),
    ('TRANSFER COUNTERPART:FIRST1 REF:EVENT1', 'TRANSFER COUNTERPART:SECOND2 REF:EVENT1', -1000),
])
def test_a_reference_cannot_clear_contradictory_terms(banking, source_first, first, second, cents):
    bank = lambda: ingest(banking, observation('generated', first, cents, day='2026-06-10'))
    other = lambda: statement(banking, second, cents)
    a,b = (bank,other) if source_first else (other,bank)
    a()
    before = rows(banking, 'SELECT id,amount_cents FROM transaction_splits')
    assert before and sum(s[1] for s in before)==cents
    b()
    assert intake.recover(banking[0])
    assert rows(banking, 'SELECT id,amount_cents FROM transaction_splits') == before
    assert rows(banking, 'SELECT source FROM v_posting_sources') == [('bank' if source_first else 'statement',)]
    assert rows(banking, 'SELECT state FROM intake_events ORDER BY id') == [('posted',),('held',)]


@pytest.mark.parametrize('edit', ['date', 'amount', 'none'])
def test_original_statement_still_blocks_duplicate_after_edit(banking, reader, edit):
    name = 'POS PURCHASE NORTH'
    statement(banking, name, -1234)
    [(txn, category)] = rows(banking, 'SELECT transaction_id,category_id FROM transaction_splits')
    if edit != 'none':
        data = {'posted_on': '2026-06-20' if edit == 'date' else '2026-06-10', 'description': name}
        if edit == 'amount':
            data.update(amount='-18.50', category_id=category)
        with reader() as client:
            response = client.post(f'/txn/{txn}/edit', data=data, follow_redirects=False)
            assert response.status_code == 303
    before = rows(banking, 'SELECT id,posted_on,amount_cents FROM transactions')
    assert before == [(txn, '2026-06-20' if edit == 'date' else '2026-06-10',
                       -1850 if edit == 'amount' else -1234)]
    purchase = observation('sale', name, -1234, day='2026-06-10')
    ingest(banking, purchase)
    ingest(banking, purchase, cursor='again')
    assert intake.recover(banking[0])
    assert rows(banking, 'SELECT id,posted_on,amount_cents FROM transactions') == before
    assert rows(banking, 'SELECT transaction_id,amount_cents FROM transaction_splits') == [(txn, before[0][2])]
    assert rows(banking, 'SELECT source FROM v_posting_sources ORDER BY source') == (
        [('bank',), ('statement',)] if edit == 'none' else [('statement',)])
    if edit != 'none':
        assert rows(banking, "SELECT state,reason FROM intake_events WHERE source='bank'") == [
            ('held', 'ambiguous_overlap')]


@pytest.mark.parametrize(('flow','kind'), [('TRANSFER','savings'), ('CARD PAYMENT','credit')])
@pytest.mark.parametrize('late', [True, False])
def test_reused_pair_reference_blocks_both_months_without_retargeting(banking, reader, flow, kind, late):
    bind_account(banking, kind, 'other')
    bind_account(banking, kind, 'another')
    name = flow + ' REF:PAY0001'
    paid = observation('pay', name, -42000)
    first = observation('received', name, 42000, 'other', '2026-02-01')
    second = observation('also', name, 42000, 'another', '2026-02-02')
    if late:
        ingest(banking, paid, first)
        assert not coverage(reader, '2026-01')['rows']
        with engine.write_tx(banking[0].db_path) as conn:
            repo_period_policy.close_period(conn, '2026-01', snapshot={'generated':True}, exceptions=[],
                                            actor='test', reason='Generated snapshot', operation_key='close')
        ingest(banking, second, cursor='more')
    else:
        ingest(banking, paid, first, second)
    accepted = edges(banking)
    assert accepted == ([('transfer_pair', -42000, 42000, 'system:intake', 'active')] if late else [])
    ingest(banking, paid, first, second, cursor='again')
    assert intake.recover(banking[0])
    [jan] = coverage(reader, '2026-01')['rows']
    feb = coverage(reader, '2026-02')['rows']
    assert len(feb) == 2 and all(row['blocking'] for row in [jan, *feb])
    assert jan['reason'] == ('disputed_relationship' if late else 'missing_relationship')
    assert sorted(r['reason'] for r in feb) == [jan['reason'], 'missing_relationship']
    with reader() as client:
        for item in [jan, *feb]:
            txn = detail(client, {'id': item['transaction_id']})
            assert not txn['flow_resolution']['report_eligible']
            if item['reason'] == 'disputed_relationship':
                [pair] = txn['posting']['relationships']
                assert pair['status'] == 'disputed' and pair['recorded_status'] == 'active'
    assert rows(banking, 'SELECT COUNT(*) FROM transactions') == [(3,)]
    assert edges(banking) == accepted


def test_disputed_replacement_blocks_its_new_month_without_a_second_booking(banking, reader):
    sale = lambda date, amount: observation('moving', 'POS PURCHASE NORTH', amount, day=date)
    ingest(banking, sale('2026-05-31',-1234),
           observation('start', 'POS PURCHASE SHOP', -200, day='2026-06-01'),
           observation('end', 'POS PURCHASE SHOP', -350, day='2026-06-30'))
    assert coverage(reader)['complete']
    for cursor in ('second','third'):
        ingest(banking, changed=[sale('2026-06-12',-9900)], cursor=cursor)
        assert intake.recover(banking[0])
        previous = coverage(reader,'2026-05')
        current = coverage(reader)
        assert not previous['complete'] and not current['complete']
        [old] = [r for r in previous['rows'] if r['reason']=='source_changed']
        [new] = [r for r in current['rows'] if r['reason']=='source_changed']
        assert old['included'] and old['amount_cents']==-1234
        assert not new['included'] and new['blocking'] and new['amount_cents']==-9900
    assert rows(banking, 'SELECT COUNT(*),SUM(amount_cents) FROM transactions') == [(3,-1784)]


def test_recovered_statement_finishes_after_worker_inspected_the_interruption(banking, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(repo_ledger,'insert_split',fail)
        source = statement(banking,'POS PURCHASE NORTH',-2000)
    service = banking[0]
    reconcile_document(service.db_path,source,None)
    assert rows(banking, 'SELECT status FROM source_documents') == [('needs_review',)]
    assert intake.recover(service)
    assert rows(banking, 'SELECT match_status FROM statement_lines') == [('promoted',)]
    assert rows(banking, 'SELECT status FROM source_documents') == [('matched',)]
    assert rows(banking, 'SELECT lifecycle_state FROM account_statement_expectations') == [('reconciled',)]


@pytest.mark.parametrize('table', ['intake_events','bank_posting_facts','movement_details','statement_intake'])
def test_immutable_evidence_refuses_replace_even_without_recursive_triggers(banking, table):
    ingest(banking, observation('loan','LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00', -11000))
    statement(banking, 'POS PURCHASE NORTH', -2000)
    with engine.write_tx(banking[0].db_path) as conn:
        conn.execute('PRAGMA recursive_triggers=OFF')
        assert conn.execute(f'SELECT 1 FROM {table}').fetchone()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}')

@pytest.mark.parametrize('statement_first', [False, True])
@pytest.mark.parametrize('count', [2, 3])
@pytest.mark.parametrize('predecessors', [False, True])
def test_repeated_primary_charges_survive_one_ambiguous_statement(banking, reader, statement_first, count, predecessors):
    name = 'POS PURCHASE NORTH'
    events = [observation(f'charge-{n}', name, -4000, day='2026-06-10',
                          pending_transaction_id=f'auth-{n}' if predecessors else None) for n in range(count)]
    if statement_first:
        statement(banking, name, -4000)
    ingest(banking, *events)
    if not statement_first:
        statement(banking, name, -4000)
    for cursor in ('replay1', 'replay2'):
        ingest(banking, *reversed(events), cursor=cursor)
        assert intake.recover(banking[0])
        assert rows(banking, 'SELECT count(*), SUM(amount_cents) FROM transaction_splits') == [(count, -4000*count)]
        assert rows(banking, 'SELECT count(*) FROM bank_subjects') == [(count,)]
        # A verified number of purchases is not a verified individual match.
        assert rows(banking, 'SELECT count(*) FROM v_posting_sources') == [(count,)]
        assert not rows(banking, "SELECT 1 FROM intake_events WHERE state='linked'")
        assert any(r['reason']=='ambiguous_overlap' and not r['included'] for r in coverage(reader)['rows'])


def test_competing_replacements_cannot_prove_a_repeat(banking):
    name = 'POS PURCHASE NORTH'
    statement(banking, name, -4000)
    ingest(banking, *(observation(f'charge-{n}', name, -4000, day='2026-06-10',
                                 pending_transaction_id='shared-auth') for n in range(2)))
    assert intake.recover(banking[0])
    assert rows(banking, 'SELECT count(*), SUM(amount_cents) FROM transaction_splits') == [(1, -4000)]
    assert not rows(banking, "SELECT 1 FROM v_posting_sources WHERE source='bank'")


def test_a_peer_with_unknown_flow_is_not_proof_of_an_extra_purchase(banking):
    statement(banking, 'POS PURCHASE NORTH', -4000)
    ingest(banking, observation('one', 'MARKET', -4000, day='2026-06-10'),
           observation('two', 'POS PURCHASE NORTH', -4000, day='2026-06-10'))
    assert intake.recover(banking[0])
    assert rows(banking, 'SELECT count(*), SUM(amount_cents) FROM transaction_splits') == [(1, -4000)]
