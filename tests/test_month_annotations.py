"""Keyed annotations for a verified purchase with no merchant suggestion."""
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.config import get_settings
from app.db import engine, repo_merchant_knowledge as knowledge, repo_period_policy as periods
from tests.month_case import JAN, FEB
from tests.test_automatic_intake import reader
from tests.test_banking_feed import banking
from tests.test_intake_links import ingest, observation
from tests.test_month_enrichment import _inspect, _ledger, _path
from tests.test_month_household import report


@pytest.fixture
def purchase(banking, reader):
    ingest(banking, observation('sale', 'POS PURCHASE REF:SALE01', -2600))
    with engine.read_conn(banking[0].db_path) as conn:
        [txn] = conn.execute('SELECT id FROM transactions')
    state = _inspect(reader(), txn['id'])
    assert state['blocked_by'] == 'uncertain_merchant' and not state['offer']
    assert state['meaning'] == 'purchase' and not state['invalid']
    return txn['id']


@pytest.fixture
def choices(purchase, household_db):
    with engine.write_tx(household_db) as conn:
        conn.executemany('INSERT INTO categories(name,kind) VALUES (?,?)', [
            ('Groceries', 'expense'), ('Dining', 'expense'), ('Other purchases', 'expense'),
            ('Salary', 'income'), ('Savings', 'transfer')])
        return dict(conn.execute('SELECT name,id FROM categories'))


def _command(state, key, **fields):
    reasons = {'merchant': 'The matched order identifies the seller by its trading name.',
               'category_id': 'The household rule assigns the itemized bread order to groceries.'}
    return dict(action='annotate', operation_key=key, expected_revision=state['revision'],
                split_id=state['splits'][0]['id'], **fields,
                provenance={name: {'kind': 'order' if name == 'merchant' else 'rule',
                                   'reference': f'generated:{name}:v1', 'reason': reasons[name]} for name in fields})


def _undo(state, key):
    return dict(action='undo', operation_key=key, expected_revision=state['revision'], split_id=state['splits'][0]['id'])


def test_evidenced_merchant_with_no_category_choices(purchase, reader):
    client = reader()
    state = _inspect(client, purchase)
    assert state['expense_categories'] == []
    assert state['annotation_blockers'] == {'merchant': None, 'category_id': 'no_expense_categories'}
    attempt = _command(state, 'both', merchant='Generated Bakery', category_id=123)
    blocked = client.post(_path(purchase), json=attempt)
    assert blocked.status_code == 409 and blocked.json()['detail'] == 'no_expense_categories'
    assert _inspect(reader(), purchase) == state
    body = _command(state, 'shop', merchant='Generated Bakery')
    response = client.post(_path(purchase), json=body)
    assert response.status_code == 200, response.text
    updated = _inspect(reader(), purchase)
    assert updated['display_merchant'] == 'Generated Bakery'
    assert updated['splits'] == state['splits']
    assert updated['history'] == [response.json()]
    assert updated['revision'] != state['revision']


