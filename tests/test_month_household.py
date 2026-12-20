"""Monthly household report through source intake, not fabricated ledger rows."""
import pytest

from app.banking.client import BankingError
from app.db import engine
from tests.month_case import FEB, JAN, LINES, banking, reader, seed
from tests.test_intake_links import ingest, observation


def test_distinct_postings_on_both_sides_of_month_boundary(seed):
    ids = seed.complete().transaction_ids()
    assert set(ids) == set(LINES) and len(set(ids.values())) == 16
    with engine.read_conn(seed.db) as conn:
        actual = dict(conn.execute('SELECT id,amount_cents FROM transactions'))
        assert actual == {ids[key]: line.cents for key, line in LINES.items()}
        assert conn.execute('SELECT COUNT(*) FROM transaction_splits').fetchone()[0] == 18
        assert conn.execute('SELECT COUNT(*) FROM transaction_relationships').fetchone()[0] == 4


REPORT = '/api/finance/month'


def report(client, month, **params):
    response = client.get(REPORT, params={'month': month, **params})
    assert response.status_code == 200, response.text[:240]
    assert 'no-store' in response.headers['cache-control']
    assert response.headers['x-fn-caller'] == 'api'
    return response.json()


def test_verified_totals_follow_the_posting_not_capture_or_payment(seed, reader):
    with reader() as client:
        empty = report(client, JAN)
        assert not empty['coverage']['complete'] and not empty['rows']
        assert empty['figures']['net_spending']['cents'] is None
        seed.january_sources()
        early = report(client, JAN, metric='net_spending')
        assert early['figures']['net_spending']['cents'] == 50_500
        assert not early['coverage']['complete']
        assert sum(r['contribution_cents'] for r in early['rows']) == 50_500
        seed.finish_january()
        seed.february_sources()
        seed.payment_arrives()
        partial = report(client, FEB)
        assert not partial['coverage']['complete']
        summary = client.get('/month?month=2026-02').text.split('class="month-gap"', 1)[1].split('</p>', 1)[0]
        assert 'February statement missing' in summary and 'bank activity seen through Feb 18' in summary
        assert partial['figures']['net_spending']['cents'] == -4000
        seed.finish_february()
        for month, expected in [
            (JAN, (200_000, 0, 50_000, 500, 0, 0, 0, 0, 50_500, 149_500)),
            (FEB, (180_200, 200, 6_000, 0, 1_000, 3_000, 2_000, 0, 2_000, 178_200)),
        ]:
            result = report(client, month)
            assert result['currency'] == 'CAD' and result['coverage']['complete']
            assert result['start_on'] == month + '-01'
            assert result['end_on'] == month + ('-31' if month == JAN else '-28')
            assert result['last_verified_at']
            keys = ('income', 'interest_earned', 'purchases', 'fees', 'interest_charged',
                    'refunds', 'reimbursements', 'reversals', 'net_spending', 'difference')
            assert tuple(result['figures'][k]['cents'] for k in keys) == expected
            symbols = {key for key, line in LINES.items() if line.date.startswith(month)}
            assert {r['id'] for r in result['rows']} == {seed.transaction_ids()[k] for k in symbols}
            assert len(result['rows']) == len(symbols)


