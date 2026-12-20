"""Display labels on generated postings, never new ledger or human decisions."""
import hashlib
import json
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.api import finance
from app.web.app import create_app
from app.config import get_settings
from app.db import engine, migrate, repo_merchant_knowledge as knowledge, repo_period_policy as periods
from app.reporting import posted
from app.reporting.enrichment import apply_labels
from tests.month_case import FEB, JAN, LINES, bank_row, banking, reader, seed
from tests.test_automatic_intake import detail
from tests.test_intake_links import ingest, observation


def _path(txn):
    return f'/api/finance/transactions/{txn}/metadata'


def _client():
    app = create_app()
    return TestClient(app, headers={'Authorization': f'Bearer {get_settings().api_token}'})


def _example(seed, txn, category='Groceries', *, broad=False):
    with engine.write_tx(seed.db) as conn:
        periods.guard_transaction_write(conn, txn)
        category_id = conn.execute('SELECT id FROM categories WHERE name=?', (category,)).fetchone()[0]
        [split] = conn.execute('SELECT id FROM transaction_splits WHERE transaction_id=?', (txn,))
        conn.execute('UPDATE transaction_splits SET category_id=? WHERE id=?', (category_id, split[0]))
        scope = knowledge.scope_for(conn) if broad else knowledge.scope_for_transaction(conn, txn)
        args: dict = dict(descriptor='GENERATED MARKET', scope=scope, actor='operator:test',
                    reason='Generated household example', evidence=knowledge.Evidence(
                        transaction_id=txn, transaction_split_id=split[0]))
        merchant = knowledge.confirm_merchant(conn, **args, canonical_name='Generated Market',
                                               operation_key=f'example:{txn}:merchant')
        expense = knowledge.confirm_category(conn, **args, category_id=category_id,
                                             operation_key=f'example:{txn}:category')
    return category_id, [merchant, expense]


def _inspect(client, txn):
    response = client.get(_path(txn))
    assert response.status_code == 200, response.text
    assert response.headers['X-FN-Caller'] == 'api'
    assert response.headers['Cache-Control'] == 'no-store'
    return response.json()


def _command(state, key='generated:labels'):
    return dict(operation_key=key, action='set', expected_revision=state['revision'],
                split_id=state['splits'][0]['id'], **state['offer'])


def _facts(seed):
    return _ledger(seed.db)


def _ledger(db):
    with engine.read_conn(db) as conn:
        return hashlib.sha256('\n'.join(line for line in conn.iterdump()
            if not line.startswith('INSERT INTO "metadata_events"')).encode()).hexdigest()


@pytest.fixture
def pair(seed):
    seed.feed('repeat1', 'repeat2', cursor='market')
    ids = seed.transaction_ids()
    category, claims = _example(seed, ids['repeat2'])
    return ids['repeat1'], category, claims


def test_read_back_one_application_and_retry(seed):
    ids = seed.complete().transaction_ids()
    txn = ids['repeat1']
    category, claims = _example(seed, ids['repeat2'])
    before = _facts(seed)
    client = _client()
    from tests.test_month_household import report
    original = report(client, JAN)
    state = _inspect(client, txn)
    assert state['description'] == LINES['repeat1'].description
    assert {r['source'] for r in state['sources']} == {'bank', 'statement'}
    assert state['history'] == [] and state['metadata_event_id'] is None
    assert state['offer'] == {'merchant': 'Generated Market', 'category_id': category}
    assert set(state['allowed_fields']) == {'merchant', 'category_id'}
    assert sorted(c['claim_id'] for c in state['examples']) == claims
    body = _command(state)
    saved = client.post(_path(txn), json=body)
    assert saved.status_code == 200, saved.text
    fresh = _client()
    after = _inspect(fresh, txn)
    [event] = after['history']
    assert event == saved.json()
    assert event['actor'] == 'api:legacy' and event['created_at']
    assert event['operation_key'] == body['operation_key']
    assert event['before']['category'] == 'Uncategorized'
    assert event['after']['category'] == 'Groceries'
    assert event['evidence']['claims'] == state['examples'] and event['evidence']['rule']
    assert after['metadata_event_id'] == event['id'] and after['revision'] != state['revision']
    assert after['display_merchant'] == 'Generated Market'
    assert after['splits'][0]['display_category_id'] == category
    current = report(fresh, JAN)
    assert current['revision'] != original['revision'] and current['cash'] == original['cash']
    for key in ('income', 'purchases', 'net_spending', 'difference', 'cash_change'):
        assert current['figures'][key] == original['figures'][key]
    selected = report(fresh, JAN, metric=f'category_{category}')['rows']
    updated = next(row for row in selected if row['id'] == txn)
    assert updated['metadata_event_id'] == event['id'] and updated['display_merchant'] == 'Generated Market'
    assert updated['description'] == LINES['repeat1'].description
    assert fresh.post(_path(txn), json=dict(reversed(body.items()))).json() == event
    assert _inspect(fresh, txn) == after
    assert migrate.init_db(seed.db) == [] and before == _facts(seed)
    with engine.read_conn(seed.db) as conn:
        entries = posted.entries(conn, '2026-01-01', '2026-01-31', 'CAD')
        apply_labels(conn, entries)
        rows = {row['id']: row for row in entries}
        assert rows[txn]['display_merchant'] == 'Generated Market'
        assert rows[txn]['metadata_event_id'] == event['id']
        [split] = rows[txn]['splits']
        assert (split['category'], split['display_category'], split['amount_cents']) == (
            'Uncategorized', 'Groceries', -4000)
        assert all(r['metadata_event_id'] is None for r in entries if r['id'] != txn)


