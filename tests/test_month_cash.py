"""Generated posted-month controls. The parent supplies the household allocation."""
import json
from datetime import UTC, datetime

import pytest

from app.db import engine, repo_assertions, repo_period_statements, repo_statement_expectations, repo_statement_reviews
from app.db.repo_activity import month_bounds
from app.reconcile import adjust
from app.reporting import intake_coverage, posted
from app.reporting.month_cash import cash_report
from tests.month_case import ACCOUNT, DEC, END, FEB, JAN, banking, reader, seed
from tests.test_account_groups import _account as create_account
from tests.test_account_groups import _approve, _correct_closing_date, _pending_zero_activity_statement
from tests.test_intake_links import ingest, observation


def _inputs(conn, month):
    start, end = month_bounds(month)
    # The full two-month set supplies dated peers, not this month's totals.
    valid = {e['id']: e for e in posted.entries(conn, JAN + '-01', END[FEB], 'CAD') if not e['invalid']}
    entries = [e for e in valid.values() if start <= e['posted_on'] <= end]
    edges = repo_period_statements.active_relationships_through(conn, period_end=END[FEB])
    for e in entries:
        e['relationships'] = []
        for edge in edges:
            source, target = edge['source_transaction_id'], edge['target_transaction_id']
            if e['id'] in (source, target):
                peer = valid.get(target if e['id'] == source else source)
                facts = ('id', 'posted_on', 'account_id', 'amount_cents', 'currency', 'meaning',
                         'account_kind', 'source_changed')
                e['relationships'].append(dict(edge, peer={k: peer[k] for k in facts} if peer else None))
        e['budget_cents'] = 0
        if e['meaning'] == 'debt_payment':
            e['budget_cents'] = -e['interest_cents']
        elif e['meaning'] in {'income', 'interest', 'purchase', 'fee', 'interest_charge'} or (
            e['meaning'] in {'refund', 'reimbursement', 'reversal'} and e['semantic_status'] == 'complete'
        ):
            e['budget_cents'] = e['amount_cents']
    now = int(datetime(2026, 3, 2, tzinfo=UTC).timestamp())
    return dict(month=month, currency='CAD', accounts=repo_period_statements.accounts(conn),
                entries=entries, coverage=intake_coverage.coverage(conn, month, 'CAD', now=now))


def _read(seed, month, selected=None):
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        assert conn.execute('PRAGMA query_only').fetchone()[0] == 1
        inputs = _inputs(conn, month)
        report = cash_report(conn, selected=selected, **inputs)
        assert conn.in_transaction and conn.total_changes == 0
        return report


def _account(report, account_id):
    return next(a for a in report['accounts'] if a['account_id'] == account_id)


def _contributions(report):
    return {r['transaction_id']: r['bridge_cents'] for r in report['rows'] if r['bridge_cents']}