def test_exact_contributions_and_source_bytes_across_pages(seed, reader):
    ids = seed.complete().transaction_ids()
    with reader() as client:
        rows = []
        page = report(client, JAN, metric='purchases', limit=2)
        assert page['next_page'] == 2 and page['total'] == 4
        rows.extend(page['rows'])
        tail = report(client, JAN, metric='purchases', page=2, limit=2, revision=page['revision'])
        assert tail['revision'] == page['revision'] and tail['next_page'] is None
        rows.extend(tail['rows'])
        assert {r['id']: r['contribution_cents'] for r in rows} == {
            ids['repeat1']: 4000, ids['repeat2']: 4000, ids['oneOff']: 30000, ids['cardSplit']: 12000}
        mixed = next(r for r in rows if r['id'] == seed.card_txn)
        assert {p['split_id']:p['cents'] for p in mixed['parts']} == dict(zip(seed.split_ids, (8000, 4000)))
        assert mixed['card']['role'] == 'supplementary' and mixed['card']['last4'] == '0123'
        assert mixed['account_id'] == seed.accounts['C'] and len(mixed['sources']) == 2
        assert {d['id'] for d in mixed['originals']} == {seed.receipt, seed.documents[JAN, 'C']}
        for doc in mixed['originals']:
            assert client.get(doc['original_href']).content == seed.originals[doc['id']]
        for item in page['figures'].values():
            if item['count'] and item['cents'] is not None:
                detail = report(client, JAN, metric=item['key'], revision=page['revision'])
                assert sum(r['contribution_cents'] for r in detail['rows']) == item['cents'], item
        net = report(client, FEB, metric='net_spending')['rows']
        assert {r['id']: r['contribution_cents'] for r in net} == {
            ids['boundary']: 6000, ids['refund']: -3000, ids['reimb']: -2000, ids['installment']: 1000}
        assert sum(r['contribution_cents'] for r in net) == 2000
        reimb = next(r for r in net if r['id'] == ids['reimb'])
        assert reimb['relationships'][0]['peer']['id'] == ids['cardSplit']
        assert sorted(p['cents'] for p in reimb['parts']) == [-1333, -667]


def test_changed_report_does_not_mix_pages(seed, reader):
    seed.january_sources()
    with reader() as client:
        revision = report(client, JAN, limit=2)['revision']
        seed.finish_january()
        again = client.get(REPORT, params={'month': JAN, 'page': 2, 'limit': 2, 'revision': revision})
        assert again.status_code == 409
        assert report(client, JAN)['revision'] != revision
        for query in ('month=2026-13', 'month=2026-01&month=2026-02', 'metric=bogus', 'limit=0',
                      'limit=201', 'page=2', 'offset=0', f"cash_account={seed.accounts['C']}"):
            assert client.get(f'{REPORT}?{query}').status_code == 422, query
        client.headers.pop('authorization')
        assert client.get(REPORT).status_code == 401


def test_reimbursement_rejects_stale_split_details_even_when_totals_match(seed, reader, monkeypatch):
    from app.api import finance
    from tests.test_automatic_intake import detail

    # The two-cent offset allocates one cent to each of January's two splits.
    monkeypatch.setitem(LINES, 'reimb', LINES['reimb']._replace(cents=2))
    seed.january_sources()
    seed.finish_january()
    seed.feed('reimb', cursor='reimbursement')
    with reader() as client:
        before = report(client, FEB, metric='reimbursements')
        [row] = before['rows']
        first, second = seed.split_ids
        assert [(p['original_split_id'], p['category'], p['cents']) for p in row['parts']] == [
            (first, 'Groceries', 1), (second, 'Household', 1)]
        with engine.read_conn(seed.db) as conn:
            categories = dict(conn.execute('SELECT name, id FROM categories'))
        for split_id, label in ((first, 'Household'), (second, 'Groceries')):
            prior = detail(client, {'id': seed.card_txn})
            proposal = finance.propose_category(
                operation_key=f'generated:swap:{split_id}', transaction_id=seed.card_txn, split_id=split_id,
                to_category_id=categories[label], expected_state_digest=prior['state_digest'],
                rationale='Correct the allocation', evidence_refs=[f'document:{seed.receipt}'])
            response = client.post(f"/actions/{proposal['id']}/approve", follow_redirects=False)
            assert response.status_code == 303 and finance.proposal_detail(proposal['id'])['status'] == 'approved'
        after = report(client, FEB, metric='reimbursements')
        assert after['figures'] == before['figures']
        assert [(p['original_split_id'], p['category'], p['cents']) for p in after['rows'][0]['parts']] == [
            (first, 'Household', 1), (second, 'Groceries', 1)]
        params = {'month': FEB, 'metric': 'reimbursements', 'revision': before['revision']}
        assert client.get(REPORT, params=params).status_code == 409


