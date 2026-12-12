"""Keyed reconciliation from served instructions, without UI parsing or a worker."""
from __future__ import annotations

import pytest

from app.config import get_settings
from app.db import engine, repo_close
from tests.test_recon_read_only import MONTH, _manual_purchase, _prepare_action, _snapshot, real_recon as real_recon


@pytest.fixture
def agent(real_recon, monkeypatch):
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    client = real_recon.client
    client.follow_redirects = False
    client.headers['Authorization'] = 'Bearer generated-recon-key'
    guide = client.get('/api/help').json()['workflows']
    start = guide['reconcile']['start']
    assert start == guide['positive_flows']['start'] == 'GET /api/reconcile/decisions'
    assert 'GET /api/reconcile/lines/{line_id}' in guide['reconcile']['operations']
    return client, start.removeprefix('GET ') + '?month=' + MONTH


def _get(client, url, status=200):
    response = client.get(url)
    assert response.status_code == status
    assert response.headers['x-fn-caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    return response.json()


def _post(client, action, **choices):
    response = client.post(action['path'], data={**action['fields'], **choices})
    assert response.headers['x-fn-caller'] == 'api'
    assert response.status_code == 303
    assert response.headers['location'] == f'/recon?month={MONTH}'


def test_discover_confirm_and_read_back_exact_line(agent, real_recon):
    client, queue = agent
    line_id = real_recon.lines['negative']
    with engine.write_tx(real_recon.path) as conn:
        txn, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
    before = _snapshot(real_recon.path)
    result = _get(client, queue)
    assert result['month'] == MONTH
    item = next(i for i in result['review_items'] if i['line']['id'] == line_id)
    assert item['line']['amount_cents'] == -2500
    assert item['line']['currency'] == 'CAD'
    assert item['line']['source_document_id'] == real_recon.docs['negative']
    assert item['readback'] == f'/api/reconcile/lines/{line_id}?month={MONTH}'
    candidate, = item['candidates']
    assert candidate['transaction_id'] == txn
    assert candidate['amount_cents'] == -2500
    assert candidate['account_id'] == real_recon.account
    assert candidate['posted_on'] == '2026-06-19'
    assert candidate['confirm']['fields']['transaction_id'] == txn
    assert 'purchase' in item['actions']['promote']['flow_kinds']
    assert 'income' not in item['actions']['promote']['flow_kinds']
    assert _get(client, item['readback'])['in_match_review'] is True
    assert _snapshot(real_recon.path) == before
    _post(client, candidate['confirm'])
    saved = _get(client, item['readback'])
    assert saved['line']['match_status'] == 'matched'
    assert saved['line']['matched_transaction_id'] == txn
    assert saved['line']['match_method'] == 'manual'
    assert not saved['in_match_review'] and saved['actions'] == {} and saved['candidates'] == []
    assert saved['transaction']['transaction_id'] == txn
    assert saved['transaction']['recon_status'] == 'cleared'
    assert saved['transaction']['flow_kind'] == 'purchase'
    ledger = client.get(saved['transaction']['href'])
    assert ledger.status_code == 200 and ledger.headers['x-fn-caller'] == 'api'
    assert [s['amount_cents'] for s in ledger.json()['splits']] == [-2500]
    assert line_id not in [i['line']['id'] for i in _get(client, queue)['review_items']]
    assert client.post(item['actions']['ignore']['path'], data=item['actions']['ignore']['fields']).status_code == 409
    assert _get(client, item['readback']) == saved


def test_positive_flow_recovery_pair_suppression_and_exact_undo(agent, real_recon):
    client, queue = agent
    with engine.write_tx(real_recon.path) as conn:
        purchase, category = _manual_purchase(conn, real_recon.account)
    data = _get(client, queue)
    line_id = real_recon.lines['positive']
    credit = next(i for i in data['review_items'] if i['line']['id'] == line_id)
    assert credit['actions']['promote']['flow_kinds'] == ['unknown']
    assert 'ignore' not in credit['actions']
    intake, = data['positive_flow_intake']
    assert intake['line']['statement_line_id'] == line_id
    assert intake['recoverable'] and intake['readback'] == credit['readback']
    recover = intake['actions']['recover']
    _post(client, recover, reason='Generated posted credit')
    _post(client, recover, reason='Generated posted credit')
    saved = _get(client, intake['readback'])
    assert saved['line']['match_status'] == 'promoted'
    assert saved['transaction']['flow_kind'] == 'unknown'

    def review():
        row, = _get(client, queue)['positive_flow_reviews']
        assert row['subject']['transaction_id'] == saved['transaction']['transaction_id']
        return row

    def refund():
        return next(p for p in review()['proposals'] if p['proposed_flow_kind'] == 'refund')

    proposal = refund()
    assert proposal['candidate_transaction_id'] == purchase
    assert proposal['requires_allocation']
    assert proposal['allocation_options'][0]['category_id'] == category
    assert proposal['projected_effect_cents'] == 10000
    reject = proposal['actions']['reject']
    assert reject['fields']['proposal_key'] == proposal['proposal_key']
    assert reject['fields']['operation_key'].endswith(':reject')
    _post(client, reject, reason='Generated rejection')
    suppressed = refund()
    assert suppressed['state'] == 'suppressed' and set(suppressed['actions']) == {'restore'}
    _post(client, suppressed['actions']['restore'], reason='Generated restore')
    pair = refund()['actions']['accept-pair']
    before = _snapshot(real_recon.path)
    stale = client.post(pair['path'], data={**pair['fields'], 'reason': 'Generated stale decision',
                                           'evidence_fingerprint': '0' * 64, 'selected_category_id': category})
    assert stale.status_code == 303 and 'notice=' in stale.headers['location']
    assert _snapshot(real_recon.path) == before
    _post(client, pair, selected_category_id=category, reason='Generated explicit refund')
    accepted = review()['acceptance']
    assert accepted['selected_category']['id'] == category
    assert accepted['relationship_kind'] == 'refund_of' and accepted['accepted_relationship_id']
    assert _get(client, credit['readback'])['transaction']['flow_kind'] == 'refund'
    undo = accepted['actions']['undo']
    assert undo['path'] == f"/recon/positive/acceptance/{accepted['event_id']}/undo"
    assert undo['fields']['evidence_fingerprint'] == accepted['undo_fingerprint']
    _post(client, undo, reason='Generated exact undo')
    assert review()['acceptance'] is None
    assert _get(client, credit['readback'])['transaction']['flow_kind'] == 'unknown'


def test_auth_scope_and_coverage_contract(agent, real_recon):
    client, queue = agent
    line = real_recon.lines['negative']
    doc = real_recon.docs['negative']
    before = _snapshot(real_recon.path)
    for path in [queue.split('?')[0], f'/api/reconcile/lines/{line}']:
        url = f'{path}?month={MONTH}'
        token = client.headers.pop('Authorization')
        assert client.get(url).status_code == 401
        assert client.get(url, headers={'Authorization': 'Bearer wrong'}).status_code == 401
        client.headers['Authorization'] = token
        for suffix in ['', '?month=', '?month=2026-13', '?month=2026-5',
                       f'?month=2026-05&month={MONTH}', f'?month={MONTH}&doc_id=1']:
            _get(client, path + suffix, 422)
    for invalid in ('0', '1.0', '9223372036854775808'):
        _get(client, f'/api/reconcile/lines/{invalid}?month={MONTH}', 422)
    _get(client, f'/api/reconcile/lines/{line}?month=2026-05', 404)
    _get(client, f'/api/reconcile/lines/900000?month={MONTH}', 404)
    coverage = client.get(f'/api/reconcile?doc_id={doc}').json()
    assert set(coverage) == {'doc_id', 'document', 'statement_lines'}
    assert coverage['doc_id'] == doc
    result = _get(client, queue)
    assert not any(k in str(result) for k in ('storage_ref', 'external_id', 'row_hash', 'locator_json'))
    assert not real_recon.admissions and _snapshot(real_recon.path) == before


def test_unmatched_evidence_and_whole_document_scope(agent, real_recon):
    client, queue = agent
    doc = real_recon.docs['negative']
    line = real_recon.lines['negative']
    with engine.write_tx(real_recon.path) as conn:
        conn.execute("UPDATE statement_lines SET posted_on='2026-05-30', match_status='unmatched' WHERE id=?", (line,))
        other = conn.execute('''INSERT INTO statement_lines(source_document_id, account_id, posted_on,
            raw_description, norm_merchant, amount_cents, currency, statement_period, row_hash, match_status)
            VALUES (?, ?, '2026-06-01', 'Other period', 'OTHER', -500, 'CAD', '2026-05', 'other', 'needs_review')''',
            (doc, real_recon.account)).lastrowid
        conn.execute('UPDATE statement_lines SET is_pending=1 WHERE id=?', (real_recon.lines['positive'],))
    result = _get(client, queue)
    assert 'Other period' not in str(result)
    credit, = result['review_items']
    assert credit['line']['is_pending'] and not credit['actions']
    intake, = result['positive_flow_intake']
    assert not intake['recoverable'] and intake['blockers'] and not intake['actions']
    document = next(d for d in result['documents'] if d['id'] == doc)
    assert document['counts'] == {'unmatched': 1}
    scope = document['whole_document']
    assert scope['months'] == scope['posting_months'] == ['2026-05', MONTH]
    assert scope['line_count'] == 2 and set(scope['actions']) == {'rerun', 'unreconcile'}
    ref, = document['lines']
    assert ref['line_id'] == line
    evidence = _get(client, ref['readback'])
    assert evidence['line']['posted_on'] == '2026-05-30'
    assert evidence['line']['match_status'] == 'unmatched'
    assert not evidence['in_match_review'] and not evidence['actions'] and not evidence['candidates']
    _get(client, ref['readback'].replace(MONTH, '2026-05'), 404)
    _get(client, f'/api/reconcile/lines/{other}?month={MONTH}', 404)
    may = _get(client, queue.replace(MONTH, '2026-05'))
    assert [r['line']['id'] for r in may['review_items']] == [other]
    assert f'id="statement-doc-{doc}"' in client.get(f'/recon?month={MONTH}').text
    with engine.write_tx(real_recon.path) as conn:
        repo_close.mark_closed(conn, '2026-05', reason='Generated other period')
    locked = next(d for d in _get(client, queue)['documents'] if d['id'] == doc)
    assert not locked['whole_document']['actions']
    before = _snapshot(real_recon.path)
    for action in scope['actions'].values():
        assert client.post(action['path'], data=action['fields']).status_code == 409
        assert _snapshot(real_recon.path) == before


def test_stale_read_only_and_closed_month_refuse_real_decision(agent, real_recon, monkeypatch):
    client, queue = agent
    line = real_recon.lines['negative']
    url = f'/api/reconcile/lines/{line}?month={MONTH}'
    form = _get(client, url)['actions']['promote']
    fields = {**form['fields'], 'flow_kind': 'purchase'}
    assert fields['expected_revision'] == _get(client, url)['line']['review_revision']
    before = _snapshot(real_recon.path)
    stale = {**fields, 'expected_revision': int(fields['expected_revision']) + 1}
    assert client.post(form['path'], data=stale).status_code == 409
    assert _snapshot(real_recon.path) == before
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert _get(client, url)['read_only'] and not _get(client, url)['actions']
    assert not _get(client, queue)['positive_flow_intake'][0]['actions']
    assert client.post(form['path'], data=fields).status_code == 403
    assert _snapshot(real_recon.path) == before
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    with engine.write_tx(real_recon.path) as conn:
        repo_close.mark_closed(conn, MONTH, reason='Generated locked period')
    before = _snapshot(real_recon.path)
    assert _get(client, queue)['locked'] and not _get(client, url)['actions']
    assert client.post(form['path'], data=fields).status_code == 409
    assert _snapshot(real_recon.path) == before


def test_account_choices_feed_existing_assignment(agent, real_recon):
    client, queue = agent
    _prepare_action(real_recon, 'assign')
    state = _get(client, queue)
    doc, = [d for d in state['documents'] if d['needs_account']]
    account, = state['accounts']
    assert account['id'] == real_recon.account
    action = doc['whole_document']['actions']['assign-account']
    response = client.post(action['path'], data={**action['fields'], 'account_id': account['id']})
    assert response.status_code == 303 and response.headers['location'] == f"/review/statement/{doc['id']}"
    assert _get(client, doc['lines'][0]['readback'])['line']['account_id'] == account['id']
    with engine.write_tx(real_recon.path) as conn:
        other = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('Other','credit','CAD')").lastrowid
    _refused(client, action['path'], {**action['fields'], 'account_id': other}, real_recon)
    _refused(client, action['path'], {'month': MONTH, 'account_id': other}, real_recon)


def test_active_expectation_owns_line_readback_and_excluded_lines_are_absent(agent, real_recon):
    from tests.test_statement_workflow import _attach_and_review, _required_policy

    client, queue = agent
    line = real_recon.lines['negative']
    excluded = real_recon.lines['positive']
    with engine.write_tx(real_recon.path) as conn:
        _required_policy(conn, real_recon.account)
        _attach_and_review(conn, real_recon.docs['negative'])
        conn.execute("UPDATE statement_lines SET statement_period='2026-05' WHERE id=?", (line,))
        conn.execute("UPDATE statement_lines SET review_disposition='excluded' WHERE id=?", (excluded,))
    result = _get(client, queue)
    item, = result['review_items']
    assert not result['positive_flow_intake']
    assert item['line']['id'] == line and item['line']['statement_period'] == '2026-05'
    assert _get(client, item['readback'])['month'] == MONTH
    _get(client, f'/api/reconcile/lines/{excluded}?month={MONTH}', 404)
    _get(client, item['readback'].replace(MONTH, '2026-05'), 404)
    assert not item['actions']  # conflicting declared period, not permission to reconcile
    assert client.post(f'/recon/line/{line}/ignore', data={'month': MONTH}).status_code == 409
    with engine.write_tx(real_recon.path) as conn:
        conn.execute("UPDATE statement_lines SET statement_period='' WHERE id=?", (line,))
    item = _get(client, item['readback'])
    _post(client, item['actions']['ignore'])
    assert _get(client, item['readback'])['line']['match_status'] == 'ignored'


def test_preserved_acceptance_after_document_unreconcile(agent, real_recon):
    client, queue = agent
    line = real_recon.lines['positive']
    readback = f'/api/reconcile/lines/{line}?month={MONTH}'
    action = _get(client, readback)['actions']['promote']
    _post(client, action, flow_kind='unknown')
    review, = _get(client, queue)['positive_flow_reviews']
    choice = next(p for p in review['proposals'] if p['proposed_flow_kind'] == 'interest')
    _post(client, choice['actions']['accept-classification'], reason='Generated statement interest')
    state = _get(client, queue)
    acceptance = state['positive_flow_reviews'][0]['acceptance']
    assert _get(client, readback)['transaction']['flow_kind'] == 'interest'
    doc = next(d for d in state['documents'] if d['id'] == real_recon.docs['positive'])
    _post(client, doc['whole_document']['actions']['unreconcile'])
    detached = _get(client, readback)
    assert detached['line']['match_status'] == 'unmatched'
    assert detached['transaction'] is None and not detached['actions']
    resolved, = _get(client, queue)['positive_flow_reviews']
    assert resolved['acceptance']['event_id'] == acceptance['event_id']
    assert resolved['subject']['transaction_id'] == review['subject']['transaction_id']
    _post(client, resolved['acceptance']['actions']['undo'], reason='Generated undo after detach')
    assert not _get(client, queue)['positive_flow_reviews']
    txn = client.get(f"/api/finance/transactions/{review['subject']['transaction_id']}").json()
    assert txn['flow_kind'] == 'unknown' and txn['recon_status'] == 'uncleared'


def _browser_forms(web):
    from tests.test_design_evidence import Forms

    response = web.get(f'/recon?month={MONTH}')
    assert response.status_code == 200 and response.headers['x-fn-caller'] == 'web_ui'
    return {f['action']: {k: v['value'] for k, v in f['fields'].items() if v.get('type') == 'hidden'}
            for f in Forms(response.text).forms if f['method'] == 'post'}


@pytest.fixture
def browser(agent, real_recon):
    from fastapi.testclient import TestClient

    web = TestClient(real_recon.app, follow_redirects=False)
    try:
        yield web
    finally:
        web.close()


def _refused(client, path, fields, state):
    before = _snapshot(state.path)
    response = client.post(path, data=fields)
    assert (response.status_code, _snapshot(state.path) == before) == (409, True)


@pytest.mark.parametrize('change', ['edit', 'round_trip', 'reuse', 'split'])
def test_held_confirmation_follows_reviewed_purchase(agent, browser, real_recon, change):
    client, queue = agent
    line = real_recon.lines['negative']
    with engine.write_tx(real_recon.path) as conn:
        txn, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
    item = next(i for i in _get(client, queue)['review_items'] if i['line']['id'] == line)
    candidate, = item['candidates']
    action = candidate['confirm']
    path = action['path']
    held = _browser_forms(browser)[path]
    assert held == {k: str(v) for k, v in action['fields'].items()}
    with engine.write_tx(real_recon.path) as conn:
        if change == 'reuse':
            # Reinsert identical bytes under the same IDs, including timestamps.
            row = conn.execute('SELECT * FROM transactions WHERE id=?', (txn,)).fetchone()
            split = conn.execute('SELECT * FROM transaction_splits WHERE transaction_id=?', (txn,)).fetchone()
            conn.execute('DELETE FROM transactions WHERE id=?', (txn,))
            for table, values in [('transactions', row), ('transaction_splits', split)]:
                conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", tuple(values))
        elif change == 'split':
            conn.execute("UPDATE transaction_splits SET memo='Different split' WHERE transaction_id=?", (txn,))
        else:
            conn.execute("UPDATE transactions SET counterparty='Other shop', description='Different purchase' "
                         "WHERE id=?", (txn,))
            if change == 'round_trip':
                conn.execute('UPDATE transactions SET counterparty=?, description=? WHERE id=?',
                             (candidate['counterparty'], candidate['description'], txn))
    current = _get(client, item['readback'])
    assert current['line'] == item['line']
    fresh, = current['candidates']
    assert fresh['transaction_id'] == txn and fresh['confirm']
    _refused(client, path, action['fields'], real_recon)
    _refused(browser, path, held, real_recon)
    assert fresh['confirm']['fields']['candidate_pin'] != held['candidate_pin']
    _post(client, fresh['confirm'])
    saved = _get(client, item['readback'])
    assert saved['line']['matched_transaction_id'] == txn
    assert saved['transaction']['recon_status'] == 'cleared'
    assert saved['transaction']['counterparty'] == fresh['counterparty']
    with engine.read_conn(real_recon.path) as conn:
        assert conn.execute("SELECT count(*) FROM merchant_resolution_events WHERE provenance_kind='manual_match' "
                            "AND statement_line_id=? AND transaction_id=?", (line, txn)).fetchone()[0] == 1


def test_confirm_requires_one_complete_selected_candidate(agent, browser, real_recon):
    client, _ = agent
    line = real_recon.lines['negative']
    url = f'/api/reconcile/lines/{line}?month={MONTH}'
    with engine.write_tx(real_recon.path) as conn:
        first, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
        conn.execute("UPDATE transactions SET external_id='other' WHERE id=?", (first,))
        second, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
    offers = {c['transaction_id']: c['confirm'] for c in _get(client, url)['candidates']}
    path, fields = offers[first]['path'], offers[first]['fields']
    for caller in (client, browser):
        _refused(caller, path, {'month': MONTH, 'transaction_id': first}, real_recon)
        for key in ('expected_revision', 'candidate_pin'):
            _refused(caller, path, {k: v for k, v in fields.items() if k != key}, real_recon)
        _refused(caller, path, {**fields, 'transaction_id': second}, real_recon)
        _refused(caller, path, {**fields, 'candidate_pin': ''}, real_recon)
        for key in fields:
            before = _snapshot(real_recon.path)
            repeated = {**fields, key: ['wrong', fields[key]]}
            assert caller.post(path, data=repeated).status_code == 422
            assert _snapshot(real_recon.path) == before
    # Editing another possible match must not retire the reviewed selection.
    with engine.write_tx(real_recon.path) as conn:
        conn.execute("UPDATE transactions SET description='Another purchase' WHERE id=?", (first,))
    _post(client, offers[second])
    assert _get(client, url)['line']['matched_transaction_id'] == second


@pytest.mark.parametrize('operation', ['promote', 'confirm'])
def test_pending_debit_is_evidence_not_booking(agent, browser, real_recon, operation):
    client, queue = agent
    line = real_recon.lines['negative']
    with engine.write_tx(real_recon.path) as conn:
        txn, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
        conn.execute('UPDATE statement_lines SET is_pending=1 WHERE id=?', (line,))
    item = next(i for i in _get(client, queue)['review_items'] if i['line']['id'] == line)
    for view in (item, _get(client, item['readback'])):
        assert view['in_match_review'] and view['line']['is_pending']
        assert set(view['actions']) == {'ignore'}
        assert view['candidates'][0]['confirm'] is None
    path = f'/recon/line/{line}/{operation}'
    fields = {'month': MONTH, 'expected_revision': item['line']['review_revision']}
    fields.update({'flow_kind': 'purchase'} if operation == 'promote' else {'transaction_id': txn})
    for caller in (client, browser):
        _refused(caller, path, fields, real_recon)
        _refused(caller, path, {k: v for k, v in fields.items() if k != 'expected_revision'}, real_recon)
    forms = _browser_forms(browser)
    assert path not in forms
    ignore = item['actions']['ignore']
    assert browser.post(ignore['path'], data=forms[ignore['path']]).status_code == 303
    saved = _get(client, item['readback'])
    assert saved['line']['match_status'] == 'ignored' and saved['transaction'] is None


@pytest.mark.parametrize('currency,active', [('USD', 1), ('CAD', 0)])
def test_booking_rechecks_active_home_currency_account(agent, browser, real_recon, currency, active):
    client, _ = agent
    line = real_recon.lines['negative']
    url = f'/api/reconcile/lines/{line}?month={MONTH}'
    with engine.write_tx(real_recon.path) as conn:
        _manual_purchase(conn, real_recon.account, amount=-2500)
    held = _get(client, url)
    with engine.write_tx(real_recon.path) as conn:
        conn.execute('UPDATE accounts SET currency=?, is_active=? WHERE id=?',
                     (currency, active, real_recon.account))
    live = _get(client, url)
    assert set(live['actions']) == {'ignore'} and live['candidates'][0]['confirm'] is None
    forms = _browser_forms(browser)
    for action in (held['actions']['promote'], held['candidates'][0]['confirm']):
        assert action['path'] not in forms
        _refused(client, action['path'], action['fields'], real_recon)


def test_pending_debit_has_no_booking_forms_or_manual_apply(browser, real_recon):
    from app.reconcile import apply

    line = real_recon.lines['negative']
    with engine.write_tx(real_recon.path) as conn:
        txn, _ = _manual_purchase(conn, real_recon.account, amount=-2500)
        conn.execute('UPDATE statement_lines SET is_pending=1 WHERE id=?', (line,))
    forms = _browser_forms(browser)
    assert {p for p in forms if p.startswith(f'/recon/line/{line}/')} == {f'/recon/line/{line}/ignore'}
    before = _snapshot(real_recon.path)
    with engine.write_tx(real_recon.path) as conn:
        with pytest.raises(ValueError, match='pending'):
            apply.promote_line(conn, line)
        with pytest.raises(ValueError, match='pending'):
            apply.confirm_match(conn, line, txn)
    assert _snapshot(real_recon.path) == before


@pytest.mark.parametrize('operation', ['confirm', 'promote', 'ignore'])
def test_edited_line_refuses_held_form_even_after_requeue(agent, browser, real_recon, operation):
    from app.db import repo_statement_reviews, repo_statements
    from tests.test_recon_ui import _enroll_statement_review

    client, _ = agent
    line, doc = real_recon.lines['negative'], real_recon.docs['negative']
    _enroll_statement_review(doc, account_id=real_recon.account, period=MONTH)
    with engine.write_tx(real_recon.path) as conn:
        _manual_purchase(conn, real_recon.account, amount=-2500)
    url = f'/api/reconcile/lines/{line}?month={MONTH}'
    item = _get(client, url)
    action = item['candidates'][0]['confirm'] if operation == 'confirm' else item['actions'][operation]
    path = action['path']
    held = _browser_forms(browser)[path]
    choice = {'flow_kind': 'purchase'} if operation == 'promote' else {}
    with engine.write_tx(real_recon.path) as conn:
        review = repo_statement_reviews.get_for_document(conn, doc)
        edited = repo_statement_reviews.correct_row(
            conn, line, expected_review_revision=review['revision'],
            expected_line_revision=item['line']['review_revision'], actor='test:review',
            reason='Generated correction', source_page=1, posted_on='2026-06-20',
            description='Corrected purchase', amount_cents=-2500, currency='CAD',
            balance_cents=None, is_pending=False,
        )
    assert edited['match_status'] == 'unmatched'
    _refused(browser, path, {**held, **choice}, real_recon)
    assert held == {k: str(v) for k, v in action['fields'].items()}
    current = {**held, **choice, 'expected_revision': edited['review_revision']}
    _refused(client, path, current, real_recon)  # correct revision but outside match review
    assert not _get(client, url)['actions']
    with engine.write_tx(real_recon.path) as conn:
        repo_statements.set_match(conn, line, status='needs_review')
    for caller in (browser, client):
        _refused(caller, path, {**held, **choice}, real_recon)
        _refused(caller, path, {k: v for k, v in current.items() if k != 'expected_revision'}, real_recon)
    fresh = _browser_forms(browser)[path]
    assert int(fresh['expected_revision']) == edited['review_revision']
    assert browser.post(path, data={**fresh, **choice}).status_code == 303
    assert _get(client, url)['line']['match_status'] == {
        'confirm': 'matched', 'promote': 'promoted', 'ignore': 'ignored',
    }[operation]


def test_unreconcile_and_worker_rerun_retire_held_decisions(agent, browser, real_recon):
    from app.db import repo_jobs
    from app.workers.handlers import handle_job

    client, queue = agent
    line, doc = real_recon.lines['negative'], real_recon.docs['negative']
    url = f'/api/reconcile/lines/{line}?month={MONTH}'
    action = _get(client, url)['actions']['ignore']
    path = action['path']
    held = _browser_forms(browser)[path]
    assert browser.post(path, data=held).status_code == 303
    assert _get(client, url)['line']['match_status'] == 'ignored'
    for operation in ('unreconcile', 'rerun'):
        document = next(d for d in _get(client, queue)['documents'] if d['id'] == doc)
        _post(client, document['whole_document']['actions'][operation])
    assert _get(client, url)['line']['match_status'] == 'unmatched'
    with engine.write_tx(real_recon.path) as conn:
        job = repo_jobs.claim_next(conn)
    assert job['source_document_id'] == doc and job['type'] == 'reconcile_document'
    assert handle_job(real_recon.path, job, llm=None)['needs_review'] == 1
    with engine.write_tx(real_recon.path) as conn:
        repo_jobs.mark_done(conn, job['id'])
    current = _get(client, url)
    assert current['line']['match_status'] == 'needs_review'
    assert current['line']['review_revision'] == action['fields']['expected_revision'] + 1
    _refused(client, path, action['fields'], real_recon)
    _refused(browser, path, held, real_recon)
    _refused(browser, path, {'month': MONTH}, real_recon)
    fresh = _browser_forms(browser)[path]
    assert int(fresh['expected_revision']) == current['line']['review_revision']
    assert browser.post(path, data=fresh).status_code == 303
    assert _get(client, url)['line']['match_status'] == 'ignored'


def test_assign_only_unassigned_document_at_advertised_revision(agent, browser, real_recon):
    from app.db import repo_statement_reviews

    client, queue = agent
    path, _ = _prepare_action(real_recon, 'assign')
    doc = real_recon.docs['negative']
    with engine.write_tx(real_recon.path) as conn:
        other = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES ('B','chequing','CAD')").lastrowid

    def document():
        return next(d for d in _get(client, queue)['documents'] if d['id'] == doc)

    held = document()['whole_document']['actions']['assign-account']['fields']
    old_form = _browser_forms(browser)[path]
    with engine.write_tx(real_recon.path) as conn:
        review = repo_statement_reviews.get_for_document(conn, doc)
        updated = repo_statement_reviews.update_metadata(
            conn, review['id'], expected_revision=review['revision'], actor='test:review',
            reason='Generated correction', source_page=1, values={'declared_row_count': 1},
        )
    _refused(browser, path, {**old_form, 'account_id': other}, real_recon)
    _refused(client, path, {**held, 'account_id': other}, real_recon)
    _refused(client, path, {'month': MONTH, 'account_id': other}, real_recon)
    fields = document()['whole_document']['actions']['assign-account']['fields']
    assert fields == {'month': MONTH, 'expected_revision': updated['revision']}
    assert _browser_forms(browser)[path] == {k: str(v) for k, v in fields.items()}
    assert browser.post(path, data={**fields, 'account_id': real_recon.account}).status_code == 303
    _refused(client, path, {**fields, 'account_id': other}, real_recon)
    _refused(browser, path, {**fields, 'account_id': other, 'expected_revision': updated['revision'] + 1}, real_recon)
    assert path not in _browser_forms(browser) and 'assign-account' not in document()['whole_document']['actions']
    assert _get(client, document()['lines'][0]['readback'])['line']['account_id'] == real_recon.account