def test_adjacent_months_bank_gross_to_consolidated_and_household_bridge(seed):
    ids = seed.complete().transaction_ids()
    a, s = seed.accounts['A'], seed.accounts['S']
    jan, feb = _read(seed, JAN), _read(seed, FEB)
    assert jan['account_ids'] == feb['account_ids'] == [a, s]
    assert jan['opening_as_of'] == END[DEC]
    assert jan['closing_as_of'] == feb['opening_as_of'] == END[JAN]
    assert feb['closing_as_of'] == END[FEB]
    assert jan['totals'] == {
        'opening_cents': 150_000, 'gross_in_cents': 220_000, 'gross_out_cents': 28_500,
        'eliminated_in_cents': 20_000, 'eliminated_out_cents': 20_000,
        'posted_in_cents': 200_000, 'posted_out_cents': 8_500, 'movement_cents': 191_500,
        'adjustments_cents': 0, 'computed_close_cents': 341_500, 'evidenced_close_cents': 341_500,
        'residual_cents': 0,
    }
    assert feb['totals'] == {
        'opening_cents': 341_500, 'gross_in_cents': 182_200, 'gross_out_cents': 59_000,
        'eliminated_in_cents': 0, 'eliminated_out_cents': 0,
        'posted_in_cents': 182_200, 'posted_out_cents': 59_000, 'movement_cents': 123_200,
        'adjustments_cents': 0, 'computed_close_cents': 464_700, 'evidenced_close_cents': 464_700,
        'residual_cents': 0,
    }
    for key, account_id, opening, change, close, final in (
        ('A', a, 100_000, 171_500, 271_500, 394_500), ('S', s, 50_000, 20_000, 70_000, 70_200),
    ):
        first, second = _account(jan, account_id), _account(feb, account_id)
        assert first['opening_cents'] == opening and first['movement_cents'] == change
        assert first['computed_close_cents'] == first['evidenced_close_cents'] == second['opening_cents'] == close
        assert first['closing'] == second['opening']
        for proof, month in ((first['opening'], DEC), (first['closing'], JAN), (second['closing'], FEB)):
            assert proof['source_document_id'] == seed.documents[month, key]
            assert proof['asof_date'] == END[month] and proof['assertion_id'] > 0
            assert proof['review_id'] > 0 and proof['link_id'] > 0
        assert second['computed_close_cents'] == second['evidenced_close_cents'] == final
        assert first['residual_cents'] == second['residual_cents'] == 0
    assert _account(jan, a)['posted_out_cents'] == 28_500
    assert _account(jan, s)['posted_in_cents'] == 20_000
    assert {r['transaction_id']: r['eliminated_cents'] for r in jan['rows'] if r['eliminated_cents']} == {
        ids['saveOut']: -20_000, ids['saveIn']: 20_000,
    }
    assert _contributions(jan) == {ids['cardSplit']: 12_000, ids['oneOff']: 30_000}
    assert _contributions(feb) == {ids['paymentOut']: -42_000, ids['installment']: -10_000, ids['refund']: -3000}
    assert jan['bridge']['start_cents'] == 149_500
    assert feb['bridge']['start_cents'] == 178_200
    assert jan['bridge']['difference_cents'] == 42_000 and feb['bridge']['difference_cents'] == -55_000
    assert jan['bridge']['components'] == [{'reason': 'card_purchase', 'amount_cents': 42_000, 'count': 2}]
    assert {c['reason']: c['amount_cents'] for c in feb['bridge']['components']} == {
        'card_payment': -42_000, 'debt_principal': -10_000, 'card_refund': -3000,
    }
    for report in (jan, feb):
        assert len(report['rows']) == 8
        assert json.loads(json.dumps(report, allow_nan=False)) == report
        assert report['bridge']['unexplained_cents'] == 0
        assert report['bridge']['explained_cents'] == report['totals']['movement_cents']
        assert report['reconciled']
        assert 'external_ref' not in str(report) and 'Synthetic Bank:' not in str(report)
    split = next(r for r in jan['rows'] if r['transaction_id'] == ids['cardSplit'])
    assert split['bridge_split_ids'] == list(seed.split_ids)
    installment = next(r for r in feb['rows'] if r['transaction_id'] == ids['installment'])
    assert len(installment['split_ids']) == 2
    assert installment['bridge_split_ids'] == [installment['split_ids'][0]]
    assert installment['budget_cents'] == -1000 and installment['cash_cents'] == -11_000

    checking = _read(seed, JAN, (a,))
    assert checking['eligible_account_ids'] == [a, s] and checking['account_ids'] == [a]
    assert checking['totals']['movement_cents'] == 171_500
    assert checking['totals']['eliminated_in_cents'] == checking['totals']['eliminated_out_cents'] == 0
    assert checking['bridge']['start_cents'] == 149_500
    assert _contributions(checking) == _contributions(jan) | {ids['saveOut']: -20_000}
    assert checking['reconciled']
    savings = _read(seed, FEB, (s,))
    assert savings['totals']['movement_cents'] == 200
    assert savings['bridge']['start_cents'] == 178_200
    assert _contributions(savings) == {
        ids['pay2']: -180_000, ids['boundary']: 6000, ids['installment']: 1000,
        ids['refund']: -3000, ids['reimb']: -2000,
    }
    assert savings['reconciled']


def test_missing_pair_and_missing_statement_preserve_the_verified_leg(seed):
    seed.january_sources()
    seed.finish_january()
    seed.february_sources()
    ids = seed.transaction_ids()
    early = _read(seed, FEB)
    payment = next(r for r in early['rows'] if r['transaction_id'] == ids['paymentOut'])
    assert payment['missing_relationship'] and payment['counterpart_posted_on'] is None
    assert payment['cash_cents'] == payment['bridge_cents'] == -42_000
    assert not early['reconciled']
    seed.payment_arrives()
    partial = _read(seed, FEB)
    a = _account(partial, seed.accounts['A'])
    assert a['computed_close_cents'] == 400_500 and a['evidenced_close_cents'] is None
    assert a['residual_cents'] is None and partial['totals']['residual_cents'] is None
    assert partial['bridge']['start_cents'] == 184_200
    assert partial['totals']['movement_cents'] == early['totals']['movement_cents'] == 129_200
    assert not partial['reconciled'] and not a['coverage_complete']
    assert _account(partial, seed.accounts['S'])['reconciled']
    linked = next(r for r in partial['rows'] if r['transaction_id'] == ids['paymentOut'])
    assert linked['counterpart_posted_on'] == '2026-02-04' and not linked['missing_relationship']
    seed.finish_february()
    recovered = _read(seed, FEB)
    assert recovered['totals']['movement_cents'] == 123_200 and recovered['reconciled']
    assert _contributions(recovered) == _contributions(partial)
    seed.feed('paymentOut', 'paymentIn', 'boundary', cursor='replayed')
    assert _read(seed, FEB) == recovered


