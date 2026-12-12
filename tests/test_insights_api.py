"""Generated Insights journeys. No app lifespan, worker or inference."""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_budgets, repo_insight_prose, repo_jobs
from tests.test_design_nancy import Document
from tests.test_planning_insight_cards import (
    _insert_expense, _insert_statement_doc, _insert_statement_line, _seed_planning_cards_fixture,
)


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', 'generated-insights-test')
    monkeypatch.setenv('HOME_CURRENCY', 'CAD')
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    from app.web.app import create_app
    return TestClient(create_app(), headers={'Authorization': 'Bearer generated-insights-test'},
                      follow_redirects=False)


def read(client, month='2026-06', path='/api/insights'):
    result = client.get(path, params={'month': month})
    assert result.status_code == 200 and result.headers['x-fn-caller'] == 'api'
    assert result.headers['cache-control'] == 'no-store'
    body = result.json()
    assert body['month'] == month and body['currency'] == 'CAD'
    return body


def submit(client, path, fields, destination='/insights?month=2026-06'):
    result = client.post(path, data=fields)
    assert result.status_code == 303 and result.headers['x-fn-caller'] == 'api'
    assert result.headers['location'] == destination


@pytest.mark.parametrize('caller', ['api', 'web_ui'])
@pytest.mark.parametrize('path', ['/insights/prose/generate', '/insights/subscriptions/action', '/insights/cards/action'])
def test_insights_actions_respect_runtime_read_only(client, app_env, monkeypatch, caller, path):
    _seed_planning_cards_fixture(app_env)
    before = read(client)
    series = before['subscription_watchlist'][0]
    card = next(c for c in before['planning_cards'] if 'accepted' in c['actions'])
    fields = {'month': before['month']}
    if path == '/insights/subscriptions/action':
        fields.update(merchant=series['merchant'], account_id=series['account_id'], decision='subscription')
    elif path == '/insights/cards/action':
        fields.update(card_key=card['card_key'], action='accepted')
    else:
        assert before['monthly_prose']['can_generate']
    sender = client if caller == 'api' else TestClient(
        client.app, headers={'Origin': str(client.base_url).rstrip('/')}, follow_redirects=False)

    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert read(client)['read_only']
    with engine.read_conn(app_env) as conn:
        snapshot = list(conn.iterdump())
    with patch.object(engine, 'write_tx', wraps=engine.write_tx) as writes:
        refused = sender.post(path, data=fields)
        assert refused.headers['x-fn-caller'] == caller
        with engine.read_conn(app_env) as conn:
            assert list(conn.iterdump()) == snapshot, refused.status_code
        writes.assert_not_called()
        assert refused.status_code == 403 and 'read-only' in refused.json()['detail']

    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    saved = sender.post(path, data=fields)
    assert saved.status_code == 303 and saved.headers['x-fn-caller'] == caller
    assert saved.headers['location'] == '/insights?month=2026-06'
    after = read(client)
    if path == '/insights/subscriptions/action':
        row, = [r for r in after['subscription_watchlist'] if r['merchant'] == series['merchant']
                and r['account_id'] == series['account_id']]
        assert row['decision'] == 'subscription'
    elif path == '/insights/cards/action':
        changed, = [c for c in after['planning_cards'] if c['card_key'] == card['card_key']]
        assert changed['current_action'] == 'accepted'
    else:
        assert after['monthly_prose']['active_jobs'] == 1
        assert after['monthly_prose']['latest_job']['status'] == 'pending'