@pytest.mark.parametrize('first', ['merchant', 'category_id'])
def test_partial_edits_both_fields_and_undo_without_an_offer(purchase, choices, reader, household_db, first):
    client, path = reader(), _path(purchase)
    original = _inspect(client, purchase)
    assert original['annotation_blockers'] == {'merchant': None, 'category_id': None}
    assert original['expense_categories'] == [{'name': name, 'id': choices[name]} for name in ('Dining', 'Groceries')]
    initial = report(client, JAN)
    ledger = _ledger(household_db)
    fields = {'merchant': 'Generated Bakery', 'category_id': choices['Groceries']}
    second = next(key for key in fields if key != first)
    status, history = original, []
    for key in (first, second):
        command = _command(status, key, **{key: fields[key]})
        receipt = client.post(path, json=command).raise_for_status().json()
        assert receipt['actor'] == 'api:legacy' and receipt['created_at']
        assert receipt['provenance'] == command['provenance']
        assert receipt['evidence']['rule'] == 'client_evidence' and not receipt['evidence']['claims']
        omitted = second if key == first else first
        assert receipt['after'][omitted] == receipt['before'][omitted]
        if history:
            assert receipt['before'] == history[-1]['after']
        history.append(receipt)
        fresh = _inspect(reader(), purchase)
        assert fresh['revision'] != status['revision'] and fresh['history'] == history
        assert fresh['metadata_event_id'] == receipt['id'] and fresh['can_undo']
        assert not fresh['offer'] and fresh['blocked_by'] == 'uncertain_merchant'
        status = fresh
    assert status['display_merchant'] == fields['merchant']
    assert status['splits'][0]['display_category_id'] == choices['Groceries']
    assert status['label_sources'] == {'merchant': 'merchant', 'category_id': 'category_id'}
    updated = report(reader(), JAN, metric=f"category_{choices['Groceries']}")
    [row] = updated['rows']
    assert row['id'] == purchase and row['display_merchant'] == 'Generated Bakery'
    assert row['sources'] == original['sources'] and row['description'] == original['description']
    assert row['splits'] == status['splits'] and row['contribution_cents'] == 2600
    assert 'generated:merchant:v1' not in str(updated)
    assert updated['figures']['metadata']['count'] == 0 and updated['revision'] != initial['revision']
    assert client.get('/api/finance/month', params={'month': JAN, 'revision': initial['revision']}).status_code == 409
    both = _command(status, 'correction', merchant='Generated Café', category_id=choices['Dining'])
    both['provenance']['category_id'] = dict(kind='receipt', reference='order:meal',
                                             reason='The matched receipt itemizes a prepared lunch.')
    changed = client.post(path, json=both).raise_for_status().json()
    assert changed['before'] == history[-1]['after']
    assert changed['after'] == dict(merchant='Generated Café', category_id=choices['Dining'], category='Dining')
    assert changed['provenance'] == both['provenance']
    history.append(changed)
    current = _inspect(reader(), purchase)
    assert current['history'] == history and current['revision'] != status['revision']
    undo = _undo(current, 'previous')
    undone = client.post(path, json=undo).raise_for_status().json()
    assert undone['before'] == changed['after'] and undone['after'] == changed['before']
    assert client.post(path, json=undo).json() == undone
    recovered = _inspect(reader(), purchase)
    assert recovered['history'] == [*history, undone] and recovered['revision'] != current['revision']
    assert recovered['label_sources'] == status['label_sources'] and recovered['metadata_event_id'] == history[1]['id']
    assert client.post(path, json=both).json() == changed
    assert _inspect(reader(), purchase) == recovered
    restored = report(reader(), JAN)
    assert restored['rows'][0]['display_merchant'] == 'Generated Bakery'
    for result in (updated, restored):
        assert result['cash'] == initial['cash'] and result['accounts'] == initial['accounts']
        for metric in ('income', 'net_spending', 'purchases', 'difference', 'cash_change'):
            assert result['figures'][metric] == initial['figures'][metric]
        assert sum(v['cents'] for k, v in result['figures'].items() if k.startswith('category_')) == 2600
    for expected in (history[1], history[0]):
        receipt = client.post(path, json=_undo(recovered, 'undo-' + expected['operation_key'])).raise_for_status().json()
        assert receipt['after'] == expected['before']
        recovered = _inspect(reader(), purchase)
    assert not recovered['can_undo'] and not recovered['label_sources']
    assert report(reader(), JAN)['figures'] == initial['figures'] and _ledger(household_db) == ledger