def test_actual_adjustment_is_not_an_inflow_or_bridge_term(seed):
    seed.january_sources()
    seed.finish_january()
    s = seed.accounts['S']
    before = _read(seed, JAN, (s,))
    assert before['reconciled']
    # The formal ledger lacks the December opening transaction. Its adjustment
    # must not hide the difference from an independently anchored cash report.
    with engine.write_tx(seed.db) as conn:
        booked = adjust.create_adjustment(conn, account_id=s, asof_date=END[JAN])
        assert booked.status == 'created' and booked.amount_cents == 50_000
    after = _read(seed, JAN, (s,))
    assert after['totals']['adjustments_cents'] == 50_000
    assert after['totals']['computed_close_cents'] == 120_000
    assert after['totals']['residual_cents'] == -50_000
    assert after['totals']['posted_in_cents'] == after['totals']['movement_cents'] == 20_000
    assert after['bridge'] == before['bridge'] and not after['reconciled']
    [row] = [r for r in after['rows'] if r['adjustment_cents']]
    assert row['transaction_id'] == booked.transaction_id and len(row['split_ids']) == 1
    assert row['adjustment_cents'] == 50_000 and row['budget_cents'] == row['cash_cents'] == 0


def test_only_current_active_signed_anchors_count_and_off_cycle_is_not_carried(seed):
    a = seed.accounts['A']
    seed.january_sources()
    seed.finish_january()
    dec = seed.documents[DEC, 'A']
    with engine.write_tx(seed.db) as conn:
        review = repo_statement_reviews.get_for_document(conn, dec)
        pending = _correct_closing_date(conn, review, '2025-12-23')
    reopened = _read(seed, JAN, (a,))
    assert reopened['accounts'][0]['opening']['reason'] == 'untrusted_assertion'
    assert reopened['totals']['opening_cents'] is None and not reopened['reconciled']
    with engine.write_tx(seed.db) as conn:
        _approve(conn, pending)
    corrected = _read(seed, JAN, (a,))
    opening = corrected['accounts'][0]['opening']
    assert opening['reason'] == 'off_cycle' and opening['asof_date'] == '2025-12-23'
    assert opening['asserted_cents'] == 100_000 and opening['source_document_id'] == dec
    assert corrected['totals']['computed_close_cents'] is corrected['totals']['residual_cents'] is None
    assert corrected['totals']['evidenced_close_cents'] == 271_500 and not corrected['reconciled']
    with engine.write_tx(seed.db) as conn:
        repo_statement_expectations.detach_document_source(conn, dec, actor='fixture', reason='Generated gap')
        repo_assertions.record_assertion(conn, account_id=a, asof_date=END[JAN], asserted_cents=-271_500,
                                         statement_period=JAN, source_document_id=seed.documents[JAN, 'A'])
    unsupported = _read(seed, JAN, (a,))
    assert unsupported['totals']['evidenced_close_cents'] is unsupported['totals']['opening_cents'] is None
    assert unsupported['accounts'][0]['closing']['reason'] == 'untrusted_assertion'
    assert unsupported['accounts'][0]['opening']['asserted_cents'] is None
    assert unsupported['totals']['movement_cents'] == 171_500


