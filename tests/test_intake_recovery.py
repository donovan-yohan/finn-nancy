"""Intake owns recovery, not a model worker, a report read, or another bank fetch."""
import asyncio
from datetime import date, timedelta

import pytest

from app.db import engine, repo_ledger, repo_statement_expectations
from app.ingest.structured.service import confirm_import
from app.reconcile import intake
from tests.test_automatic_intake import reader, transactions
from tests.test_banking_feed import banking
from tests.test_intake_links import ingest, observation
from tests.test_structured_imports import _csv, _preview_csv


def sale(key, cents=-2000, **kwargs):
    return observation(key, 'POS PURCHASE CORNER SHOP', cents, day='2026-06-10', **kwargs)


def rows(banking, query):
    with engine.read_conn(banking[0].db_path) as conn:
        return [tuple(r) for r in conn.execute(query)]


def test_partial_booking_rolls_back_and_does_not_poison_next_row(banking, reader, monkeypatch, caplog):
    service, _, account, _, calls = banking
    insert = repo_ledger.insert_split

    def interruption(conn, **kwargs):
        insert(conn, **kwargs)
        if kwargs['amount_cents'] == -2000:
            raise RuntimeError('private-canary')

    with monkeypatch.context() as patch:
        patch.setattr(repo_ledger, 'insert_split', interruption)
        ingest(banking, sale('first'), sale('second', -1000))
    assert 'private-canary' not in caplog.text
    assert rows(banking, 'SELECT amount_cents FROM transaction_splits') == [(-1000,)]
    assert [entry['amount_cents'] for entry in transactions(reader(), account)] == [-1000]
    for attr, value in (('read_only', True), ('strict_local', True), ('enabled', False)):
        with monkeypatch.context() as patch:
            patch.setattr(service, attr, lambda: value)
            intake.recover(service)
            assert len(transactions(reader(), account)) == 1
    assert intake.recover(service)
    assert intake.recover(service)
    assert sorted(t['amount_cents'] for t in transactions(reader(), account)) == [-2000, -1000]
    assert rows(banking, 'SELECT state FROM intake_events ORDER BY id') == [('retry',), ('posted',), ('posted',)]
    assert len(calls) == 1


def test_restart_after_staging_rechecks_ledger_without_refetch(banking, reader, monkeypatch):
    service, _, account, _, calls = banking
    with monkeypatch.context() as patch:
        patch.setattr(intake, 'after_bank', lambda *_: None)
        ingest(banking, sale('first'))
    assert transactions(reader(), account) == []
    assert rows(banking, 'SELECT count(*) FROM bank_posting_facts') == [(1,)]

    async def resume():
        stop = asyncio.Event()
        task = asyncio.create_task(intake.run_recovery(stop, service))
        try:
            for _ in range(100):
                await asyncio.sleep(.01)
                if task.done() or rows(banking, 'SELECT id FROM transactions'):
                    break
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
    asyncio.run(resume())
    assert len(transactions(reader(), account)) == 1
    with monkeypatch.context() as patch:
        patch.setattr(engine, 'write_tx', lambda *_: pytest.fail('Idle recovery took the writer'))
        assert intake.recover(service)
    assert len(calls) == 1


@pytest.mark.parametrize('statement_first', [False, True])
def test_bank_and_statement_same_posting_in_either_order(banking, reader, statement_first):
    service, _, account, *_ = banking

    with engine.write_tx(service.db_path) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=account, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')

    def submit_statement():
        stage = _preview_csv(_csv(('2026-06-10', 'POS PURCHASE CORNER SHOP', '-20.00', 'CAD', 'posted', 'sale')),
                             account_id=account)
        confirm_import(stage.imported['id'], expected_revision=stage.imported['revision'], actor='test:structured')

    a, b = submit_statement, lambda: ingest(banking, sale('source-row'))
    if not statement_first:
        a, b = b, a
    a()
    [original] = transactions(reader(), account)
    b()
    assert intake.recover(service)
    [booking] = transactions(reader(), account)
    assert booking['id'] == original['id']
    assert rows(banking, 'SELECT DISTINCT source FROM v_posting_sources ORDER BY source') == [('bank',), ('statement',)]
    assert rows(banking, 'SELECT COUNT(*) FROM transaction_splits') == [(1,)]
    assert rows(banking, 'SELECT state FROM intake_events ORDER BY id') == [('posted',), ('linked',)]