def test_existing_household_approval_supports_category_only_without_another_approval(seed):
    ingest(seed.banking, bank_row('repeat1'), {**bank_row('repeat2'), 'merchant_name': 'Generated Market'})
    ids = seed.transaction_ids()
    txn, prior = ids['repeat1'], ids['repeat2']
    with engine.read_conn(seed.db) as conn:
        category = conn.execute('SELECT category_id FROM transaction_splits WHERE id=?', (seed.split_ids[0],)).fetchone()[0]
        split = conn.execute('SELECT id FROM transaction_splits WHERE transaction_id=?', (prior,)).fetchone()[0]
    client = seed.reader()
    proposal = finance.propose_category(operation_key='prior', transaction_id=prior, split_id=split,
        to_category_id=category, expected_state_digest=detail(client, {'id': prior})['state_digest'],
        rationale='Generated prior household choice')
    assert client.post(f"/actions/{proposal['id']}/approve", follow_redirects=False).status_code == 303
    assert finance.proposal_detail(proposal['id'])['status'] == 'approved'
    original = _facts(seed)
    state = _inspect(_client(), txn)
    assert state['offer'] == {'category_id': category}
    assert _client().post(_path(txn), json=_command(state)).status_code == 200
    assert _inspect(_client(), txn)['splits'][0]['display_category'] == 'Groceries'
    assert _facts(seed) == original


def test_keyed_only_strict_atomic_commands(seed, pair, monkeypatch):
    txn, category, _ = pair
    key = secrets.token_urlsafe(32)
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({'test-agent': hashlib.sha256(key.encode()).hexdigest()}))
    get_settings.cache_clear()
    client, path = _client(), _path(txn)
    state = _inspect(client, txn)
    body = _command(state)
    original = _facts(seed)
    client.headers.pop('Authorization')
    assert client.get(path).status_code == client.post(path, json=body).status_code == 401
    client.headers['Authorization'] = f'Bearer {key}'
    assert client.get(_path(seed.card_txn)).status_code == 404
    assert client.post(_path(seed.card_txn), json=body).status_code == 409
    assert client.get(path + '?extra=1').status_code == 422
    assert client.get(_path(2**63)).status_code == 422
    assert client.post(path + '?category_id=1', json=body).status_code == 422
    for field in ('actor', 'evidence', 'amount_cents', 'sign', 'posted_on', 'currency', 'account_id', 'ownership',
                  'flow_kind', 'transaction_id', 'splits', 'source', 'match_status', 'recon_status', 'delete'):
        response = client.post(path, json={**body, field: 'CANARY'})
        assert response.status_code == 422 and 'CANARY' not in response.text
    for change in ({'category_id': True}, {'category_id': str(category)}, {'category_id': 2**63},
                   {'split_id': 1.0}, {'merchant': None}, {'action': 'undo'}):
        assert client.post(path, json={**body, **change}).status_code == 422
    for prefix in ('"category_id":1,', '"merchant":"CANARY",', '"split_id":NaN,'):
        response = client.post(path, content='{' + prefix + json.dumps(body)[1:],
                               headers={'Content-Type': 'application/json'})
        assert response.status_code == 422 and 'CANARY' not in response.text
    for change in ({'split_id': seed.split_ids[0]}, {'merchant': 'Unsupported'}, {'category_id': 999999}):
        assert client.post(path, json={**body, **change}).status_code == 409
    monkeypatch.setattr(get_settings(), 'read_only', True)
    assert _inspect(client, txn)['allowed_fields'] == []
    assert client.post(path, json=body).status_code == 403
    monkeypatch.setattr(get_settings(), 'read_only', False)
    assert _inspect(client, txn) == state and _facts(seed) == original
    event = client.post(path, json=body).json()
    assert event['actor'] == 'api:test-agent' and key not in str(event)
    assert _client().post(path, json=body).status_code == 409
    assert client.post(path, json={**body, 'merchant': 'Other'}).status_code == 409
    assert client.post(path, json={**body, 'operation_key': 'stale'}).status_code == 409
    assert _inspect(_client(), txn)['history'] == [event] and _facts(seed) == original


