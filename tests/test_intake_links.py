"""Explicit posting references can settle across sources and months without reviews."""
import pytest

from app.accounting.flows import revoke_relationship
from app.db import engine, repo_period_policy
from app.reconcile import intake
from tests.test_banking_feed import banking, row


def bind_account(banking, kind, name):
    service, connection, *_ = banking
    with engine.write_tx(service.db_path) as conn:
        account = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES (?,?,'CAD')",
                               (name, kind)).lastrowid
        conn.execute("""INSERT INTO bank_accounts(connection_id,provider_account_id,name,currency,kind)
                        VALUES (?,?,?,'CAD',?)""", (connection, name, name, kind))
    service.bind(connection, name, account_id=account, included=True, ownership='shared', role='primary',
                 expected_revision=0)
    return account


def observation(identifier, name, signed_cents, account='generated-account', day='2026-01-31', **kwargs):
    return row(transaction_id=identifier, account_id=account, name=name, merchant_name='',
               amount=-signed_cents / 100, date=day, **kwargs)


def ingest(banking, *rows, removed=(), changed=(), cursor='test'):
    service, connection, _, pages, _ = banking
    pages[:] = [{'added': list(rows), 'modified': list(changed), 'removed': list(removed),
                 'next_cursor': cursor, 'has_more': False}]
    return service.sync(connection)


def edges(banking):
    with engine.read_conn(banking[0].db_path) as conn:
        return [tuple(r) for r in conn.execute("""SELECT r.relationship_kind,s.amount_cents,t.amount_cents,
            r.created_by,r.status FROM transaction_relationships r JOIN transactions s ON s.id=r.source_transaction_id
            JOIN transactions t ON t.id=r.target_transaction_id ORDER BY r.id""")]


@pytest.mark.parametrize(('flow', 'account'), [('CARD PAYMENT','credit'), ('TRANSFER','savings')])
@pytest.mark.parametrize('reverse_order', [False, True])
def test_either_order_and_replay_preserve_one_owned_pair(banking, flow, account, reverse_order):
    bind_account(banking, account, 'other')
    first = observation('pay', flow + ' REF:PAY0001', -42000)
    second = observation('receive', flow + ' REF:PAY0001', 42000, 'other', '2026-02-01')
    if reverse_order:
        first, second = second, first
    ingest(banking, first)
    assert not edges(banking)
    with engine.read_conn(banking[0].db_path) as conn:
        assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == 1
    ingest(banking, second, cursor='two')
    assert intake.recover(banking[0])
    assert edges(banking) == [('transfer_pair', -42000, 42000, 'system:intake', 'active')]
    with engine.write_tx(banking[0].db_path) as conn:
        edge = conn.execute('SELECT id FROM transaction_relationships').fetchone()[0]
        revoke_relationship(conn, edge, actor='test', reason='Incorrect reference')
    ingest(banking, first, second, cursor='three')
    assert edges(banking) == [('transfer_pair', -42000, 42000, 'system:intake', 'revoked')]


@pytest.mark.parametrize(('kind','relation','value'), [
    ('REFUND','refund_of',3000), ('REIMBURSEMENT','reimbursement_for',2000),
    ('REVERSAL','reversal_of',30000)])
def test_original_arrives_late_once(banking, kind, relation, value):
    bind_account(banking, 'credit', 'card')
    source = 'generated-account' if kind == 'REIMBURSEMENT' else 'card'
    ingest(banking, observation('credit',kind + ' ORIGINAL:JANSALE',value,source,'2026-02-04'))
    assert not edges(banking)
    ingest(banking, observation('purchase','POS PURCHASE NORTH REF:JANSALE',-30000,'card'), cursor='late')
    assert intake.recover(banking[0])
    assert edges(banking) == [(relation,value,-30000,'system:intake','active')]


def test_ambiguous_pair_invalid_offset_and_unrelated_payment_stay_separate(banking):
    bind_account(banking, 'savings', 'other')
    bind_account(banking, 'savings', 'another')
    ingest(banking, observation('one','TRANSFER REF:TR00123',-20000),
           observation('two','TRANSFER REF:TR00123',20000,'other'),
           observation('three','TRANSFER REF:TR00123',20000,'another'),
           observation('four','POS PURCHASE NORTH REF:JANSALE',-30000),
           observation('five','REFUND ORIGINAL:JANSALE',30001),
           observation('six','REIMBURSEMENT ORIGINAL:ABSENT',1000))
    assert not edges(banking)
    with engine.read_conn(banking[0].db_path) as conn:
        assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == 6


def test_proven_interest_and_principal_do_not_turn_into_one_purchase(banking):
    ingest(banking, observation('loan', 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00', -11000),
           observation('ambiguous', 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00', -12000))
    with engine.read_conn(banking[0].db_path) as conn:
        assert [tuple(r) for r in conn.execute('SELECT amount_cents,memo FROM transaction_splits ORDER BY id')] == [
            (-10000, 'Principal'), (-1000, 'Interest charged')]
        assert tuple(conn.execute('SELECT kind,principal_cents,interest_cents FROM movement_details').fetchone()) == (
            'debt_payment',10000,1000)


def test_later_refund_never_mutates_closed_original(banking):
    service = banking[0]
    ingest(banking, observation('purchase','POS PURCHASE NORTH REF:JANSALE', -30000))
    with engine.write_tx(service.db_path) as conn:
        repo_period_policy.close_period(conn,'2026-01',snapshot={'generated':True},exceptions=[],
                                        actor='test',reason='Generated snapshot',operation_key='close')
    ingest(banking, observation('refund','REFUND ORIGINAL:JANSALE',3000,day='2026-02-05'),cursor='next')
    assert not edges(banking)
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == 2
    assert intake.recover(service)
    assert not edges(banking)
    with engine.write_tx(service.db_path) as conn:
        repo_period_policy.reopen_period(conn,'2026-01',actor='test',reason='Generated correction',
                                         operation_key='reopen')
    assert intake.recover(service)
    assert intake.recover(service)
    assert edges(banking) == [('refund_of',3000,-30000,'system:intake','active')]
