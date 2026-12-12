"""Keyed inspection and the same standing-budget form the browser submits."""
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_budgets, repo_category_targets as targets
from tests.test_design_nancy import Document
from tests.test_goals import _account, _budget, _category, _expense, _insert_goal


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setenv('API_TOKEN', 'generated-budget-test')
    monkeypatch.setenv('HOME_CURRENCY', 'CAD')
    get_settings.cache_clear()
    from app.web.app import create_app
    return TestClient(create_app(), headers={'Authorization': 'Bearer generated-budget-test'}, follow_redirects=False)


def inspect(client, month):
    result = client.get('/api/budgets', params={'month': month})
    assert result.status_code == 200 and result.headers['x-fn-caller'] == 'api'
    assert result.headers['cache-control'] == 'no-store'
    body = result.json()
    assert body['month'] == month and body['currency'] == 'CAD'
    return {row['category_id']: row for row in body['rows']}


def test_keyed_usual_row_round_trip_and_retry(client, app_env, monkeypatch):
    monkeypatch.setattr(targets, 'next_month', lambda: '2027-01')
    source, later = '2026-03', targets.next_month()
    with engine.write_tx(app_env) as conn:
        owner = repo_budgets.create_household_member(conn, name='Generated Jo')
        repo_budgets.set_category_budget(conn, category_id=5, amount_cents=5000)
        repo_budgets.set_category_budget(conn, category_id=5, period_month=later, amount_cents=12000)
        key = conn.execute('SELECT identity FROM planning_categories WHERE category_id=5').fetchone()[0]
        preview = targets.preview(conn, key, source, later, 'CAD')
        targets.save(conn, key, source, later, 'CAD', preview['token'], '81.00')

    def unchanged():
        with engine.read_conn(app_env) as conn:
            return {table: [tuple(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in ('transactions', 'transaction_splits', 'category_targets', 'goals', 'goal_ledger')}

    baseline = unchanged()
    before = inspect(client, source)
    assert before[5]['actual_cents'] == 6760 and before[5]['usual_cents'] == 5000
    assert inspect(client, later)[5] == before[5] | {'actual_cents': 0}
    data = client.get(f'/api/budgets?month={source}').json()
    assert not data['read_only'] and {'id': owner, 'name': 'Generated Jo'} in data['owners']
    fields = {'amount': '85.23', 'owner_member_id': str(owner), 'is_leisure': '1'}
    for month in (source, source, later):
        saved = client.post(f'/categories/5/budget?month={month}', data=fields)
        assert saved.status_code == 303 and saved.headers['x-fn-caller'] == 'api'
        assert saved.headers['location'] == f'/categories?month={month}'
        assert f'Actuals from {month} · CAD' in client.get(saved.headers['location']).text
        expected = before[5] | {'owner_member_id': owner, 'is_leisure': True, 'usual_cents': 8523}
        assert inspect(client, source) == before | {5: expected}
        assert inspect(client, later)[5] == expected | {'actual_cents': 0}
        assert unchanged() == baseline
    with engine.read_conn(app_env) as conn:
        assert dict(conn.execute('SELECT period_month, amount_cents FROM budgets WHERE category_id=5')) == {
            '': 8523, later: 12000}


def test_keyed_budget_disambiguates_empty_and_mixed_currency(client, app_env):
    with engine.write_tx(app_env) as conn:
        euro = conn.execute("INSERT INTO accounts(name, kind, currency) VALUES ('Euro card', 'credit', 'EUR')").lastrowid
        assert euro is not None
        _expense(conn, account_id=euro, category_id=5, posted_on='2026-03-01', amount_cents=120, external_id='euro')
        cat = conn.execute("INSERT INTO categories(name,kind,brand_owner,color) VALUES ('Garden','expense','nancy','#FF9F43')").lastrowid
    rows = inspect(client, '2026-03')
    assert rows[5]['actual_cents'] is None
    assert 'Check currency' in client.get('/categories?month=2026-03').text
    assert rows[cat]['usual_cents'] is None and rows[cat]['actual_cents'] == 0
    saved = client.post(f'/categories/{cat}/budget?month=2026-03',
                        data={'amount': '0.00', 'owner_member_id': 'shared', 'is_leisure': '0'})
    assert saved.status_code == 303
    assert inspect(client, '2026-03')[cat] == rows[cat] | {'usual_cents': 0}


def test_browser_and_keyed_saves_require_exact_cents(client):
    browser = TestClient(client.app, base_url='http://localhost', headers={'Origin': 'http://localhost'}, follow_redirects=False)
    before = inspect(client, '2026-03')
    url = '/categories/5/budget?month=2026-03'
    fields = {'owner_member_id': 'shared', 'is_leisure': '1'}
    for amount in ('1.235', '', '1e2', ' 1', '+1', '92233720368547758.08'):
        for caller in (client, browser):
            assert caller.post(url, data=fields | {'amount': amount}).status_code == 400
            assert inspect(client, '2026-03') == before
    for caller, amount, cents in [(browser, '1.23', 123), (client, '1.24', 124)]:
        assert caller.post(url, data=fields | {'amount': amount}).status_code == 303
        assert inspect(client, '2026-03')[5]['usual_cents'] == cents


def test_explicit_budget_month_outside_spine_round_trips(client, app_env):
    month = '2024-02'
    browser = TestClient(client.app)
    with engine.read_conn(app_env) as conn:
        before = repo_budgets.available_months(conn)
    assert month not in before
    assert inspect(client, month)[5]['actual_cents'] == 0
    editor = Document(browser.get(f'/categories?month={month}').text).root
    back, = [a for a in editor.all('a') if a.text == 'View insights']
    assert back.attrs['href'] == f'/insights?month={month}'
    for caller in (browser, client):
        page = Document(caller.get(back.attrs['href']).text).root
        selected, = [o for o in page.all('select', id='nancy-month')[0].all('option') if 'selected' in o.attrs]
        assert selected.text == month
        assert not page.all('article', **{'class': 'budget-row'})
        assert 'Repeated merchants' not in page.text and '$67.60' not in page.text
        edit, = [a for a in page.all('a') if a.text == 'Edit usual budget']
        assert edit.attrs['href'] == f'/categories?month={month}'
    with engine.read_conn(app_env) as conn:
        assert repo_budgets.available_months(conn) == before
        assert repo_budgets.insights_context(conn)['selected_month'] == '2026-03'


@pytest.mark.parametrize('budget', [1500, 5000])
def test_currency_blocks_comparisons_not_inspection(client, app_env, budget):
    from app.workers.insight_prose import build_digest

    with engine.write_tx(app_env) as conn:
        cad = _account(conn)
        usd = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Dollar card','credit','USD')").lastrowid
        assert usd is not None
        mixed, local = _category(conn, 'Mixed basket'), _category(conn, 'Local basket')
        _budget(conn, mixed, budget)
        _budget(conn, local, 800)
        for account, cat, cents, key in [(cad, mixed, 1000, 'cad'), (usd, mixed, 2000, 'usd'),
                                          (cad, local, 900, 'local')]:
            _expense(conn, account_id=account, category_id=cat, posted_on='2026-06-03',
                     amount_cents=cents, external_id=key)
        _expense(conn, account_id=cad, category_id=mixed, posted_on='2026-07-03',
                 amount_cents=6000, external_id='later')
    rows = inspect(client, '2026-06')
    assert rows[mixed]['actual_cents'] is None and rows[local]['actual_cents'] == 900
    browser = TestClient(client.app)
    editor = Document(browser.get('/categories?month=2026-06').text).root
    assert 'Check currency' in editor.all('tr', id=f'category-{mixed}')[0].text
    href, = [a.attrs['href'] for a in editor.all('a') if a.text == 'View insights']
    for caller in (browser, client):
        page = Document(caller.get(href).text).root
        articles = page.all('article', **{'class': 'budget-row'})
        row, = [r for r in articles if 'Mixed basket' in r.text]
        assert 'Check currency' in row.text and 'Remaining' not in row.text
        assert not row.all('i') and 'Plan next month' not in row.text
        assert any('$9.00 of $8.00' in r.text for r in articles)
        summary, = page.all('section', **{'aria-label': 'budget summary'})
        assert 'CAD' in summary.text and 'not converted' in summary.text
        assert '$30.00' not in page.text and '$39.00' not in page.text
        assert 'Mixed basket budget overrun' not in page.text
    with engine.read_conn(app_env) as conn:
        ctx = repo_budgets.insights_context(conn, '2026-06')
        row = next(r for r in ctx['budget_rows'] if r['category_id'] == mixed)
        assert row['pct_used'] is row['progress_width'] is row['status_class'] is None
        digest = build_digest(conn, '2026-06')
        category, = [r for r in digest['budget_rows'] if r['category_id'] == mixed]
        assert category['actual_cents'] is category['remaining_cents'] is None
        assert all(digest['budget_summary'][field] is None for field in
                   ('actual_cents', 'remaining_cents', 'underspend_cents', 'over_cents'))
        assert digest['runway'] is None
        assert not [c for c in digest['planning_insight_cards'] if c['category_ids'] == [str(mixed)]]
        later = repo_budgets.insights_context(conn, '2026-07')
        assert not [t for t in later['trends'] if t['category_id'] == mixed]
        assert not [c for c in later['planning_insight_cards'] if c['reason_code'] == 'category_increase']
        assert next(r for r in later['budget_rows'] if r['category_id'] == mixed)['actual_cents'] == 6000


def test_currency_change_retires_stale_planning_actions(client, app_env):
    from app.workers.insight_prose import handle_monthly_insight
    from tests.test_insight_prose import FakeInsightLLM

    month = '2026-06'
    with engine.write_tx(app_env) as conn:
        cat = _category(conn, 'Generated dollar basket')
        _budget(conn, cat, 500)
        _expense(conn, account_id=_account(conn), category_id=cat, posted_on='2026-06-03',
                 amount_cents=1000, external_id='local-charge')
    page = Document(client.get(f'/insights?month={month}').text).root
    keys = [field.attrs['value'] for field in page.all('input', name='card_key')]
    assert f'budget_overrun:{cat}:{month}' in keys and f'category_new_spending:{cat}:{month}' in keys
    with engine.write_tx(app_env) as conn:
        usd = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Dollar card','credit','USD')").lastrowid
        assert usd is not None
        _expense(conn, account_id=usd, category_id=cat, posted_on='2026-06-04',
                 amount_cents=2000, external_id='foreign-charge')
    for key in keys:
        result = client.post('/insights/cards/action', data={'month': month, 'card_key': key, 'action': 'accepted'})
        assert result.status_code == 400
    assert client.post('/insights/prose/generate', data={'month': month}).status_code == 409
    llm = FakeInsightLLM()
    with pytest.raises(ValueError, match='currency'):
        handle_monthly_insight(app_env, {'period_month': month}, llm)
    assert llm.calls == 0
    with engine.read_conn(app_env) as conn:
        assert not repo_budgets.budget_overrun_rows(conn, month)
        assert not conn.execute('SELECT 1 FROM planning_insight_card_actions').fetchone()


def test_mixed_underspend_cannot_fund_goals(client, app_env):
    with engine.write_tx(app_env) as conn:
        category = _category(conn, 'Generated goal source')
        _budget(conn, category, 5000)
        goal = _insert_goal(conn, start_month='2026-06', linked_category_id=category)
        _expense(conn, account_id=_account(conn), category_id=category, posted_on='2026-06-03',
                 amount_cents=1000, external_id='fund-local')
    preview = client.get('/api/goals/funding/preview?month=2026-06').json()
    assert preview['can_apply']
    assert client.post('/goals/close', data={'month': '2026-06', 'preview': preview['fingerprint']}).status_code == 303
    with engine.write_tx(app_env) as conn:
        before = list(conn.execute('SELECT * FROM goal_ledger'))
        assert any(r['goal_id'] == goal and r['actual_cents'] > 0 for r in before)
        usd = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Dollar card','credit','USD')").lastrowid
        assert usd is not None
        _expense(conn, account_id=usd, category_id=category, posted_on='2026-06-03',
                 amount_cents=2000, external_id='fund-foreign')
    blocked = client.get('/api/goals/funding/preview?month=2026-06').json()
    assert not blocked['can_apply'] and 'currency' in blocked['funding_blocker']
    response = client.post('/goals/close', data={'month': '2026-06', 'preview': blocked['fingerprint']})
    assert response.status_code == 409 and 'currency' in response.text
    with engine.read_conn(app_env) as conn:
        assert list(conn.execute('SELECT * FROM goal_ledger')) == before


def test_budget_inputs_and_authority_fail_closed(client, app_env, monkeypatch):
    read = '/api/budgets?month=2026-03'
    save = '/categories/5/budget?month=2026-03'
    fields = {'amount': '42.01', 'owner_member_id': 'shared', 'is_leisure': '1'}
    before = inspect(client, '2026-03')
    assert client.get('/api/budgets').status_code == 400
    assert client.post('/categories/5/budget', data=fields).status_code == 400
    for query in ('month=', 'month=2026-13', 'month=2026-3', 'month=2026-03&month=2026-04', 'month=2026-03&year=2025'):
        assert client.get('/api/budgets?' + query).status_code == 400
        assert client.get('/categories?' + query).status_code == 400
        assert client.post('/categories/5/budget?' + query, data=fields).status_code == 400
    for invalid in ({'amount': ''}, {'amount': '-1'}, {'amount': 'NaN'}, {'amount': '1.234'},
                    {'amount': '92233720368547758.08'}, {'amount': ['2', '3']}, {'owner_member_id': '999999'},
                    {'is_leisure': 'no'}, {'period_month': '2026-03'}):
        assert client.post(save, data=fields | invalid).status_code == 400
    for field in fields:
        assert client.post(save, data={k: v for k, v in fields.items() if k != field}).status_code == 400
    assert client.post('/categories/999999/budget?month=2026-03', data=fields).status_code == 404
    assert client.post(save, json=fields).status_code == 400
    bad = {'Authorization': 'Bearer generated-wrong'}
    assert client.get(read, headers=bad).status_code == 401
    assert client.post(save, headers=bad, data=fields).status_code == 401
    browser = TestClient(client.app)
    assert browser.get(read).status_code == 401
    assert browser.post(save, data=fields).status_code == 403
    assert browser.post(save, data=fields, headers={'Origin': 'https://outside.invalid'}).status_code == 403
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert client.get(read).json()['read_only'] is True
    assert 'fieldset class="nancy-sections" disabled' in browser.get('/categories').text
    for url, data in [(save, fields), ('/categories/members', {'name': 'Generated Lee'}),
                      ('/categories/settings/big-ticket', {'amount': '20'})]:
        assert client.post(url, data=data).status_code == 403
        assert browser.post(url, headers={'Origin': str(browser.base_url).rstrip('/')}, data=data).status_code == 403
    assert inspect(client, '2026-03') == before
    monkeypatch.setenv('API_TOKEN', '')
    monkeypatch.delenv('API_CLIENT_TOKEN_DIGESTS', raising=False)
    get_settings.cache_clear()
    assert client.get(read).status_code == client.post(save, data=fields).status_code == 503