def _check_month_label(txn, state):
    from tests.test_month_household import report

    client = _client()
    month = report(client, JAN)
    posted_row = next(r for r in month['rows'] if r['id'] == txn)
    assert posted_row['display_merchant'] == state['display_merchant']
    assert posted_row['metadata_event_id'] == state['metadata_event_id']
    page = client.get('/month', params={'month':JAN, 'revision':month['revision']})
    assert page.status_code == 200
    entry = page.text.split(f'data-month-row="{txn}"', 1)[1].split('</details>', 1)[0]
    if state['display_merchant']:
        assert state['display_merchant'] in entry.split('</summary>', 1)[0]
        assert f"Agent labels · Change #{state['metadata_event_id']}" in entry
    else:
        assert 'Agent labels' not in entry and 'Generated Market' not in entry
    [split] = posted_row['splits']
    assert split['display_category_id'] == state['splits'][0]['display_category_id']
    category = 'Groceries' if split['display_category_id'] else 'Uncategorized'
    assert f"Split #{split['id']} · {category}" in entry
    assert LINES['repeat1'].description in entry
    return month


@pytest.mark.parametrize('first_field', ['merchant', 'category_id'])
@pytest.mark.parametrize('annotation_first', [True, False])
def test_annotation_and_exact_offer_preserve_each_other(seed, pair, first_field, annotation_first):
    txn, category, _ = pair
    client = _client()
    original = _facts(seed)
    for field in (first_field, 'category_id' if first_field == 'merchant' else 'merchant'):
        state = _inspect(client, txn)
        body = _command(state, field)
        del body['category_id' if field == 'merchant' else 'merchant']
        if (field == first_field) == annotation_first:
            reason = 'The shop name matches the order.' if field == 'merchant' else 'This order itemizes groceries.'
            body.update(action='annotate', provenance={field: dict(kind='order', reference='market', reason=reason)})
        receipt = client.post(_path(txn), json=body).raise_for_status().json()
    active = _inspect(_client(), txn)
    assert receipt['after'] == {'merchant': 'Generated Market', 'category_id': category, 'category': 'Groceries'}
    assert active['display_merchant'] == 'Generated Market'
    assert active['splits'][0]['display_category_id'] == category
    _check_month_label(txn, active)
    assert _facts(seed) == original


def test_client_annotation_cannot_contradict_an_applicable_decision(seed, pair):
    txn, _, _ = pair
    client = _client()
    state = _inspect(client, txn)
    assert state['offer']['merchant'] == 'Generated Market'
    body = _command(state)
    body.update(action='annotate', merchant='Other shop', provenance={
        'merchant': dict(kind='receipt', reference='r1', reason='This receipt names another shop.'),
        'category_id': dict(kind='receipt', reference='r1', reason='The items are groceries.')})
    refusal = client.post(_path(txn), json=body)
    assert refusal.status_code == 409 and refusal.json()['detail'] == 'conflicting_evidence'
    assert _inspect(_client(), txn) == state


