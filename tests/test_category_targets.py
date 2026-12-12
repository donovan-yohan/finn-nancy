"""A plan starts at a real overrun, never at a budget or goals writer."""
from __future__ import annotations

from datetime import date

import pytest

from app.accounting import flows
from app.config import get_settings
from app.db import engine, repo_category_targets as targets, repo_goals, repo_period_policy as periods
from app.reporting.period_statements import build_period_statement, period_statement_snapshot_payload
from tests.test_design_nancy import Document
from tests.test_goals import _account, _budget, _category, _expense, _insert_goal
from tests.test_period_policy import _exception
from tests.test_planning_insight_cards import _client, _insert_category_activity, _insert_refund, _seed_planning_cards_fixture


@pytest.fixture(autouse=True)
def december(monkeypatch):
    class December(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 31)
    monkeypatch.setattr(targets, 'date', December)



def editor(client):
    cards = Document(client.get('/insights?month=2026-06').text).root
    card = next(c for c in cards.all('article') if 'Groceries Test budget overrun' in c.text)
    link = next((a for a in card.all('a') if 'Plan next month' in a.text), None)
    assert link is not None, 'Genuine overrun has no one-month planning action'
    return link.attrs['href']


def form(client, url):
    page = client.get(url)
    assert page.status_code == 200
    doc = Document(page.text).root
    f, = doc.all('form', method='post')
    return f.attrs['action'], {n.attrs['name']: n.attrs.get('value', '') for n in f.all('input') + f.all('button')}


def test_explicit_save_reload_and_replay(app_env):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    url = editor(client)
    action, data = form(client, url)
    page = Document(client.get(url).text).root
    assert 'January 2027 only' in page.text and 'No money moves' in page.text
    assert 'Usual budget' in page.text and 'June 2026 spending' in page.text
    cards = Document(client.get('/insights?month=2026-06').text).root
    row, = [r for r in cards.all('article', **{'class': 'budget-row'}) if 'Groceries Test' in r.text]
    link, = row.all('a')
    assert link.text == 'Plan next month' and link.attrs['href'].partition('?')[0] == url
    assert data['amount'] == ''
    data['amount'] = '180.03'
    assert data['month'] == '2027-01'
    saved = post(client, action, data)
    assert saved.status_code == post(client, action, data).status_code == 303
    with engine.read_conn(app_env) as conn:
        assert [(r['revision'], r['amount_cents']) for r in targets.list_targets(conn)] == [(1, 18003)]
    result = client.get(saved.headers['location'])
    assert 'Target saved: Groceries Test for January 2027' in result.text and '$180.03' in result.text
    revisit = client.get(saved.headers['location'].partition('?')[0])
    assert 'Target saved:' not in revisit.text and '$180.03' in revisit.text
    earlier = Document(client.get('/insights?month=2026-03').text).root
    listing, = earlier.all('section', id='one-month-targets')
    reopened = Document(client.get(listing.all('a')[0].attrs['href']).text).root
    assert reopened.all('a', href='/insights?month=2026-03#one-month-targets')
    assert 'No qualifying category activity yet' in result.text and 'under target' not in result.text
    assert saved.headers['location'].partition('?')[0] in client.get('/insights').text

def post(client, action, data):
    return client.post(action, data=data, headers={'Origin': str(client.base_url).rstrip('/')}, follow_redirects=False)