def test_broken_feed_retains_proof_without_hiding_later_corroboration(seed, reader):
    seed.january_sources()
    with reader() as client:
        before = report(client, JAN)
        bad = {**observation('late', 'BANK FEE', -100), 'amount':'1.001'}
        with pytest.raises(BankingError, match='invalid_provider_transaction'):
            ingest(seed.banking, bad, cursor='rejected')
        failed = report(client, JAN)
        assert failed['last_verified_at'] == before['last_verified_at']
        assert before['figures'] == failed['figures']
        assert not failed['coverage']['complete']
        problems = [s for s in failed['coverage']['sources'] if s['status']=='sync_failed']
        assert any(p['account_id'] == seed.accounts['A'] for p in problems)
        assert all(p['last_success_at'] and not p['action_href'] for p in problems)
        seed.statement(JAN, 'A')
        during = report(client, JAN)
        assert during['figures'] == failed['figures']
        assert sum(len(r['sources']) for r in during['rows']) > sum(len(r['sources']) for r in failed['rows'])
        seed.statement(JAN, 'S')
        seed.feed('cardSplit', 'oneOff', cursor='restored')
        seed.feed('cardSplit', 'oneOff', cursor='restored-replayed')
        after = report(client, JAN)
        assert after['coverage']['complete'] and after['figures'] == before['figures']
        assert any(s.get('restored') for s in after['coverage']['sources'])


def test_only_an_independent_posted_movement_can_survive_missing_allocation(banking, reader):
    loan = observation('loan', 'LOAN PAYMENT', -11_000)
    ingest(banking, loan, observation('unknown', 'XYZ', -7_000),
           observation('bad', 'BANK FEE', 100), observation('sale', 'POS PURCHASE GENERATED', -4_000))
    with reader() as client:
        first = report(client, JAN)
        assert first['figures']['net_spending']['cents'] == 4000
        assert not first['coverage']['complete']
        assert {r['reason'] for r in first['coverage']['rows']} >= {'sign_conflict','unknown_flow','unsupported_breakdown'}
        assert first['figures']['unallocated']['cents'] == -11_000
        assert first['figures']['cash_change']['cents'] == -15_000
        [held] = report(client, JAN, metric='unallocated')['rows']
        assert not held['splits'] and held['sources'][0]['source']=='bank' and held['id'] < 0
        assert held['budget_cents']==0 and 'metadata_href' not in held
        assert first['total']==1
        fixed = {**loan,'name':'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00'}
        ingest(banking, changed=[fixed], cursor='with-allocation')
        ingest(banking, changed=[fixed], cursor='replay')
        second = report(client, JAN)
        assert second['figures']['interest_charged']['cents']==1000
        assert second['figures']['unallocated']['count']==0
        assert second['figures']['cash_change']['cents']==-15_000
        assert second['figures']['net_spending']['cents']==5000
        assert second['total']==2


def test_report_from_home_keeps_month_and_scopes_drilldowns(seed, reader):
    from html.parser import HTMLParser

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = {}

        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == 'a' and 'data-figure' in data:
                self.links[data['data-figure']] = data['href']

    seed.complete()
    with reader() as client:
        home = client.get('/?month=2026-02&mode=confirmed')
        assert 'href="/month?month=2026-02' in home.text and 'View monthly report' in home.text
        page = client.get('/month?month=2026-02')
        assert page.status_code == 200 and 'no-store' in page.headers['cache-control']
        assert 'February 2026' in page.text and 'Net spending' in page.text
        assert '$1,782.00' in page.text and '$1,232.00' in page.text
        assert 'lower?' in page.text and '$550.00' in page.text
        reimbursements = client.get('/month?month=2026-02&metric=reimbursements')
        assert 'Received ' in reimbursements.text and 'Reduced spending by ' in reimbursements.text
        links = Links()
        links.feed(page.text)
        expected = report(client, FEB)
        for key in ('income', 'net_spending', 'difference', 'cash_change', 'refunds'):
            href = links.links[key]
            assert 'month=2026-02' in href and expected['revision'] in href
            html = client.get(href)
            assert html.status_code == 200
            rows = report(client, FEB, metric=key)['rows']
            assert html.text.count('data-month-row=') == len(rows)
            for r in rows:
                assert f'data-month-row="{r["id"]}"' in html.text
        assert client.get('/month?month=2026-99').status_code == 400
        stale = client.get('/month?month=2026-01&revision=' + expected['revision'])
        assert stale.status_code == 409 and 'current report' in stale.text