def test_legacy_set_still_replaces_the_exact_offer(seed, pair):
    txn, category, _ = pair
    client = _client()
    client.post(_path(txn), json=_command(_inspect(client, txn))).raise_for_status()
    partial = _command(_inspect(client, txn), 'exact-category-only')
    del partial['merchant']
    client.post(_path(txn), json=partial).raise_for_status()
    active = _inspect(_client(), txn)
    assert active['splits'][0]['display_category_id'] == category
    assert active['display_merchant'] is None


def test_correction_undo_and_replay_preserve_ledger(seed, pair):
    txn, category, _ = pair
    client, path = _client(), _path(txn)
    before = _facts(seed)
    original = _check_month_label(txn, _inspect(client, txn))
    body = _command(_inspect(client, txn))
    del body['category_id']
    first = client.post(path, json=body).json()
    active = _inspect(_client(), txn)
    assert active['can_undo'] and active['splits'][0]['display_category_id'] is None
    _check_month_label(txn, active)
    correction = client.post(path, json=_command(active, 'add-category')).json()
    corrected = _inspect(_client(), txn)
    assert correction['replaces_event_id'] == first['id'] and correction['before'] == first['after']
    assert corrected['splits'][0]['display_category_id'] == category
    assert _check_month_label(txn, corrected)['cash'] == original['cash']
    undo = dict(operation_key='undo', split_id=body['split_id'], expected_revision=corrected['revision'], action='undo')
    removed = client.post(path, json=undo).json()
    assert removed['replaces_event_id'] == correction['id'] and removed['after'] == first['before']
    assert client.post(path, json=body).json() == first
    assert client.post(path, json=undo).json() == removed
    restored = _inspect(_client(), txn)
    assert restored['history'] == [first, correction, removed]
    reverted = _check_month_label(txn, restored)
    assert reverted['cash'] == original['cash'] and reverted['figures'] == original['figures']
    assert not restored['can_undo'] and restored['display_merchant'] is None
    assert restored['splits'][0]['display_category_id'] is None
    assert before == _facts(seed)


def test_undo_retires_equal_merchant_after_household_category_approval(seed):
    ingest(seed.banking, {**bank_row('repeat1'), 'merchant_name': 'Generated Market'}, bank_row('repeat2'))
    ids = seed.transaction_ids()
    txn = ids['repeat1']
    category, _ = _example(seed, ids['repeat2'])
    client, path = _client(), _path(txn)
    state = _inspect(client, txn)
    assert state['offer'] == {'merchant': state['counterparty'], 'category_id': category}
    body = _command(state)
    saved = client.post(path, json=body).raise_for_status().json()
    with engine.read_conn(seed.db) as conn:
        household = conn.execute("SELECT id FROM categories WHERE name='Household'").fetchone()[0]
    proposal = finance.propose_category(operation_key='manual', transaction_id=txn, split_id=body['split_id'],
        to_category_id=household, expected_state_digest=detail(client, {'id': txn})['state_digest'],
        rationale='Generated household correction')
    assert client.post(f"/actions/{proposal['id']}/approve", follow_redirects=False).status_code == 303
    active = _inspect(_client(), txn)
    assert active['can_undo'] and active['display_merchant'] == active['counterparty'] == 'Generated Market'
    assert active['splits'][0]['category_id'] == household and active['splits'][0]['display_category'] is None
    before = _facts(seed)
    assert client.post(path, json=_command(active, 'unchanged')).status_code == 409
    undo = dict(operation_key='undo', action='undo', expected_revision=active['revision'], split_id=body['split_id'])
    response = client.post(path, json=undo)
    assert response.status_code == 200, response.text
    removed = response.json()
    assert removed['replaces_event_id'] == saved['id'] and removed['before'] == removed['after']
    assert removed['after']['category_id'] == household
    assert client.post(path, json=undo).json() == removed
    restored = _inspect(_client(), txn)
    assert restored['history'] == [saved, removed] and restored['revision'] != active['revision']
    assert not restored['can_undo'] and restored['metadata_event_id'] is None
    assert restored['display_merchant'] is None and restored['splits'][0]['category_id'] == household
    assert _facts(seed) == before