def test_cross_month_legs_keep_real_dates_and_distinct_cash_reasons(seed):
    ingest(seed.banking,
           observation('transfer', 'TRANSFER REF:TIMED100', -10_000),
           observation('sale', 'CARD PURCHASE NORTH REF:SALE900', -900, ACCOUNT['C']),
           observation('draw', 'LOAN DRAW', 40_000),
           observation('atm', 'ATM WITHDRAWAL', -5000),
           observation('invest', 'INVESTMENT TRANSFER', -7000))
    ingest(seed.banking, observation('received', 'TRANSFER REF:TIMED100', 10_000, ACCOUNT['S'], '2026-02-02'),
           observation('return', 'REVERSAL ORIGINAL:SALE900', 900, ACCOUNT['C'], '2026-02-04'), cursor='later')
    jan, feb = _read(seed, JAN), _read(seed, FEB)
    assert jan['totals']['movement_cents'] == 18_000 and feb['totals']['movement_cents'] == 10_000
    assert jan['totals']['eliminated_out_cents'] == feb['totals']['eliminated_in_cents'] == 0
    assert {r['reason']: r['bridge_cents'] for r in jan['rows']} == {
        'transfer_timing': -10_000, 'card_purchase': 900, 'debt_draw': 40_000,
        'withdrawal': -5000, 'investment_transfer': -7000,
    }
    assert {r['reason']: r['bridge_cents'] for r in feb['rows']} == {'transfer_timing': 10_000, 'card_reversal': -900}
    left = next(r for r in jan['rows'] if r['reason'] == 'transfer_timing')
    right = next(r for r in feb['rows'] if r['reason'] == 'transfer_timing')
    assert left['counterpart_posted_on'] == right['posted_on'] == '2026-02-02'
    assert right['counterpart_posted_on'] == left['posted_on'] == '2026-01-31'
    assert left['relationship_id'] == right['relationship_id'] and left['relationship_id']
    assert jan['bridge']['unexplained_cents'] == feb['bridge']['unexplained_cents'] == 0
    assert not jan['reconciled'] and not feb['reconciled']


def test_isolated_unsupported_debit_only_from_explicit_proof_and_never_twice(seed):
    seed.feed('pay1', cursor='income')
    ingest(seed.banking, observation('ambiguous', 'LOAN PAYMENT', -11_000), cursor='held')
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        [issue] = [r for r in inputs['coverage']['rows'] if r['reason'] == 'unsupported_breakdown']
        assert issue['transaction_id'] is None and not issue['included']
        assert cash_report(conn, selected=None, **inputs)['totals']['movement_cents'] == 200_000
        # Only the parent may identify the verified, isolated debit. Diagnostic
        # coverage, a second copy of the proof and later booking add no legs.
        proof = dict(issue, id=-issue['source_id'], meaning='unallocated', budget_cents=0,
                     relationships=[], splits=[], source_changed=False)
        inputs['entries'].append(proof)
        result = cash_report(conn, selected=None, **inputs)
        assert result['totals']['movement_cents'] == 189_000
        assert not result['reconciled'] and result['bridge']['unexplained_cents'] == -11_000
        assert result['bridge']['start_cents'] == 200_000 and not result['bridge']['components']
        [row] = [r for r in result['rows'] if not r['explained']]
        assert row['transaction_id'] == proof['id'] and row['source_id'] == issue['source_id']
        assert row['reason'] == 'unallocated' and not row['split_ids']
        inputs['entries'].append(dict(proof))
        assert cash_report(conn, selected=None, **inputs) == result
    ingest(seed.banking, changed=[observation('ambiguous', 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00',
                                              -11_000)], cursor='corrected')
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        assert len(inputs['entries']) == 2
        inputs['entries'].append(proof)
        resolved = cash_report(conn, selected=None, **inputs)
        assert resolved['totals']['movement_cents'] == 189_000 and len(resolved['rows']) == 2
        assert resolved['bridge']['start_cents'] == 199_000 and resolved['bridge']['unexplained_cents'] == 0
        assert resolved['bridge']['components'] == [{'reason': 'debt_principal', 'amount_cents': -10_000, 'count': 1}]


def test_disputed_and_missing_peers_cannot_certify_even_a_tied_balance(seed):
    seed.january_sources()
    seed.finish_january()
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        normal = cash_report(conn, selected=None, **inputs)
        for entry in inputs['entries']:
            entry['display_merchant'] = 'Updated display only'
            for split in entry['splits']:
                split['display_category'] = 'Updated category'
        assert cash_report(conn, selected=None, **inputs) == normal
        transfer = next(e for e in inputs['entries'] if e['meaning'] == 'internal_transfer')
        transfer['source_changed'] = True
        disputed = cash_report(conn, selected=None, **inputs)
        assert disputed['totals'] == normal['totals'] and disputed['bridge'] == normal['bridge']
        assert not disputed['reconciled']
        transfer['source_changed'] = False
        transfer['relationships'][0]['peer'] = None
        incomplete = cash_report(conn, selected=None, **inputs)
        assert incomplete['totals']['residual_cents'] == 0 and not incomplete['reconciled']
        assert incomplete['totals']['eliminated_out_cents'] == incomplete['totals']['eliminated_in_cents'] == 0
        assert all(r['missing_relationship'] for r in incomplete['rows'] if r['meaning'] == 'internal_transfer')