def test_monthly_cash_drilldowns_tie_to_independent_closes_and_stay_scoped(seed, reader):
    ids = seed.complete().transaction_ids()
    with reader() as client:
        for month, opening, movement, closing, difference, effects in (
            (JAN, 150_000, 191_500, 341_500, 42_000, {'cardSplit': 12_000, 'oneOff': 30_000}),
            (FEB, 341_500, 123_200, 464_700, -55_000, {'paymentOut': -42_000, 'installment': -10_000,
                                                       'refund': -3_000}),
        ):
            active = report(client, month, metric='cash_change')
            cash = active['cash']
            assert 'rows' not in cash and cash['reconciled']
            totals = cash['totals']
            assert (totals['opening_cents'], totals['movement_cents']) == (opening, movement)
            assert totals['computed_close_cents'] == totals['evidenced_close_cents'] == closing
            assert cash['bridge']['difference_cents'] == difference
            assert sum(r['contribution_cents'] for r in active['rows']) == movement
            assert all(r['cash']['cash_cents']==r['amount_cents'] for r in active['rows'])
            bridge = report(client, month, metric='bridge', revision=active['revision'])
            assert {r['id']:r['contribution_cents'] for r in bridge['rows']} == {ids[k]:v for k,v in effects.items()}
            for reason in cash['bridge']['components']:
                metric = 'bridge_' + reason['reason']
                part = report(client, month, metric=metric)
                assert sum(r['contribution_cents'] for r in part['rows']) == reason['amount_cents']
        legs = report(client, JAN, metric='eliminated')
        assert {r['id']:r['contribution_cents'] for r in legs['rows']} == {ids['saveOut']:-20_000, ids['saveIn']:20_000}
        checking = report(client, JAN, cash_account=seed.accounts['A'])
        assert checking['figures']['cash_change']['cents'] == 171_500
        assert checking['figures']['net_spending']['cents'] == 50_500
        assert checking['figures']['eliminated']['count']==0
        assert client.get(REPORT, params={'month': JAN, 'revision': checking['revision']}).status_code==409


def test_cash_legs_and_exclusions_open_the_exact_source_rows(seed, reader):
    ids = seed.complete().transaction_ids()
    a, s, c = (seed.accounts[key] for key in 'ASC')
    with reader() as client:
        loaded = report(client, JAN)
        native = client.get('/month', params={'month':JAN}).text
        for metric, names in {
            'gross_in': ('pay1', 'saveIn'), 'gross_out': ('repeat1', 'repeat2', 'fee', 'saveOut'),
            f'cash_in_{a}': ('pay1',), f'cash_out_{a}': ('repeat1', 'repeat2', 'fee', 'saveOut'),
            f'cash_in_{s}': ('saveIn',), f'outside_{c}': ('oneOff', 'cardSplit'),
        }.items():
            assert f'data-figure="{metric}"' in native, metric
            rows = report(client, JAN, metric=metric, revision=loaded['revision'])['rows']
            assert {r['id'] for r in rows} == {ids[name] for name in names}
            assert all(r['sources'] and r['splits'] for r in rows)
            assert sum(r['contribution_cents'] for r in rows) == loaded['figures'][metric]['cents']
        selected = report(client, JAN, metric=f'outside_{s}', cash_account=a)
        assert [r['id'] for r in selected['rows']] == [ids['saveIn']]
        html = client.get('/month', params={'month':JAN, 'cash_id':a}).text
        assert 'open' in html.split('id="balances"',1)[1].split('>',1)[0]
        assert 'Combined balances' not in html and html.count('Calculated close') == 1
        assert f'data-figure="cash_out_{a}"' in html
        assert 'Combined balances' in native and native.count('Calculated close') == 3
        assert 'data-figure="cash_change"' in native.split('Combined balances', 1)[1]
        debt = client.get('/month', params={'month':FEB, 'cash_id':a}).text
        assert 'data-figure="principal"' in debt and 'Combined balances' not in debt