def test_metadata_gaps_exclude_confirmed_labels_but_keep_broad_purchases_without_offers(seed, pair):
    from tests.test_month_household import report

    txn, _, (merchant, _) = pair
    seed.feed('oneOff', cursor='other')
    ids = seed.transaction_ids()
    confirmed, broad = ids['repeat2'], ids['oneOff']
    with engine.write_tx(seed.db) as conn:
        knowledge.confirm_merchant(conn, descriptor='Generated Outfitters', canonical_name='Outfitters',
            scope=knowledge.scope_for_transaction(conn, broad), operation_key='outfitters', actor='operator:test',
            reason='Generated merchant only', evidence=knowledge.Evidence(transaction_id=broad))
    client = _client()
    assert _inspect(client, confirmed)['blocked_by'] == 'confirmed'
    assert not _inspect(client, broad)['offer']
    gaps = report(client, JAN, metric='metadata')
    assert {r['id'] for r in gaps['rows']} == {txn, broad}
    assert gaps['total'] == gaps['figures']['metadata']['count'] == 2
    assert {r['id'] for r in report(client, JAN, metric='purchases')['rows']} == {txn, broad, confirmed}
    with engine.write_tx(seed.db) as conn:
        knowledge.retire_claim(conn, claim_id=merchant, operation_key='retire', actor='operator:test',
                               reason='Withdraw the merchant only')
    again = report(client, JAN, metric='metadata')
    assert {r['id'] for r in again['rows']} == {txn, broad, confirmed}
    assert again['revision'] != gaps['revision']


def test_matched_statement_confirmation_changes_gap_membership_even_at_the_same_count(seed, pair):
    from tests.test_month_household import report

    txn, _, (merchant, _) = pair
    seed.statement(JAN, 'A')
    other = seed.transaction_ids()['repeat2']
    _, (prior, _) = _example(seed, txn)
    with engine.write_tx(seed.db) as conn:
        knowledge.retire_claim(conn, claim_id=prior, operation_key='withdraw', actor='operator:test',
                               reason='Withdraw the first merchant only')
    client = _client()
    before = report(client, JAN, metric='metadata')
    assert [r['id'] for r in before['rows']] == [txn]
    line = next(s['source_id'] for s in before['rows'][0]['sources'] if s['source'] == 'statement')
    with engine.write_tx(seed.db) as conn:
        knowledge.retire_claim(conn, claim_id=merchant, operation_key='retire', actor='operator:test',
                               reason='Withdraw the second merchant only')
        knowledge.confirm_merchant(conn, descriptor='Generated Market', canonical_name='Generated Market',
            scope=knowledge.scope_for_statement_line(conn, line), operation_key='statement', actor='operator:test',
            reason='Confirmed from matched line', evidence=knowledge.Evidence(statement_line_id=line))
    after = report(client, JAN, metric='metadata')
    assert [r['id'] for r in after['rows']] == [other]
    assert after['figures'] == before['figures'] and after['revision'] != before['revision']
    with engine.read_conn(seed.db) as conn:
        entries = posted.entries(conn, '2026-01-01', '2026-01-31', 'CAD')
        queries = []
        conn.set_trace_callback(queries.append)
        apply_labels(conn, entries)
        assert len(queries) == 1


def test_weak_broad_or_mixed_evidence_never_enables_write(seed):
    seed.january_sources()
    ids = seed.transaction_ids()
    txn, client = ids['repeat1'], _client()
    with engine.write_tx(seed.db) as conn:
        knowledge.propose_merchant(conn, descriptor='Generated Market', canonical_name='Generated Market',
            scope=knowledge.scope_for_transaction(conn, txn), operation_key='suggestion', actor_kind='model',
            actor='model:test', reason='High confidence guess')
    for subject in (txn, ids['cardSplit'], ids['pay1']):
        state = _inspect(client, subject)
        assert state['offer'] == {} and not state['can_undo']
        assert client.post(_path(subject), json={**_command(state), 'merchant': 'Generated Market'}).status_code == 409
    category, _ = _example(seed, ids['repeat2'], broad=True)
    state = _inspect(client, txn)
    assert not state['examples'] and not state['offer']
    assert client.post(_path(txn), json={**_command(state), 'category_id': category}).status_code == 409
    assert _inspect(client, txn) == state
    # A scoped claim anchored to an unrelated receipt is not an example.
    with engine.write_tx(seed.db) as conn:
        knowledge.confirm_merchant(conn, descriptor='Generated Outfitters', canonical_name='Outfitters',
            scope=knowledge.scope_for_transaction(conn, seed.card_txn), operation_key='unrelated',
            actor='operator:test', reason='Generated mismatched receipt',
            evidence=knowledge.Evidence(transaction_id=seed.card_txn))
    assert not _inspect(client, ids['oneOff'])['offer']