def test_lost_redirect_recovers_only_current_receipt(app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    action, reviewed = form(client, editor(client))
    first = reviewed | {'amount': '180.03'}
    ack = post(client, action, first)
    assert ack.status_code == 303
    # Updating to the SAME amount still supersedes the old review token.
    _, fields = form(client, action)
    second = fields | {'amount': first['amount']}
    latest = post(client, action, second)
    assert latest.status_code == 303
    with engine.write_tx(app_env) as c:
        cat = c.execute("SELECT id FROM categories WHERE name='Groceries Test'").fetchone()[0]
        _budget(c, cat, 20000, '2026-06')
    # Source disappearance alone must not turn the durable write into a refusal.
    assert client.get(action).status_code == 409
    retry = post(client, action, second)
    assert retry.status_code == 303 and retry.headers['location'] == latest.headers['location']
    assert post(client, action, first).status_code == 409
    with engine.read_conn(app_env) as c:
        c.execute('BEGIN')
        assert c.execute('PRAGMA query_only').fetchone()[0] == 1
        key = action.split('/')[-3]
        assert targets.save(c, key, '2026-06', second['month'], 'CAD', second['token'], second['amount']) == 2
        assert c.total_changes == 0
    with engine.write_tx(app_env) as c:
        periods.close_period(c, second['month'], snapshot={}, exceptions=[], actor='test',
                             reason='test close', operation_key='test-close')
    monkeypatch.setattr(targets, 'next_month', lambda: '2027-02')
    retry = post(client, action, second)
    assert retry.status_code == 303 and retry.headers['location'] == latest.headers['location']
    assert '$180.03' in client.get(retry.headers['location']).text
    assert 'replaced' in client.get(ack.headers['location']).text.lower()
    assert 'replaced' not in client.get(retry.headers['location']).text.lower()
    for stale in [first, second | {'amount': '180.04'}, second | {'token': 'unreviewed'}]:
        assert post(client, action, stale).status_code == 409
    assert post(client, action.replace('2026-06', '2026-05'), second).status_code == 409
    with engine.read_conn(app_env) as c:
        assert [(r['revision'], r['amount_cents']) for r in targets.list_targets(c)] == [(2, 18003)]


@pytest.mark.parametrize('mixed', [False, True])
def test_foreign_contributors_inspect_without_plan(app_env, mixed):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    action, fields = form(client, editor(client))
    with engine.write_tx(app_env) as c:
        cat = c.execute("SELECT id FROM categories WHERE name='Groceries Test'").fetchone()[0]
        c.execute("UPDATE accounts SET currency='EUR' WHERE name='Groceries Card'")
        if mixed:
            _expense(c, account_id=_account(c), category_id=cat, posted_on='2026-06-15',
                     amount_cents=101, external_id='generated-cad')
        expected = [(r[0], r[1]) for r in c.execute('SELECT id,transaction_id FROM transaction_splits WHERE category_id=? ORDER BY id', (cat,))]
    cards = Document(client.get('/insights?month=2026-06').text).root
    card, = cards.all('article', **{'data-card-key': f'budget_overrun:{cat}:2026-06'})
    row, = [r for r in cards.all('article', **{'class': 'budget-row'}) if 'Groceries Test' in r.text]
    assert 'Plan next month' not in row.text
    assert 'Plan next month' not in card.text and '$' not in card.text and 'CAD' in card.text
    inspect, = [a for a in card.all('a') if a.text == 'Inspect spending']
    page = client.get(inspect.attrs['href'])
    assert page.status_code == 200
    assert 'net spending:' not in page.text and 'Source target:' not in page.text
    assert '50.00 EUR' in page.text and '$50.00 EUR' not in page.text
    assert ('1.01 CAD' in page.text) == mixed
    doc = Document(page.text).root
    assert not doc.all('form', method='post')
    details, = doc.all('details', id='spending')
    assert [(a.text.split('split #')[-1], a.attrs['href']) for a in details.all('a')] == [
        (str(split), f'/txn/{txn}/edit') for split, txn in expected]
    assert client.get(action).status_code == post(client, action, fields | {'amount': '50'}).status_code == 409
    with engine.read_conn(app_env) as c:
        assert not targets.list_targets(c)


def test_concurrent_comparisons_guard_each_input(app_env):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    url = editor(client)
    action, data = form(client, url)
    data['amount'] = '0'
    with engine.write_tx(app_env) as c:
        cat = c.execute("SELECT id FROM categories WHERE name='Groceries Test'").fetchone()[0]
        _budget(c, cat, 17000, '2027-01')
    conflict = post(client, action, data)
    assert conflict.status_code == 409 and '$170.00' in conflict.text
    for sql in ["UPDATE budgets SET amount_cents=11000 WHERE category_id=? AND period_month=''",
                "UPDATE transactions SET posted_on='2026-06-23' WHERE id=(SELECT transaction_id FROM transaction_splits WHERE category_id=? LIMIT 1)"]:
        _, data = form(client, url)
        with engine.write_tx(app_env) as c:
            c.execute(sql, (cat,))
        assert post(client, action, data | {'amount': '0'}).status_code == 409
    _, stale = form(client, url)
    assert post(client, action, stale | {'amount': '0'}).status_code == 303
    assert post(client, action, stale | {'amount': '9'}).status_code == 409
    _, fresh = form(client, url)
    assert 'Replace target for January 2027' in client.get(url).text
    assert post(client, action, fresh | {'amount': '15.39'}).status_code == 303
    assert post(client, action, stale | {'amount': '0'}).status_code == 409
    with engine.read_conn(app_env) as c:
        assert [(r['revision'], r['amount_cents']) for r in targets.list_targets(c)] == [(2, 1539)]
        assert c.execute("SELECT amount_cents FROM budgets WHERE category_id=? AND period_month='2027-01'", (cat,)).fetchone()[0] == 17000


def test_refusals_do_not_write_or_reopen(app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    url = editor(client)
    action, data = form(client, url)
    for bad in ['', '-1', '1,50', '2.341', 'NaN', 'Infinity', '1e2', '92233720368547758.08']:
        assert post(client, action, data | {'amount': bad}).status_code == 400
    data['amount'] = '17'
    assert post(client, action, data | {'month': '2027-02'}).status_code == 409
    assert client.post(action, data=data).status_code == 403
    assert client.post(action, data=data, headers={'origin': 'https://example.invalid'}).status_code == 403
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert post(client, action, data).status_code == 403
    assert 'Save target' not in client.get(url).text
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    with engine.write_tx(app_env) as c:
        periods.close_period(c, '2027-01', snapshot={}, exceptions=[], actor='test', reason='test close', operation_key='test-close')
    assert post(client, action, data).status_code == 409
    with engine.write_tx(app_env) as c:
        assert periods.current_state(c, '2027-01') == 'clean_closed'
        periods.reopen_period(c, '2027-01', actor='test', reason='test reopen', operation_key='test-reopen')
    assert post(client, action, data).status_code == 409  # new period event
    _, reopened = form(client, url)
    monkeypatch.setattr(targets, 'next_month', lambda: '2027-02')
    assert post(client, action, reopened | {'amount': '10'}).status_code == 409
    with engine.read_conn(app_env) as c:
        assert not targets.list_targets(c)
        assert periods.current_state(c, '2027-01') == 'reopened'


def test_disappeared_overrun_and_identical_category_replacement(app_env):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    url = editor(client)
    action, data = form(client, url)
    with engine.write_tx(app_env) as c:
        id_ = c.execute("SELECT id FROM categories WHERE name='Groceries Test'").fetchone()[0]
        _budget(c, id_, 20000)
    assert post(client, action, data | {'amount': '10'}).status_code == 409
    with engine.write_tx(app_env) as c:
        _budget(c, id_, 10000)
        # Reuse the same ID, name, postings and target in a *different* lifetime.
        c.execute('PRAGMA defer_foreign_keys=ON')
        c.execute('DELETE FROM categories WHERE id=?', (id_,))
        c.execute("INSERT INTO categories(id,name,kind,brand_owner,color) VALUES (?, 'Groceries Test','expense','finn','#4EA1FF')", (id_,))
        _budget(c, id_, 10000)
    assert editor(client) != url
    assert client.get(url).status_code == post(client, action, data | {'amount': '10'}).status_code == 409
    with engine.read_conn(app_env) as c:
        assert not targets.list_targets(c)


def test_identical_spending_real_goal_close_and_statements(empty_db):
    source, month = '2026-12', '2027-01'
    with engine.write_tx(empty_db) as c:
        account = _account(c)
        cat, other = _category(c, 'Pilot'), _category(c, 'Other')
        _budget(c, cat, 5000)
        _budget(c, other, 6000)
        for period in [source, month]:
            charge = _expense(c, account_id=account, category_id=cat, posted_on=period+'-02', amount_cents=13000, external_id=period)
            c.execute('UPDATE transaction_splits SET amount_cents=-10000 WHERE transaction_id=?', (charge,))
            c.execute('INSERT INTO transaction_splits(transaction_id,category_id,amount_cents) VALUES (?,?, -3000)', (charge, other))
            refund = _insert_refund(c, account_id=account, category_id=cat, posted_on=period+'-04', merchant='Generated refund', amount_cents=3000, external_id=period+'r')
            flows.create_relationship(c, relationship_kind=flows.RelationshipKind.REFUND_OF, source_transaction_id=refund, target_transaction_id=charge, actor='test', reason='generated purchase refund')
            excluded = _insert_category_activity(c, account_id=account, category_id=cat, posted_on=period+'-05', merchant='Generated unresolved', signed_amount_cents=-4200, external_id=period+'u', flow_kind='unknown')
        _expense(c, account_id=account, category_id=other, posted_on='2027-02-01', amount_cents=1, external_id='following')
        goal = _insert_goal(c, start_month=source, target_month='2027-12')
        key = c.execute('SELECT identity FROM planning_categories WHERE category_id=?', (cat,)).fetchone()[0]
        live = build_period_statement(c, month=source, home_currency='CAD')
        frozen = period_statement_snapshot_payload(live, close_state='clean_closed', exception_types=())
        periods.close_period(c, source, snapshot=frozen, exceptions=[], actor='test', reason='freeze original report', operation_key='freeze')

        def statements():
            return [build_period_statement(c, month=m, home_currency='CAD') for m in (source, month)]

        def accounting():
            return {t: [tuple(row) for row in c.execute(f'SELECT * FROM {t}')] for t in (
                'transactions', 'transaction_splits', 'categories', 'budgets', 'goals',
                'period_close_snapshots', 'v_category_underspend_monthly', 'v_report_budget_vs_actual')}

        def close():
            preview = repo_goals.funding_preview(c, month)
            repo_goals.close_month(c, month, expected_preview=preview['fingerprint'])
            return tuple(c.execute('SELECT actual_cents,planned_cents,note FROM goal_ledger WHERE goal_id=? AND month=?', (goal, month)).fetchone())

        before, reports = accounting(), statements()
        c.execute('SAVEPOINT reference_close')
        reference = close()
        assert reference[0] == 3000
        c.execute('ROLLBACK TO reference_close')
        c.execute('RELEASE reference_close')
        shown = targets.preview(c, key, source, month, 'CAD')
        targets.save(c, key, source, month, 'CAD', shown['token'], '150.00')
        result = targets.result(c, key, month)
        assert result['actual'] == shown['source_actual'] == 7000
        assert result['delta'] == -8000 and result['state'] == 'open'
        assert [(s['transaction_id'], s['net_cents']) for s in result['splits']] == [(charge, 10000), (refund, -3000)]
        assert excluded not in [s['transaction_id'] for s in result['splits']]
        assert statements() == reports and accounting() == before
        assert c.execute("SELECT budget_cents FROM v_budget_vs_actual WHERE month='2027-02' AND category_id=?", (cat,)).fetchone()[0] == 5000
        assert close() == reference


def test_only_selected_overrun_and_validated_currency(app_env):
    _seed_planning_cards_fixture(app_env)
    with engine.write_tx(app_env) as c:
        cat = c.execute("SELECT id FROM categories WHERE name='Dining Test'").fetchone()[0]
        _budget(c, cat, 500, '2026-06')  # No standing target.
        account = c.execute("SELECT id FROM accounts WHERE name='Groceries Card'").fetchone()[0]
    client = _client()
    cards = Document(client.get('/insights?month=2026-06').text).root
    chosen = cards.all('article', **{'data-card-key': f'budget_overrun:{cat}:2026-06'})[0]
    assert 'Dining Test' in chosen.text
    url = next(a.attrs['href'] for a in chosen.all('a') if a.text == 'Plan next month')
    inspect = next(a.attrs['href'] for a in chosen.all('a') if a.text == 'Inspect spending')
    action, data = form(client, url)
    assert 'Usual budget: None' in client.get(url).text
    assert not Document(client.get(inspect).text).root.all('form', method='post')
    for status in ['accepted', 'dismissed']:
        assert post(client, '/insights/cards/action', {'card_key': f'budget_overrun:{cat}:2026-06', 'month': '2026-06', 'action': status}).status_code == 303
    with engine.write_tx(app_env) as c:
        assert not targets.list_targets(c)
        c.execute("UPDATE accounts SET currency='USD' WHERE id=?", (account,))
    assert post(client, action, data | {'amount': '4.15'}).status_code == 409
    with engine.write_tx(app_env) as c:
        assert not targets.list_targets(c)
        c.execute("UPDATE accounts SET currency='CAD' WHERE id=?", (account,))
    assert post(client, action, data | {'amount': '4.15'}).status_code == 303
    with engine.read_conn(app_env) as c:
        assert [(r['name'], r['amount_cents']) for r in targets.list_targets(c)] == [('Dining Test', 415)]


def test_simultaneous_different_amounts_do_not_both_commit(app_env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _seed_planning_cards_fixture(app_env)
    client = _client()
    action, data = form(client, editor(client))
    start = Barrier(2)

    def submit(amount):
        start.wait(timeout=10)
        return amount, post(_client(), action, data | {'amount': amount}).status_code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, ['20.01', '20.02']))
    assert sorted(status for _, status in results) == [303, 409]
    winner, = [amount for amount, status in results if status == 303]
    with engine.read_conn(app_env) as c:
        assert [(r['amount_cents'], r['revision']) for r in targets.list_targets(c)] == [(targets.parse_amount(winner), 1)]

def test_zero_net_is_not_missing_and_closed_results_do_not_claim_a_verdict(app_env):
    _seed_planning_cards_fixture(app_env)
    client = _client()
    action, data = form(client, editor(client))
    result = post(client, action, data | {'amount': '0'}).headers['location']
    month = data['month']
    with engine.write_tx(app_env) as c:
        cat = c.execute("SELECT id FROM categories WHERE name='Groceries Test'").fetchone()[0]
        acc = _account(c)
        charge = _expense(c, account_id=acc, category_id=cat, posted_on=month+'-02', amount_cents=32, external_id='zero-charge')
        refund = _insert_refund(c, account_id=acc, category_id=cat, posted_on=month+'-03', merchant='Generated refund', amount_cents=32, external_id='zero-refund')
        flows.create_relationship(c, relationship_kind=flows.RelationshipKind.REFUND_OF, source_transaction_id=refund, target_transaction_id=charge, actor='test', reason='generated refund')
    assert 'On target' in client.get(result).text
    with engine.write_tx(app_env) as c:
        c.execute("UPDATE accounts SET currency='USD' WHERE id=?", (acc,))
    page = client.get(result).text
    assert 'cannot be compared' in page and 'On target' not in page
    with engine.write_tx(app_env) as c:
        c.execute("UPDATE accounts SET currency='CAD' WHERE id=?", (acc,))
        exc = _exception(subject_id=month, affected_ids={'month': month}, resolution_href='/close?month='+month)
        periods.acknowledge_preclose_exception(c, month, exc, actor='test', reason='test ack', operation_key='ack')
        periods.close_period(c, month, snapshot={}, exceptions=[exc], actor='test', reason='test exceptions', operation_key='close')
    page = client.get(result).text
    assert 'Closed with exceptions' in page and 'Final result unavailable' in page
    with engine.write_tx(app_env) as c:
        periods.reopen_period(c, month, actor='test', reason='test reopen', operation_key='reopen')
    assert 'Reopened · Provisional result' in client.get(result).text