def test_month_balance_and_coverage_proofs_use_immutable_originals(seed, reader):
    seed.complete()
    with reader() as client:
        data = report(client, FEB)
        html = client.get('/month', params={'month':FEB}).text
        proofs = {a[end]['source_document_id'] for a in data['cash']['accounts'] for end in ('opening','closing')}
        assert len(proofs) == 4
        for doc in proofs | {seed.documents[FEB, 'C']}:
            link = data['originals'][str(doc)]
            assert link in html and '?original=' in link
            assert client.get(link).content == seed.originals[doc]


def test_month_requires_calendar_bounds_including_an_opening_date(reader):
    with reader() as client:
        for bad_month in ('0001-01','0000-01','9999-12'):
            for url in (REPORT, '/month'):
                result = client.get(url, params={'month':bad_month})
                assert 400 <= result.status_code < 500
                if url == '/month':
                    assert 'href="/month">Open current report</a>' in result.text


def test_distinct_repeats_are_not_an_invented_subscription(seed, reader):
    ids = seed.complete().transaction_ids()
    with reader() as client:
        jan = report(client, JAN, metric='purchases')
        assert jan['figures']['unknown']['cents'] == 50000
        assert jan['figures']['recurring']['count'] == 0
        # An existing explicit user note can identify a one-off. It is not
        # a requirement for posting or a fact the metadata route may edit.
        path = f"/api/finance/transactions/{ids['oneOff']}"
        before = client.get(path).raise_for_status().json()
        edit = before['edit']
        fields = {key: before[key] or '' for key in ('posted_on', 'description', 'counterparty')}
        result = client.post(edit['href'], data={**fields, 'notes':'one-off'}, follow_redirects=False)
        assert result.status_code == 303, (edit, result.status_code)
        again = report(client, JAN, metric='one-off')
        assert again['figures']['one-off']['cents'] == 30000
        assert [r['id'] for r in again['rows']] == [ids['oneOff']]
        assert again['figures']['recurring']['count'] == 0
        other = report(client, JAN, metric='unknown')
        assert {r['id'] for r in other['rows']} == {ids['cardSplit'], ids['repeat1'], ids['repeat2']}
        assert again['figures']['net_spending'] == jan['figures']['net_spending']
        assert again['cash'] == jan['cash']


def test_month_screen_states_are_specific_and_do_not_silently_expand_cash(seed, reader, monkeypatch):
    import sqlite3
    from app.reporting import monthly

    seed.complete()
    with reader() as client:
        url = '/month?month=' + FEB
        html = client.get(url).text
        top = html.split('id="coverage"', 1)[0]
        assert 'Coverage complete' in top and 'As of' not in top
        assert 'Cash reconciled' in html
        assert 'Shared household' in html and 'Joint owner' not in html
        assert 'Refund' in html and 'REFUND ORIGINAL:' not in ' '.join(
            block.split('</summary>', 1)[0] for block in html.split('<summary>')[1:])
        assert 'REFUND ORIGINAL:' in html
        empty = client.get(url + '&show=balances')
        assert empty.status_code == 400 and 'Choose at least one cash account.' in empty.text
        assert 'data-figure="cash_change"' not in empty.text
        subset = url + f"&cash_account={seed.accounts['A']}"
        stale = client.get(subset + '&revision=' + '0'*64)
        assert stale.status_code == 409
        assert 'href="' + subset.replace('&', '&amp;') + '">Open current report' in stale.text

        def busy(**filters):
            raise sqlite3.OperationalError('private test diagnostic')

        monkeypatch.setattr(monthly, 'read', busy)
        failure = client.get(subset)
        assert failure.status_code == 503 and 'private test diagnostic' not in failure.text
        assert 'href="' + subset.replace('&', '&amp;') + '">Try again' in failure.text