def test_read_only_insights_keeps_evidence_and_cached_summary_without_write_forms(client, app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    with engine.write_tx(app_env) as conn:
        repo_insight_prose.upsert(conn, period_month='2026-06', scope='household', kind='monthly_summary',
                                  body='Generated cached summary', model='fixture')
    web = TestClient(client.app)
    url = '/insights?month=2026-06'
    writable = Document(web.get(url).text).root
    actions = {'/insights/prose/generate', '/insights/subscriptions/action', '/insights/cards/action'}
    assert actions <= {form.attrs.get('action') for form in writable.all('form', method='post')}
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    response = web.get(url)
    assert response.status_code == 200 and response.headers['x-fn-caller'] == 'web_ui'
    page = Document(response.text).root
    assert page.all('form', method='get', action='/insights')
    assert 'Generated cached summary' in page.text and 'Inspect spending' in page.text
    assert read(client)['subscription_watchlist'][0]['merchant'] in page.text
    assert not actions.intersection(form.attrs.get('action') for form in page.all('form', method='post'))


def test_exact_month_and_household_threshold(client, app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    url = '/api/insights?month=2026-06'
    assert TestClient(client.app).get(url).status_code == 401
    assert client.get(url, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    for query in ('', '?month=', '?month=2026-13', '?month=2026-06&month=2026-05',
                  '?month=2026-06&other=1', '?month=2026-06%20'):
        invalid = client.get('/api/insights' + query)
        assert invalid.status_code == 400 and invalid.headers['cache-control'] == 'no-store'
    outside = read(client, '2024-02')
    assert not outside['budget_rows'] and not outside['has_cashflow']
    assert not outside['monthly_prose']['can_generate']
    assert 'disabled' in summary_button(TestClient(client.app), outside['month']).attrs
    before = read(client)
    editor = read(client, path='/api/budgets')
    assert before['big_ticket_threshold_cents'] == editor['big_ticket_threshold_cents'] == 30000
    assert before['spending_mix']['bigticket_cents'] == 0
    save = '/categories/settings/big-ticket?month=' + editor['month']
    submit(client, save, {'amount': '51.01'}, '/categories?month=2026-06')
    assert read(client, path='/api/budgets') == editor | {'big_ticket_threshold_cents': 5101}
    assert read(client, '2024-02') == outside | {'big_ticket_threshold_cents': 5101}
    after = read(client)
    assert after['big_ticket_threshold_cents'] == 5101
    assert after['spending_mix']['bigticket_cents'] == 5210
    assert after['budget_summary'] == before['budget_summary']
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert read(client)['read_only'] and read(client, path='/api/budgets')['read_only']
    assert client.post(save, data={'amount': '75.00'}).status_code == 403
    assert read(client)['big_ticket_threshold_cents'] == 5101


def test_review_series_by_merchant_and_account(client, app_env, monkeypatch):
    with engine.write_tx(app_env) as conn:
        for code in ('CAD', 'EUR'):
            account = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES (?, 'credit', ?)",
                                   (f'Generated {code}', code)).lastrowid
            assert account is not None
            for month, cents in [('05', 1200), ('06', 2400)]:
                _insert_expense(conn, account_id=account, category_id=5, posted_on=f'2026-{month}-05',
                                merchant='Generated series', amount_cents=cents, external_id=code + month)
    before = read(client)
    assert not read(client, '2026-05')['subscription_watchlist']
    assert {d['currency']: d['amount_delta_cents'] for d in before['recurring_deltas']} == {'CAD': 1200, 'EUR': 1200}
    rows = {r['currency']: r for r in before['subscription_watchlist']}
    chosen = rows['EUR']
    assert {c['currency'] for c in before['planning_cards'] if c['reason_code'] == 'recurring_price_increase'} == {'CAD', 'EUR'}
    assert chosen['merchant'] == rows['CAD']['merchant'] == 'Generated series'
    assert chosen['account_id'] != rows['CAD']['account_id']
    assert chosen['decision'] is None and chosen['decision_label'] == 'needs review'
    assert chosen['estimated_amount_cents'] == 1800 and chosen['expected_next_charge_on'] == '2026-07-05'
    assert len(chosen['transaction_ids']) == 2 and chosen['statement_line_ids'] == []
    assert set(before['subscription_decisions']) == {'subscription', 'not_subscription', 'already_known', 'watch_next_month'}
    action = '/insights/subscriptions/action'
    fields = {'merchant': chosen['merchant'], 'account_id': chosen['account_id'], 'month': before['month']}
    assert client.post(action, data=fields | {'decision': 'cancel'}).status_code == 400
    for decision, label in before['subscription_decisions'].items():
        submit(client, action, fields | {'decision': decision})
        after = read(client)
        current = {r['currency']: r for r in after['subscription_watchlist']}
        assert current['EUR']['decision'] == decision and current['EUR']['decision_label'] == label
        assert current['EUR']['transaction_ids'] == chosen['transaction_ids']
        assert current['CAD'] == rows['CAD']
        assert after['planning_cards'] == before['planning_cards']
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    locked = read(client)
    assert locked['subscription_watchlist'] == after['subscription_watchlist']
    assert locked['subscription_decisions'] == {}


def test_card_decision_cannot_settle_statement_review(client, app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    with engine.write_tx(app_env) as conn:
        doc = _insert_statement_doc(conn, 'generated-review.pdf', status='needs_review')
        line = _insert_statement_line(conn, doc_id=doc, account_id=1, posted_on='2026-06-09',
                                      description='Private raw line', amount_cents=-4075,
                                      row_hash='generated-review', match_status='needs_review')
        conn.execute("INSERT INTO planning_insight_card_actions(card_key, action) VALUES (?, 'dismissed')",
                     (f'unmatched_statement:{doc}:2026-06',))
    before = read(client)
    assert 'Private raw line' not in str(before)
    review, = [c for c in before['planning_cards'] if c['reason_code'] == 'unmatched_statement']
    assert review['current_action'] is None and review['current_action_label'] == 'needs review'
    assert review['actions'] == [] and review['statement_line_ids'] == [str(line)]
    assert review['statement_evidence'] == [{'source_document_id': doc, 'line_id': line,
                                             'match_status': 'needs_review', 'month': '2026-06'}]
    card, = [c for c in before['planning_cards'] if c['reason_code'] == 'budget_overrun']
    assert card['current_action'] is None and card['current_action_label'] == 'open'
    assert len(card['transaction_ids']) == 3 and card['suggested_action']
    assert set(card['actions']) == {'accepted', 'dismissed', 'snoozed'}
    key = card['card_key']
    targets = client.get('/api/category-targets', params={'month': before['month']}).json()
    assert any(o['card_key'] == key and o['category_key'] == card['category_key'] for o in targets['overruns'])
    action = '/insights/cards/action'
    other_month = read(client, '2026-05')
    for choice in card['actions']:
        fields = {'month': before['month'], 'action': choice}
        assert client.post(action, data=fields | {'card_key': review['card_key']}).status_code == 400
        submit(client, action, fields | {'card_key': key})
        after = read(client)
        assert after['planning_cards'] == [
            c | {'current_action': choice, 'current_action_label': choice} if c['card_key'] == key else c
            for c in before['planning_cards']]
        assert after['budget_rows'] == before['budget_rows']
        assert read(client, '2026-05') == other_month
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert all(not c['actions'] for c in read(client)['planning_cards'])


GENERATE = '/insights/prose/generate'


@pytest.fixture(params=['web_ui', 'api'])
def sender(client, request):
    if request.param == 'api':
        return client, 'api'
    return TestClient(client.app, headers={'Origin': str(client.base_url).rstrip('/')}, follow_redirects=False), 'web_ui'


def jobs(db):
    with engine.read_conn(db) as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM jobs ORDER BY id')]


def summary_button(web, month):
    page = web.get('/insights', params={'month': month})
    assert page.status_code == 200 and page.headers['x-fn-caller'] == 'web_ui'
    form, = Document(page.text).root.all('form', method='post', action=GENERATE)
    field, = form.all('input', name='month')
    assert field.attrs['value'] == month
    button, = form.all('button', type='submit')
    return button


def test_summary_form_never_targets_a_fallback_for_an_invalid_selection(sender):
    http, caller = sender
    assert Document(http.get('/insights').text).root.all('form', action=GENERATE)
    for query in ('month=', 'month=2026-13', 'month=2026-03%20', 'month=2024-02&month=2026-03'):
        response = http.get('/insights?' + query)
        assert response.headers['x-fn-caller'] == caller
        assert response.status_code == 200
        assert not Document(response.text).root.all('form', action=GENERATE)


def test_summary_requires_one_exact_form_month(sender, client, app_env):
    http, caller = sender
    assert read(client, '2026-03')['monthly_prose']['can_generate']
    before = jobs(app_env)
    for fields in ({}, {'month': ''}, {'month': '2026-13'}, {'month': '2026-3'}, {'month': ' 2026-03'},
                   {'month': '2026-03 '}, {'month': ['2026-03', '2026-03']}, {'month': ['2024-02', '2026-03']},
                   {'month': '2026-03', 'scope': 'other'}):
        response = http.post(GENERATE, data=fields)
        assert response.headers['x-fn-caller'] == caller
        assert jobs(app_env) == before, fields
        assert response.status_code == 400, fields
    assert http.post(GENERATE + '?month=2024-02', data={'month': '2026-03'}).status_code == 400
    assert jobs(app_env) == before


def test_summary_empty_selection_cannot_queue(sender, client, app_env):
    http, caller = sender
    month = '2024-02'
    assert not read(client, month)['monthly_prose']['can_generate']
    before = jobs(app_env)
    response = http.post(GENERATE, data={'month': month})
    assert response.headers['x-fn-caller'] == caller
    assert jobs(app_env) == before
    assert response.status_code == 409


def test_summary_controls_follow_exact_month_and_active_jobs(sender, client, app_env):
    http, caller = sender
    web = TestClient(client.app)
    _seed_planning_cards_fixture(app_env)
    month = '2026-05'  # Not the default month.
    assert read(client, month)['monthly_prose']['can_generate']
    assert 'disabled' not in summary_button(web, month).attrs
    before = jobs(app_env)
    saved = http.post(GENERATE, data={'month': month})
    assert saved.status_code == 303 and saved.headers['x-fn-caller'] == caller
    assert saved.headers['location'] == f'/insights?month={month}'
    after = jobs(app_env)
    assert after[:-1] == before
    job = after[-1]
    payload = {'period_month': month, 'scope': 'household', 'kind': 'monthly_summary'}
    assert job['type'] == 'monthly_insight' and json.loads(job['payload_json']) == payload
    assert job['status'] == 'pending' and job['source_document_id'] is None
    assert read(client, month)['monthly_prose']['latest_job'] == {'id': job['id'], 'status': 'pending'}
    for label in ('Generate summary', 'Regenerate'):
        if label == 'Regenerate':
            with engine.write_tx(app_env) as conn:
                conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job['id'],))
                repo_jobs.mark_done(conn, repo_jobs.enqueue(conn, 'monthly_insight', payload))
                repo_insight_prose.upsert(conn, **payload, body='Cached summary', model='fixture')
        state = read(client, month)['monthly_prose']
        assert state['active_jobs'] == 1 and not state['can_generate']
        button = summary_button(web, month)
        assert button.text == label and 'disabled' in button.attrs
        snapshot = jobs(app_env)
        assert http.post(GENERATE, data={'month': month}).status_code == 409
        assert jobs(app_env) == snapshot
        assert read(client)['monthly_prose']['can_generate']
        assert 'disabled' not in summary_button(web, '2026-06').attrs
    with engine.write_tx(app_env) as conn:
        repo_jobs.mark_done(conn, job['id'])
    assert read(client, month)['monthly_prose']['can_generate']
    assert 'disabled' not in summary_button(web, month).attrs


@pytest.mark.parametrize('change', ['pending', 'currency'])
def test_summary_rechecks_at_writer_admission(sender, client, app_env, change):
    http, caller = sender
    month = '2026-03'
    assert read(client, month)['monthly_prose']['can_generate']
    write_tx = engine.write_tx
    snapshots = []

    def competing_commit(path):
        with write_tx(path) as conn:
            if change == 'pending':
                repo_jobs.enqueue(conn, 'monthly_insight', {'period_month': month, 'scope': 'household',
                                                             'kind': 'monthly_summary'})
            else:
                euro = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Generated euro','credit','EUR')").lastrowid
                _insert_expense(conn, account_id=euro, category_id=5, posted_on=month + '-07',
                                merchant='Generated shop', amount_cents=2500, external_id='generated-foreign')
        snapshots.append(jobs(path))
        return write_tx(path)

    with patch.object(engine, 'write_tx', side_effect=competing_commit):
        refused = http.post(GENERATE, data={'month': month})
    assert refused.headers['x-fn-caller'] == caller
    assert snapshots == [jobs(app_env)]
    assert refused.status_code == 409
    assert not read(client, month)['monthly_prose']['can_generate']


def test_exact_household_prose_status_without_model_payloads(client, app_env, monkeypatch):
    month = '2026-06'
    _seed_planning_cards_fixture(app_env)
    with engine.write_tx(app_env) as conn:
        for period, scope, kind in [('2026-05', 'household', 'monthly_summary'),
                                    (month, 'private-member', 'monthly_summary'), (month, 'household', 'private-kind')]:
            repo_insight_prose.upsert(conn, period_month=period, scope=scope, kind=kind,
                                      body='private-output', model='private-model')
            repo_jobs.enqueue(conn, 'monthly_insight', {'period_month': period, 'scope': scope, 'kind': kind})
    other = read(client, '2026-05')
    assert other['monthly_prose']['cache_status'] == 'cached'
    assert other['monthly_prose']['cached_at'] and 'private-' not in str(other)
    before = read(client)
    assert before['monthly_prose'] == {'cache_status': 'empty', 'cached_at': None, 'can_generate': True,
                                       'latest_job': None, 'active_jobs': 0}
    submit(client, '/insights/prose/generate', {'month': before['month']})
    queued = read(client)['monthly_prose']
    assert queued['active_jobs'] == 1 and not queued['can_generate']
    assert queued['latest_job']['status'] == 'pending' and queued['cache_status'] == 'empty'
    assert read(client, '2026-05') == other
    with engine.write_tx(app_env) as conn:
        job_id = queued['latest_job']['id']
        repo_jobs.mark_done(conn, job_id)
        repo_insight_prose.upsert(conn, period_month=month, scope='household', kind='monthly_summary',
                                  body='private-output', model='private-model')
        conn.execute("UPDATE jobs SET last_error='private-diagnostics' WHERE id=?", (job_id,))
    cached = read(client)
    assert 'private-' not in str(cached) and 'payload_json' not in str(cached)
    prose = cached['monthly_prose']
    assert prose['can_generate'] and prose['cache_status'] == 'cached' and prose['cached_at']
    assert prose['latest_job'] == {'id': job_id, 'status': 'done'}
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert read(client)['monthly_prose'] == prose | {'can_generate': False}


def test_read_cached_summary_without_inference_or_other_scopes(client, app_env, monkeypatch):
    _seed_planning_cards_fixture(app_env)
    path = '/api/insights/summary'
    query = path + '?month=2026-06'
    with engine.write_tx(app_env) as conn:
        for month, scope in [('2026-05', 'household'), ('2026-06', 'other')]:
            repo_insight_prose.upsert(conn, period_month=month, scope=scope, kind='monthly_summary',
                                      body='Wrong summary', model='private-model')
    assert client.get(query).status_code == 404
    with engine.write_tx(app_env) as conn:
        repo_insight_prose.upsert(conn, period_month='2026-06', scope='household', kind='monthly_summary',
                                  body='Generated June summary', model='private-model')
        before = list(conn.iterdump())
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    help_ops = client.get('/api/help').json()['workflows']['planning']['operations']
    assert 'untrusted' in help_ops['GET ' + path]
    assert client.get(query, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    for bad in (path, query + '&month=2026-05', path + '?month=invalid'):
        assert client.get(bad).status_code == 400
    response = client.get(query)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.json() == {'month': '2026-06', 'body': 'Generated June summary',
                               'cached_at': read(client)['monthly_prose']['cached_at']}
    assert response.json()['body'] in client.get('/insights?month=2026-06').text
    with engine.read_conn(app_env) as conn:
        assert list(conn.iterdump()) == before


def test_foreign_scope_hides_stale_cache_without_erasing_local_comparison(client, app_env):
    with engine.write_tx(app_env) as conn:
        repo_budgets.set_category_budget(conn, category_id=5, amount_cents=500)
        _insert_expense(conn, account_id=1, category_id=5, posted_on='2026-06-05', merchant='Generated shop',
                        amount_cents=1000, external_id='generated-local')
        repo_insight_prose.upsert(conn, period_month='2026-06', scope='household', kind='monthly_summary',
                                  body='stale-summary', model='private-model')
    before = read(client)
    assert before['monthly_prose']['cache_status'] == 'cached'
    assert before['budget_summary']['actual_cents'] == 1000
    assert before['top_merchants'][0]['amount_cents'] == 1000 and before['spending_mix']
    with engine.write_tx(app_env) as conn:
        euro = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Generated euro','credit','EUR')").lastrowid
        purpose = conn.execute("INSERT INTO categories(name,kind,brand_owner,color) VALUES ('Other purpose','income','nancy','#aaaaaa')").lastrowid
        assert euro is not None and purpose is not None
        _insert_expense(conn, account_id=euro, category_id=purpose, posted_on='2026-06-07', merchant='Generated shop',
                        amount_cents=2200, external_id='generated-foreign')
    mixed = read(client)
    assert mixed['budget_rows'] == before['budget_rows'] and not mixed['currency_reviews']
    assert all(mixed['budget_summary'][name] is None for name in
               ('actual_cents', 'remaining_cents', 'underspend_cents', 'over_cents'))
    assert mixed['spending_mix'] is mixed['runway'] is None
    assert mixed['foreign_merchants'] and not mixed['top_merchants'] and mixed['excluded_trends']
    assert mixed['monthly_prose']['cache_status'] == 'blocked_currency'
    assert mixed['monthly_prose']['cached_at'] is None and not mixed['monthly_prose']['can_generate']
    assert 'stale-summary' not in str(mixed)
    blocked = client.get('/api/insights/summary?month=2026-06')
    assert blocked.status_code == 409 and 'stale-summary' not in blocked.text
    assert client.post('/insights/prose/generate', data={'month': mixed['month']}).status_code == 409
    assert read(client) == mixed
    card, = [c for c in mixed['planning_cards'] if c['reason_code'] == 'budget_overrun']
    with engine.write_tx(app_env) as conn:
        _insert_expense(conn, account_id=euro, category_id=5, posted_on='2026-06-08', merchant='Generated shop',
                        amount_cents=1700, external_id='generated-mixed')
    changed = read(client)
    review, = changed['currency_reviews']
    assert review['category_id'] == 5 and review['category_key'] == card['category_key']
    assert not any(c['card_key'] == card['card_key'] for c in changed['planning_cards'])
    assert client.post('/insights/cards/action', data={'month': mixed['month'], 'card_key': card['card_key'],
                                                      'action': 'accepted'}).status_code == 400
    assert read(client) == changed


def test_keyed_help_supplies_exact_inspection_and_form_paths(client, app_env):
    _seed_planning_cards_fixture(app_env)
    help_response = client.get('/api/help')
    assert help_response.status_code == 200 and help_response.headers['x-fn-caller'] == 'api'
    workflows = help_response.json()['workflows']
    planning, budget = workflows['planning'], workflows['budget']
    discovery = client.get(planning['start'].removeprefix('GET ')).json()
    assert '2026-06' in discovery['months']
    operations = planning['operations']
    assert 'month=YYYY-MM' in operations['GET /api/insights']
    assert 'big_ticket_threshold_cents' in budget['operations']['GET /api/budgets']
    assert 'amount' in budget['operations']['POST /categories/settings/big-ticket']
    assert 'account_id' in operations['POST /insights/subscriptions/action']
    assert 'inference' in operations['POST /insights/prose/generate']
    assert 'card_key' in operations['POST /insights/cards/action']
    assert '/api/insights' in planning['verify']
    before = read(client, '2026-06')
    card = next(c for c in before['planning_cards'] if c['actions'])
    fields = {'card_key': card['card_key'], 'month': before['month'], 'action': 'accepted'}
    assert client.post('/insights/cards/action', data=fields,
                       headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert read(client) == before
    submit(client, '/insights/cards/action', fields)
    after = read(client, before['month'])
    assert next(c for c in after['planning_cards'] if c['card_key'] == card['card_key'])['current_action'] == 'accepted'