def test_selection_historical_scope_unknown_empty_and_foreign_exclusions(seed):
    a, s = seed.accounts['A'], seed.accounts['S']
    empty = _read(seed, JAN)
    assert not empty['reconciled'] and empty['totals']['movement_cents'] is None
    assert empty['bridge']['unexplained_cents'] is None
    assert empty['bridge']['explained_cents'] is None
    seed.january_sources()
    seed.finish_january()
    with engine.write_tx(seed.db) as conn:
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (s,))
        investment, _ = create_account(conn, 'Generated investment', kind='investment')
        wallet, _ = create_account(conn, 'Generated wallet', kind='cash')
        foreign, _ = create_account(conn, 'Generated foreign', kind='chequing', currency='USD')
    result = _read(seed, JAN)
    assert result['account_ids'] == [a, s] and not result['reconciled']
    assert result['totals']['movement_cents'] == 191_500
    assert {'account_id': foreign, 'currency': 'USD', 'reason': 'unsupported_currency'} in result['excluded_accounts']
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        for selection in ((), (a, a), (True,), (a, 999_999), (investment,), (wallet,), (foreign,), (seed.accounts['C'],)):
            with pytest.raises(ValueError):
                cash_report(conn, selected=selection, **inputs)


def test_scope_uses_actual_verified_rows_not_the_coverage_total(seed):
    seed.complete()
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, FEB)
        full = cash_report(conn, selected=None, **inputs)
        inputs['coverage']['complete'] = False
        outage = cash_report(conn, selected=None, **inputs)
        assert outage['totals'] == full['totals'] and outage['bridge'] == full['bridge']
        assert not outage['reconciled']
        inputs['entries'] = [e for e in inputs['entries'] if e['posted_on'] != '2026-02-01']
        partial = cash_report(conn, selected=None, **inputs)
        assert partial['totals']['residual_cents'] == -6000
        assert _account(partial, seed.accounts['A'])['residual_cents'] == -6000
        assert partial['totals']['movement_cents'] == 129_200 and not partial['reconciled']
    ingest(seed.banking, observation('foreign', 'POS PURCHASE NORTH', -900, day='2026-02-17',
                                     iso_currency_code='USD'), cursor='currency-gap')
    foreign = _read(seed, FEB)
    assert foreign['totals'] == full['totals'] and foreign['bridge'] == full['bridge']
    assert not foreign['reconciled'] and not foreign['coverage_complete']


def test_undetermined_flow_is_not_a_verified_unallocated_debit(seed):
    seed.feed('pay1', 'repeat1', cursor='posting')
    with engine.read_conn(seed.db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        debit = next(e for e in inputs['entries'] if e['meaning'] == 'purchase')
        debit.update(meaning='unknown', flow_kind='unknown', budget_cents=0, semantic_status='unknown')
        result = cash_report(conn, selected=None, **inputs)
        assert result['totals']['movement_cents'] == 200_000 and not result['reconciled']
        assert not _contributions(result)


@pytest.mark.parametrize('first_day', ['2026-01-01', '2026-01-15'])
def test_evidenced_zero_requires_the_actual_calendar_span(empty_db, first_day, reader):
    with engine.write_tx(empty_db) as conn:
        account, _ = create_account(conn, 'Generated zero')
        _, prior = _pending_zero_activity_statement(conn, account, END[DEC])
        _approve(conn, prior)
        _, current = _pending_zero_activity_statement(conn, account, END[JAN])
        if first_day != JAN + '-01':
            current = repo_statement_reviews.update_metadata(
                conn, current['id'], expected_revision=current['revision'], source_page=1,
                actor='fixture', reason='Generated partial period', values={'period_start_on': first_day})
        _approve(conn, current)
    with engine.read_conn(empty_db) as conn:
        conn.execute('BEGIN')
        inputs = _inputs(conn, JAN)
        full = first_day == JAN + '-01'
        assert inputs['coverage']['complete'] is full
        assert inputs['coverage']['sources'][0]['status'] == 'reconciled'
        result = cash_report(conn, selected=None, **inputs)
        assert result['totals']['opening_cents'] == result['totals']['evidenced_close_cents'] == 0
        if full:
            assert result['totals']['movement_cents'] == result['totals']['residual_cents'] == 0
            assert result['reconciled']
        else:
            assert not result['reconciled'] and not result['coverage_complete']
            assert result['totals']['movement_cents'] is None
    with reader() as client:
        data = client.get('/api/finance/month', params={'month': JAN}).json()
        assert data['figures']['income']['cents'] == (0 if full else None)
        html = client.get('/month?month=' + JAN).text
        assert ('No posted activity this month.' in html) is full
        assert ('Coverage complete' in html) is full
        for path in ('/', '/month'):
            assert f'<option value="{JAN}"' in client.get(path, params={'month': FEB}).text