def test_competing_confirmation_preserves_the_household_choice(seed, pair):
    txn, _, _ = pair
    client, path = _client(), _path(txn)
    first = _command(_inspect(client, txn))
    event = client.post(path, json=first).json()
    saved = _inspect(client, txn)
    competing, _ = _example(seed, txn, category='Household')
    assert client.post(path, json=_command(saved, 'late')).status_code == 409
    confirmed = _inspect(_client(), txn)
    assert confirmed['blocked_by'] == 'confirmed' and not confirmed['offer']
    assert confirmed['splits'][0]['category_id'] == competing
    assert confirmed['metadata_event_id'] is None and confirmed['display_merchant'] is None
    assert confirmed['splits'][0]['display_category_id'] is None
    assert client.post(path, json={**first, 'expected_revision': confirmed['revision'], 'operation_key': 'again'}).status_code == 409
    assert _inspect(_client(), txn)['history'] == [event]


def test_conflicting_confirmed_merchant_cannot_lend_its_category(seed, pair):
    txn, category, _ = pair
    client = _client()
    held = _command(_inspect(client, txn))
    del held['merchant']
    with engine.write_tx(seed.db) as conn:
        knowledge.confirm_merchant(conn, descriptor='Generated Market', canonical_name='Different shop',
            scope=knowledge.scope_for_transaction(conn, txn), operation_key='different', actor='operator:test',
            reason='Distinct shop', evidence=knowledge.Evidence(transaction_id=txn))
    current = _inspect(client, txn)
    assert not current['offer'] and current['blocked_by'] == 'conflicting_evidence'
    assert client.post(_path(txn), json=held).status_code == 409
    assert client.post(_path(txn), json={**_command(current), 'category_id': category}).status_code == 409


def test_contradiction_invalidates_prepared_and_saved_labels(seed, pair):
    txn, _, _ = pair
    client = _client()
    client.post(_path(txn), json=_command(_inspect(client, txn))).raise_for_status()
    held = _command(_inspect(client, txn), 'held')
    ingest(seed.banking, observation('third', 'POS PURCHASE GENERATED MARKET REF:MARKET03', -6123), cursor='rival')
    _example(seed, seed.transaction_ids()['third'], category='Household')
    state = _inspect(client, txn)
    assert state['blocked_by'] == 'conflicting_evidence' and not state['offer']
    assert state['metadata_event_id'] is None and len(state['history']) == 1
    assert client.post(_path(txn), json=held).status_code == 409
    assert client.post(_path(txn), json={**held, 'expected_revision': state['revision']}).status_code == 409
    assert _inspect(client, txn) == state


@pytest.mark.parametrize('change', ['disputed', 'source_changed', 'rejected', 'example_changed'])
def test_revalidate_the_same_evidence_in_month_and_fresh_get(seed, pair, change):
    txn, _, _ = pair
    client, path = _client(), _path(txn)
    client.post(path, json=_command(_inspect(client, txn))).raise_for_status()
    held = _command(_inspect(client, txn), 'held')
    del held['category_id']
    if change == 'disputed':
        app = seed.reader()
        activity = app.get('/api/activity', params={'month': JAN}).json()['rows']
        row = next(r for r in activity if r['activity_id'] == f'ledger:{txn}')
        app.post('/api/activity/review', json=dict(month=JAN, action='wrong', operation_key='wrong',
            activity_id=row['activity_id'], revision=row['revision'], expected_event_id=row['review_event_id'])).raise_for_status()
    elif change == 'rejected':
        with engine.write_tx(seed.db) as conn:
            proposal = knowledge.propose_merchant(conn, descriptor='Generated Market', canonical_name='Alternate',
                scope=knowledge.scope_for_transaction(conn, txn), operation_key='guess', actor_kind='model',
                actor='model:test', reason='Generated suggestion')
            knowledge.reject_claim(conn, claim_id=proposal, operation_key='reject', actor='operator:test',
                                   reason='Conflicting identity')
    else:
        symbol = 'repeat1' if change == 'source_changed' else 'repeat2'
        modified = {**bank_row(symbol), 'name': 'POS PURCHASE DIFFERENT SHOP'}
        ingest(seed.banking, changed=[modified], cursor='revision')
    current = _inspect(_client(), txn)
    assert current['blocked_by'] and current['metadata_event_id'] is None
    assert current['revision'] != held['expected_revision'] and len(current['history']) == 1
    assert client.post(path, json=held).status_code == 409
    with engine.read_conn(seed.db) as conn:
        entries = posted.entries(conn, '2026-01-01', '2026-01-31', 'CAD')
        apply_labels(conn, entries)
        row = next(r for r in entries if r['id'] == txn)
        assert row['metadata_event_id'] is None and row['display_merchant'] is None
        assert row['splits'][0]['display_category_id'] is None