def test_refusals_and_named_replay_are_atomic(purchase, choices, reader, household_db, monkeypatch):
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv('API_CLIENT_TOKEN_DIGESTS', json.dumps({'generated': hashlib.sha256(token.encode()).hexdigest()}))
    get_settings.cache_clear()
    client, path = reader(), _path(purchase)
    state = _inspect(client, purchase)
    command = _command(state, 'verified', merchant='Generated Bakery', category_id=choices['Groceries'])
    facts = _ledger(household_db)
    client.headers.pop('Authorization')
    assert client.post(path, json=command).status_code == 401
    client.headers['Authorization'] = 'Bearer ' + token
    for invalid in (choices['Other purchases'], choices['Uncategorized'], choices['Savings'], choices['Salary'], 999999):
        response = client.post(path, json={**command, 'category_id': invalid})
        assert response.status_code == 409 and response.json()['detail'] == 'invalid_category'
    merchant = command['provenance']['merchant']
    for change in ({'actor': 'operator:CANARY'}, {'amount_cents': -1200}, {'provenance': None},
                   {'provenance': {'merchant': merchant}}, {'provenance': {**command['provenance'],
                       'merchant': {**merchant, 'reason': '', 'confidence': 'CANARY'}}}):
        error = client.post(path, json={**command, **change})
        assert error.status_code == 422 and 'CANARY' not in error.text
    assert client.post(path, json={**command, 'split_id': 999999}).status_code == 409
    monkeypatch.setattr(get_settings(), 'read_only', True)
    assert set(_inspect(client, purchase)['annotation_blockers'].values()) == {'read_only'}
    assert client.post(path, json=command).status_code == 403
    monkeypatch.setattr(get_settings(), 'read_only', False)
    assert _inspect(client, purchase) == state
    saved = client.post(path, json=command).raise_for_status().json()
    assert saved['actor'] == 'api:generated' and token not in str(saved)
    retry = {**command, 'provenance': dict(reversed(command['provenance'].items()))}
    assert client.post(path, json=retry).json() == saved
    assert reader().post(path, json=command).status_code == 409
    for change in ({'operation_key': 'late'}, {'merchant': 'Other'},
                   {'provenance': {**command['provenance'], 'merchant': {**merchant, 'reference': 'other'}}}):
        assert client.post(path, json={**command, **change}).status_code == 409
    assert _inspect(reader(), purchase)['history'] == [saved] and _ledger(household_db) == facts


def test_confirmation_blocks_only_its_field_even_after_undo(purchase, choices, reader, household_db):
    client, path = reader(), _path(purchase)
    original = _inspect(client, purchase)
    first = _command(original, 'first', merchant='Generated Bakery', category_id=choices['Groceries'])
    saved = client.post(path, json=first).raise_for_status().json()
    second = _command(_inspect(client, purchase), 'second', merchant='Bakery Café', category_id=choices['Dining'])
    client.post(path, json=second).raise_for_status()
    held = _inspect(client, purchase)
    with engine.write_tx(household_db) as conn:
        claim = knowledge.confirm_merchant(conn, descriptor=original['description'], canonical_name='Confirmed Café',
            scope=knowledge.scope_for_transaction(conn, purchase), operation_key='confirm', actor='operator:test',
            reason='Synthetic household correction', evidence=knowledge.Evidence(transaction_id=purchase))
    current = _inspect(reader(), purchase)
    assert current['annotation_blockers'] == {'merchant': 'confirmed', 'category_id': None}
    assert current['display_merchant'] is None and current['label_sources'] == {'category_id': 'second'}
    assert client.post(path, json=_undo(held, 'stale')).status_code == 409
    both = _command(current, 'bad', merchant='Override', category_id=choices['Groceries'])
    assert client.post(path, json=both).status_code == 409
    assert _inspect(reader(), purchase) == current
    undone = client.post(path, json=_undo(current, 'undo')).raise_for_status().json()
    assert undone['after']['category_id'] == choices['Groceries']
    assert undone['after']['merchant'] == original['description']
    with engine.write_tx(household_db) as conn:
        knowledge.retire_claim(conn, claim_id=claim, operation_key='retire', actor='operator:test', reason='Withdraw')
    final = _inspect(reader(), purchase)
    assert final['display_merchant'] is None and final['metadata_event_id'] == saved['id']
    assert final['label_sources'] == {'category_id': 'first'}
    assert report(reader(), JAN)['rows'][0]['display_merchant'] is None


def test_undo_does_not_restore_a_superseded_category_after_replacement(purchase, choices, reader, household_db):
    client, path = reader(), _path(purchase)
    for key, shop, category in [('a', 'Generated Bakery', 'Groceries'), ('b', 'Generated Café', 'Dining')]:
        body = _command(_inspect(client, purchase), key, merchant=shop, category_id=choices[category])
        client.post(path, json=body).raise_for_status()
    with engine.write_tx(household_db) as conn:
        conn.execute('DELETE FROM categories WHERE id=?', (choices['Dining'],))
    current = _inspect(reader(), purchase)
    assert current['label_sources'] == {'merchant': 'b'}
    undo = client.post(path, json=_undo(current, 'undo')).raise_for_status().json()
    assert undo['after']['merchant'] == 'Generated Bakery'
    assert undo['after']['category_id'] == choices['Uncategorized']
    assert _inspect(reader(), purchase)['label_sources'] == {'merchant': 'a'}
    assert report(reader(), JAN)['rows'][0]['splits'][0]['display_category_id'] is None