def test_receipt_attached_without_card_invalidates_both_next_links(banking, reader, fake_llm, make_jpeg, monkeypatch):
    from app.config import get_settings
    from tests.test_receipt_posting import _capture, _receipt

    monkeypatch.setenv('TRIAGE_ENABLED', 'false')
    get_settings.cache_clear()
    ingest(banking, observation('older', 'POS PURCHASE GROCER', -800, day='2026-01-22'),
           observation('purchase', 'POS PURCHASE GENERATED CAFE', -2000))
    client = reader()
    before = report(client, JAN, limit=1)
    [txn] = before['rows']
    assert before['next_page'] == 2 and not txn['originals']
    raw = make_jpeg()
    doc, pending = _capture(banking[0].db_path, fake_llm, lambda: raw,
                            _receipt(card_last4='', purchased_on=txn['posted_on']))
    assert pending['status'] == 'needs_review'
    detail = client.get(f'/api/review/documents/{doc}').json()
    assert detail['receipt_token'] and detail['candidates'][0]['can_attach']
    response = client.post(f"/review/{pending['extraction_id']}/attach", data={
        'receipt_token': detail['receipt_token'], 'transaction_id': txn['id'],
        'reason': 'Generated receipt'}, follow_redirects=False)
    assert response.status_code == 303, response.text
    after = report(client, JAN, limit=1)
    assert client.get(after['rows'][0]['originals'][0]['original_href']).content == raw
    for path in ('/month', REPORT):
        assert client.get(path, params={'month': JAN, 'limit': 1, 'page': 2,
                                       'revision': before['revision']}).status_code == 409


def test_late_conflicting_transfer_keeps_both_gross_movements(banking, reader):
    from tests.test_intake_links import bind_account

    bind_account(banking, 'savings', 'other')
    bind_account(banking, 'savings', 'another')
    name = 'TRANSFER REF:PAY0001'
    ingest(banking, observation('pay', name, -42000), observation('received', name, 42000, 'other'))
    with reader() as client:
        assert report(client, JAN)['figures']['eliminated']['count'] == 2
        ingest(banking, observation('also', name, 42000, 'another', '2026-02-02'), cursor='more')
        current = report(client, JAN)
        assert {r['reason'] for r in current['coverage']['rows']} == {'disputed_relationship'}
        assert current['figures']['eliminated']['count'] == 0
        assert current['figures']['cash_in']['cents'] == current['figures']['cash_out']['cents'] == 42000
        for row in current['rows']:
            assert row['cash']['missing_relationship']
            assert row['relationships'][0]['status'] == 'disputed'
            assert row['relationships'][0]['recorded_status'] == 'active'


def test_equal_instalment_amounts_identify_exact_principal_split(banking, reader):
    ingest(banking, observation('loan', 'LOAN PAYMENT PRINCIPAL 50.00 INTEREST 50.00', -10000))
    with reader() as client:
        [row] = report(client, JAN, metric='bridge')['rows']
        [principal] = row['parts'][0]['split_ids']
        assert principal == row['splits'][0]['id']
        html = client.get('/month', params={'month': JAN, 'metric': 'bridge'}).text
        contribution = html.split('Counted here</h3>', 1)[1].split('</p>', 1)[0]
        assert f'Split #{principal}' in contribution


def test_savings_balances_do_not_claim_chequing_principal(seed, reader):
    seed.complete()
    with reader() as client:
        html = client.get('/month', params={'month': FEB, 'cash_account': seed.accounts['S']}).text
        assert 'data-figure="principal"' in html
        balances = html.split('id="balances"', 1)[1].split('id="contributors"', 1)[0]
        assert 'data-figure="principal"' not in balances