def test_metadata_requires_the_current_split_and_respects_a_legacy_close(seed, pair):
    txn, _, _ = pair
    other = seed.transaction_ids()['repeat2']
    client = _client()
    body = _command(_inspect(client, txn))
    assert client.post(_path(txn), json=body).status_code == 200
    insert = '''INSERT INTO metadata_events(incarnation,transaction_id,split_id,actor,operation_key,
        request_json,result_json) SELECT incarnation,transaction_id,?,actor,'new',request_json,result_json
        FROM metadata_events'''
    with engine.write_tx(seed.db) as conn:
        other_split = conn.execute('SELECT id FROM transaction_splits WHERE transaction_id=?', (other,)).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match='invalid metadata target'):
            conn.execute(insert, (other_split,))
        conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (JAN,))
        with pytest.raises(sqlite3.IntegrityError, match='period policy rejects write to closed period'):
            conn.execute(insert, (body['split_id'],))
        assert conn.execute('SELECT count(*) FROM metadata_events').fetchone()[0] == 1
    assert _inspect(client, txn)['blocked_by'] == 'closed_period'


@pytest.mark.parametrize('month', [JAN, FEB])
def test_own_and_linked_month_lock_even_at_sql_boundary(seed, pair, month):
    txn, _, _ = pair
    ingest(seed.banking, observation('return', 'REFUND ORIGINAL:MARKET01', 2000, day='2026-02-11'), cursor='refund')
    client, path = _client(), _path(txn)
    state = _inspect(client, txn)
    assert state['months'] == [JAN, FEB]
    body = _command(state)
    saved = client.post(path, json=body).json()
    held = dict(action='undo', split_id=body['split_id'], expected_revision=_inspect(client, txn)['revision'],
                operation_key='revoke')
    with engine.write_tx(seed.db) as conn:
        for sql in ('DELETE FROM metadata_events', "UPDATE metadata_events SET actor='api:legacy'",
                    'INSERT OR REPLACE INTO metadata_events SELECT * FROM metadata_events'):
            with pytest.raises(sqlite3.IntegrityError, match='immutable'):
                conn.execute(sql)
        periods.close_period(conn, month, snapshot={'generated': True}, exceptions=[], actor='test',
                             reason='Generated close', operation_key='close')
        with pytest.raises(sqlite3.IntegrityError, match='period policy rejects write to closed period'):
            conn.execute('''INSERT INTO metadata_events(incarnation,transaction_id,split_id,actor,operation_key,
                request_json,result_json) SELECT incarnation,transaction_id,split_id,actor,'new',request_json,result_json
                FROM metadata_events''')
    frozen = _facts(seed)
    locked = _inspect(client, txn)
    assert locked['blocked_by'] == 'closed_period' and not locked['can_undo']
    assert locked['display_merchant'] == 'Generated Market'
    assert client.post(path, json=held).status_code == 409
    assert client.post(path, json=body).json() == saved
    assert _inspect(client, txn)['history'] == [saved] and _facts(seed) == frozen
    with engine.write_tx(seed.db) as conn:
        periods.reopen_period(conn, month, actor='test', reason='Generated reopen', operation_key='reopen')
        # A stale compatibility row cannot override the newer lifecycle event.
        conn.execute("UPDATE closed_periods SET status='closed' WHERE month=?", (month,))
    assert client.post(path, json=held).status_code == 409
    assert client.post(path, json={**held, 'expected_revision': _inspect(client, txn)['revision']}).status_code == 200