def test_pending_replay_and_second_replacement_cannot_duplicate_post(banking, reader):
    pending = sale('hold', pending=True)
    first = sale('settle', pending_transaction_id='hold')
    ingest(banking, pending)
    assert not transactions(reader(), banking[2])
    ingest(banking, first, cursor='second')
    ingest(banking, pending, cursor='third')
    assert len(transactions(reader(), banking[2])) == 1
    ingest(banking, sale('competing', pending_transaction_id='hold'), cursor='fourth')
    assert len(transactions(reader(), banking[2])) == 1
    assert ('competing_replacement',) in rows(banking, 'SELECT reason FROM intake_events')


def test_future_posting_cannot_change_the_ledger(banking):
    day = (date.today() + timedelta(days=2)).isoformat()
    ingest(banking, observation('scheduled', 'POS PURCHASE NEXT WEEK', -1000, day=day))
    assert not rows(banking, 'SELECT id FROM transactions')
    assert rows(banking, 'SELECT reason FROM intake_events') == [('future_date',)]


@pytest.mark.parametrize('statement_first', [False, True])
def test_different_postings_with_the_same_price_and_shop_correspond_by_reference(banking, reader, statement_first):
    service, _, account, *_ = banking
    with engine.write_tx(service.db_path) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=account, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')
    names = ['POS PURCHASE CORNER SHOP REF:EVENT-1', 'POS PURCHASE CORNER SHOP REF:EVENT-2']

    def from_statement():
        raw = _csv(*[('2026-06-10', name, '-10.00', 'CAD', 'posted', f'csv-{i}')
                     for i, name in enumerate(names)])
        stage = _preview_csv(raw, account_id=account)
        confirm_import(stage.imported['id'], expected_revision=stage.imported['revision'], actor='test:structured')

    def from_feed():
        ingest(banking, *[observation(f'feed-{i}', name, -1000, day='2026-06-10')
                          for i, name in enumerate(reversed(names))])

    first, second = (from_statement, from_feed) if statement_first else (from_feed, from_statement)
    first()
    assert len(transactions(reader(), account)) == 2
    second()
    assert intake.recover(service)
    assert rows(banking, 'SELECT COUNT(*), COUNT(DISTINCT description), COUNT(DISTINCT source) '
                         'FROM v_posting_sources GROUP BY transaction_id') == [(2, 1, 2), (2, 1, 2)]
    assert rows(banking, 'SELECT SUM(amount_cents) FROM transaction_splits') == [(-2000,)]


def test_conflicting_reference_in_later_window_cannot_create_second_charge(banking):
    name = 'POS PURCHASE CORNER SHOP REF:EVENT-1'
    ingest(banking, observation('one', name, -2000))
    ingest(banking, observation('two', name, -2050, day='2026-02-14'), cursor='next')
    assert rows(banking, 'SELECT amount_cents FROM transactions') == [(-2000,)]
    assert ('duplicate_reference',) in rows(banking, 'SELECT reason FROM intake_events')


def test_removed_replacement_does_not_release_pending_identity(banking):
    ingest(banking, sale('pending', pending=True), sale('first', pending_transaction_id='pending'))
    ingest(banking, removed=[{'transaction_id': 'first'}], cursor='removed')
    ingest(banking, sale('another', pending_transaction_id='pending'), cursor='next')
    assert rows(banking, 'SELECT amount_cents FROM transactions') == [(-2000,)]
    assert ('competing_replacement',) in rows(banking, 'SELECT reason FROM intake_events')