def test_proposal_is_not_a_decision_but_rejection_protects_the_field(purchase, choices, reader, household_db):
    client, path = reader(), _path(purchase)
    initial = _inspect(client, purchase)
    body = _command(initial, 'order', merchant='Generated Bakery', category_id=choices['Groceries'])
    saved = client.post(path, json=body).raise_for_status().json()
    with engine.write_tx(household_db) as conn:
        claim = knowledge.propose_merchant(conn, descriptor=initial['description'], canonical_name='Generated Bakery',
            scope=knowledge.scope_for_transaction(conn, purchase), operation_key='proposal', actor='test',
            actor_kind='system', reason='Generated example', evidence=knowledge.Evidence(transaction_id=purchase))
    proposed = _inspect(reader(), purchase)
    assert proposed['display_merchant'] == 'Generated Bakery'
    with engine.write_tx(household_db) as conn:
        knowledge.reject_claim(conn, claim_id=claim, operation_key='reject', actor='operator:test', reason='Wrong shop')
    rejected = _inspect(reader(), purchase)
    assert rejected['blocked_by'] == 'conflicting_evidence' and not rejected['offer']
    assert rejected['annotation_blockers']['merchant'] and not rejected['annotation_blockers']['category_id']
    assert rejected['label_sources'] == {'category_id': 'order'}
    for row in (rejected, report(reader(), JAN)['rows'][0]):
        assert row['display_merchant'] is None and row['splits'][0]['display_category_id'] == choices['Groceries']
    for state in (proposed, rejected):
        assert client.post(path, json=_command(state, 'repeat', merchant='Generated Bakery')).status_code == 409
    assert _inspect(reader(), purchase)['history'] == [saved]
    dining = _command(rejected, 'meal', category_id=choices['Dining'])
    dining['provenance']['category_id'].update(reference='generated:meals', reason='The order was a prepared meal.')
    client.post(path, json=dining).raise_for_status()
    updated = _inspect(reader(), purchase)
    assert updated['label_sources'] == {'category_id': 'meal'}
    assert report(reader(), JAN)['rows'][0]['splits'][0]['display_category_id'] == choices['Dining']
    client.post(path, json=_undo(updated, 'undo')).raise_for_status()
    assert _inspect(reader(), purchase)['label_sources'] == {'category_id': 'order'}


def test_category_conflict_does_not_invalidate_an_independent_merchant(purchase, choices, reader, household_db):
    client, path = reader(), _path(purchase)
    initial = _inspect(client, purchase)
    body = _command(initial, 'order', merchant='Generated Bakery', category_id=choices['Groceries'])
    client.post(path, json=body).raise_for_status()
    with engine.write_tx(household_db) as conn:
        claim = knowledge.propose_category(conn, descriptor=initial['description'], category_id=choices['Groceries'],
            scope=knowledge.scope_for_transaction(conn, purchase), operation_key='proposal', actor='test',
            actor_kind='system', reason='Generated example')
        knowledge.reject_claim(conn, claim_id=claim, operation_key='reject', actor='operator:test', reason='Wrong rule')
    current = _inspect(reader(), purchase)
    assert current['annotation_blockers'] == {'merchant': None, 'category_id': 'conflicting_evidence'}
    assert current['label_sources'] == {'merchant': 'order'}
    assert report(reader(), JAN)['rows'][0]['display_merchant'] == 'Generated Bakery'
    assert client.post(path, json=_command(current, 'repeat', category_id=choices['Groceries'])).status_code == 409
    assert _inspect(reader(), purchase) == current


@pytest.mark.parametrize('retry', [True, False])
def test_concurrent_annotations_share_one_revision(purchase, choices, reader, retry):
    path = _path(purchase)
    state = _inspect(reader(), purchase)
    seller = _command(state, 'seller', merchant='Generated Bakery')
    other = seller if retry else _command(state, 'basket', category_id=choices['Groceries'])
    ready = Barrier(2, timeout=10)

    def send(body):
        client = reader()
        ready.wait()
        return client.post(path, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, (seller, other)))
    assert sorted(r.status_code for r in responses) == ([200, 200] if retry else [200, 409])
    [saved] = _inspect(reader(), purchase)['history']
    assert all(r.json() == saved for r in responses if r.status_code == 200)


@pytest.mark.parametrize('replacement', ['split', 'category'])
def test_recycled_identifiers_do_not_inherit_authority(purchase, choices, reader, household_db, replacement):
    client, path = reader(), _path(purchase)
    state = _inspect(client, purchase)
    body = _command(state, 'initial', merchant='Generated Bakery', category_id=choices['Groceries'])
    event = client.post(path, json=body).raise_for_status().json()
    held = _inspect(client, purchase)
    with engine.write_tx(household_db) as conn:
        if replacement == 'split':
            conn.execute('INSERT OR REPLACE INTO transaction_splits SELECT * FROM transaction_splits WHERE id=?',
                         (body['split_id'],))
        else:
            conn.execute('DELETE FROM categories WHERE id=?', (body['category_id'],))
            conn.execute("INSERT INTO categories(id,name,kind) VALUES (?,'Groceries','expense')", (body['category_id'],))
    current = _inspect(reader(), purchase)
    assert held['revision'] != current['revision'] and held['expense_categories'] == current['expense_categories']
    assert current['history'] == [event] and current['splits'][0]['display_category'] is None
    assert client.post(path, json=_command(held, 'late', category_id=choices['Dining'])).status_code == 409
    if replacement == 'split':
        assert client.post(path, json=body).status_code == 409
        assert current['display_merchant'] is None and not current['can_undo']
    else:
        assert current['display_merchant'] == 'Generated Bakery'
    [row] = report(reader(), JAN)['rows']
    assert row['splits'] == current['splits'] and row['display_merchant'] == current['display_merchant']


@pytest.mark.parametrize('month', [JAN, FEB])
def test_annotation_respects_linked_periods(purchase, choices, reader, banking, household_db, month):
    client, path = reader(), _path(purchase)
    ingest(banking, observation('return', 'REFUND ORIGINAL:SALE01', 800, day='2026-02-10'), cursor='refund')
    state = _inspect(client, purchase)
    assert state['months'] == [JAN, FEB]
    before = report(client, FEB)
    body = _command(state, 'accepted', category_id=choices['Groceries'])
    saved = client.post(path, json=body).raise_for_status().json()
    current = _inspect(reader(), purchase)
    after = report(client, FEB, metric=f"net_{choices['Groceries']}")
    assert after['rows'][0]['contribution_cents'] == -800
    assert after['cash'] == before['cash'] and after['figures']['net_spending'] == before['figures']['net_spending']
    with engine.write_tx(household_db) as conn:
        periods.close_period(conn, month, snapshot={'generated': True}, exceptions=[], actor='test',
                             reason='Generated close', operation_key='close')
    locked = _inspect(client, purchase)
    assert not locked['can_undo'] and set(locked['annotation_blockers'].values()) == {'closed_period'}
    ledger = _ledger(household_db)
    assert client.post(path, json=body).json() == saved
    for check in (current, locked):
        assert client.post(path, json=_undo(check, 'revoke')).status_code == 409
        assert client.post(path, json=_command(check, 'late', merchant='Generated Bakery')).status_code == 409
    assert _inspect(reader(), purchase) == locked and _ledger(household_db) == ledger


def test_uncertain_merchant_does_not_excuse_a_dispute(purchase, choices, reader, household_db):
    client, path = reader(), _path(purchase)
    state = _inspect(client, purchase)
    body = _command(state, 'shop', merchant='Generated Bakery')
    saved = client.post(path, json=body).raise_for_status().json()
    held = _inspect(client, purchase)
    activity = client.get('/api/activity', params={'month': JAN}).json()['rows']
    row = next(r for r in activity if r['activity_id'] == f'ledger:{purchase}')
    client.post('/api/activity/review', json=dict(month=JAN, action='wrong', operation_key='wrong',
        activity_id=row['activity_id'], revision=row['revision'], expected_event_id=row['review_event_id'])).raise_for_status()
    current = _inspect(reader(), purchase)
    assert current['blocked_by'] == 'unverified_posting' and current['history'] == [saved]
    assert not current['can_undo'] and not current['label_sources']
    assert report(reader(), JAN)['rows'][0]['display_merchant'] is None
    ledger = _ledger(household_db)
    for check in (held, current):
        assert client.post(path, json=_command(check, 'bad', category_id=choices['Groceries'])).status_code == 409
    assert _inspect(reader(), purchase) == current and _ledger(household_db) == ledger
