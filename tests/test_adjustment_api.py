"""Keyed balance decisions use live assertions, not disappearance from an inbox."""
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import (
    engine, repo_assertions, repo_close, repo_documents, repo_ledger, repo_period_policy,
    repo_statement_expectations as expectations, repo_statement_reviews,
)
from app.reconcile import adjust, assertions
from tests.test_account_groups import (
    _approve, _correct_closing_date, _pending_zero_activity_statement, _post, _require_monthly_statements,
)
from tests.test_close_api import ACK, client as client
from tests.test_close_page import _add_categorized_expense, _signoff_data, _waive_required_matrix
from tests.test_close_policy_handoff import snapshot
from tests.test_design_close import document, one
from tests.test_recon_adjustment import (
    ASOF, MONTH, _account, _category, _expense, _seed_under_exception,
)
from tests.test_statement_reviews import _parsed, _review


@pytest.fixture
def guide(client):
    workflows = client.get('/api/help').json()['workflows']
    recon = workflows['reconcile']
    close = workflows['close_month']
    assert recon['start'] == 'GET /api/reconcile/decisions'
    assert 'balance_discrepancies' in recon['operations'][recon['start']]
    assert 'GET /api/reconcile/assertions/{account_id}/{asof_date}' in recon['operations']
    assert close['start'] == 'GET /api/close/{month}'
    for task, path in [(recon, '/recon/assertion/adjust'), (close, '/close/assertion/adjust')]:
        instruction = task['operations']['POST ' + path]
        for field in ('account_id', 'asof_date', 'assertion_id', 'evidence_fingerprint', 'confirm_adjustment=1'):
            assert field in instruction
        assert 'statement_evidence' in instruction and 'unproven_credit_sign' in instruction
        assert 'readback' in task['verify'] and 'current effect' in task['verify']
    return (recon['start'].removeprefix('GET ') + '?month=' + MONTH,
            close['start'].removeprefix('GET ').format(month=MONTH))


def _get(client, url, status=200):
    response = client.get(url)
    assert response.status_code == status
    assert response.headers['x-fn-caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    return response.json()


def _verify(client, row, amount):
    current = _get(client, row['readback'])
    assert current['assertion_id'] == row['assertion_id']
    assert current['source_document_id'] == row['source_document_id']
    assert current['statement_evidence'] == row['statement_evidence']
    if row['source_document_id'] is None:
        assert current['statement_evidence'] is None
    else:
        evidence = current['statement_evidence']
        detail = _get(client, evidence['href'])
        assert detail['doc_id'] == row['source_document_id']
        assert detail['review']['id'] == evidence['review_id']
        assert detail['review']['revision'] == evidence['revision']
        assert detail['review']['review_state'] == evidence['review_state']
        assert detail['expectation']['expectation_id'] == evidence['expectation_id']
    assert current['blocked_by'] == 'tie'
    assert current['account_id'] == row['account_id'] and current['asof_date'] == ASOF
    assert current['currency'] == row['currency'] == 'CAD'
    assert current['status'] == 'tie' and current['delta_cents'] == 0 and not current['actions']
    assert current['ledger_cents'] == current['asserted_cents'] == row['asserted_cents']
    txn = _get(client, current['adjustment']['href'])
    assert txn['id'] == current['adjustment']['transaction_id']
    assert txn['source'] == txn['flow_kind'] == 'adjustment'
    assert txn['account_id'] == row['account_id'] and txn['posted_on'] == ASOF
    assert txn['amount_cents'] == current['adjustment']['amount_cents'] == amount
    split, = txn['splits']
    assert split['amount_cents'] == current['adjustment']['split_cents'] == amount
    return txn['id']


@pytest.fixture
def statement(app_env, client):
    with engine.write_tx(app_env) as conn:
        account = _account(conn)
        doc, pending = _pending_zero_activity_statement(conn, account, ASOF, 2500)
        return doc, _approve(conn, pending)


@pytest.mark.parametrize('change', ['detach', 'pending', 'new_date', 'wrong_sign'])
def test_statement_no_longer_supports_adjustment(client, app_env, guide, statement, change):
    queue, close = guide
    doc, approved = statement
    row, = _get(client, queue)['balance_discrepancies']
    assert row['source_document_id'] == doc and row['projected_amount_cents'] == 2500
    held = row['actions']['adjust']
    with engine.write_tx(app_env) as conn:
        if change == 'detach':
            expectations.detach_document_source(conn, doc, actor='fixture', reason='wrong source')
        elif change == 'wrong_sign':
            repo_assertions.record_assertion(conn, account_id=row['account_id'], asof_date=ASOF,
                                             asserted_cents=-2500, source_document_id=doc, statement_period=MONTH)
        else:
            pending = _correct_closing_date(conn, approved, ASOF if change == 'pending' else '2026-06-29')
            if change == 'new_date':
                _approve(conn, pending)
    before = snapshot(app_env)
    assert client.post(held['path'], data={**held['fields'], 'confirm_adjustment': '1'}).status_code == 409
    current = _get(client, row['readback'])
    assert current['blocked_by'] == 'statement_evidence_changed' and not current['actions']
    assert current['projected_amount_cents'] is None and current['adjustment'] is None
    active, = _get(client, queue)['balance_discrepancies']
    if change == 'new_date':
        assert active['asof_date'] == '2026-06-29' and active['source_document_id'] == doc
        assert active['projected_amount_cents'] == 2500 and active['actions']['adjust']
    else:
        assert active == current
    assert client.post(held['path'], data={'account_id': row['account_id'], 'asof_date': ASOF}).status_code == 409
    assert snapshot(app_env) == before
    if change == 'new_date':
        _waive_required_matrix(app_env, MONTH)
        delta, = _get(client, close)['exceptions']
        assert delta['affected_ids']['assertion_id'] == active['assertion_id']
        assert delta['amount_cents'] == -2500
        with engine.write_tx(app_env) as conn:
            repo_close.mark_closed(conn, MONTH)
        locked, = _get(client, close)['locked_assertions']
        assert locked['assertion_id'] == active['assertion_id'] and locked['actions']['adjust']


@pytest.mark.parametrize('change', ['reattach', 'reapprove'])
def test_same_balance_needs_new_approval_after_statement_change(client, app_env, guide, statement, change):
    queue, _ = guide
    doc, approved = statement
    row, = _get(client, queue)['balance_discrepancies']
    held = row['actions']['adjust']
    with engine.write_tx(app_env) as conn:
        if change == 'reattach':
            expectations.detach_document_source(conn, doc, actor='fixture', reason='check source')
            expectations.attach_exact_document(conn, doc, actor='fixture', reason='verified source')
        else:
            _approve(conn, _correct_closing_date(conn, approved, ASOF))
    before = snapshot(app_env)
    assert client.post(held['path'], data={**held['fields'], 'confirm_adjustment': '1'}).status_code == 409
    current = _get(client, row['readback'])
    assert current['assertion_id'] == row['assertion_id'] and current['projected_amount_cents'] == 2500
    changed = 'link_id' if change == 'reattach' else 'revision'
    assert current['statement_evidence'][changed] != row['statement_evidence'][changed]
    assert client.post(held['path'], data={'account_id': row['account_id'], 'asof_date': ASOF}).status_code == 409
    assert snapshot(app_env) == before
    fresh = current['actions']['adjust']
    assert client.post(fresh['path'], data={**fresh['fields'], 'confirm_adjustment': '1'}).status_code == 303
    _verify(client, current, 2500)
    with engine.write_tx(app_env) as conn:
        expectations.detach_document_source(conn, doc, actor='fixture', reason='removed after booking')
    tied = _get(client, row['readback'])
    assert tied['status'] == 'tie' and tied['blocked_by'] == 'statement_evidence_changed'
    assert tied['statement_evidence'] is None and tied['adjustment'] is None
    assert _get(client, queue)['balance_discrepancies'] == [tied]


@pytest.mark.parametrize('archive', [True, False])
def test_close_adjustment_uses_live_statement_review(client, app_env, guide, statement, archive):
    _, close = guide
    doc, _ = statement
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, MONTH)
    row, = _get(client, close)['locked_assertions']
    held = row['actions']['adjust']
    fields = dict(held['fields'], actor='fixture', reason='checked statement', operation_key='reviewed',
                  confirm_adjustment='1')
    web = TestClient(client.app)
    if archive:
        with engine.write_tx(app_env) as conn:
            repo_documents.set_status(conn, doc, 'archived')
        before = snapshot(app_env)
        assert client.post(held['path'], data=fields).status_code == 409
        stale, = _get(client, close)['locked_assertions']
        assert stale['blocked_by'] == 'statement_evidence_changed' and not stale['allowed_actions']
        assert not document(web.get(f'/close?month={MONTH}')).find_all('form', action=held['path'])
        assert snapshot(app_env) == before
    else:
        form = one(document(web.get(f'/close?month={MONTH}')), 'form', action=held['path'])
        for key, value in held['fields'].items():
            assert one(form, 'input', name=key).attrs['value'] == str(value)
        stripped = {k: v for k, v in fields.items() if k not in ('assertion_id', 'evidence_fingerprint')}
        assert client.post(held['path'], data=stripped).status_code == 409
        assert client.post(held['path'], data=fields).status_code == 303
        _verify(client, row, 2500)
        assert _get(client, close)['snapshot_reference_id'] == row['current_snapshot_id']


def test_close_rebook_shows_replacement_not_delta(client, app_env, guide, statement):
    queue, close = guide
    row, = _get(client, queue)['balance_discrepancies']
    action = row['actions']['adjust']
    assert client.post(action['path'], data={**action['fields'], 'confirm_adjustment': '1'}).status_code == 303
    txn = _verify(client, row, 2500)
    with engine.write_tx(app_env) as conn:
        _expense(conn, account_id=row['account_id'], category_id=_category(conn), amount_cents=50)
        repo_close.mark_closed(conn, MONTH)
    revised, = _get(client, close)['locked_assertions']
    assert revised['adjustment_cents'] == 50 and revised['projected_amount_cents'] == 2550
    action = revised['actions']['adjust']
    web = TestClient(client.app, follow_redirects=False)
    form = one(document(web.get(f'/close?month={MONTH}')), 'form', action=action['path'])
    assert 'changes the adjustment from $25.00 to $25.50' in ' '.join(form.text.split())
    fields = {i.attrs['name']: i.attrs['value'] for i in form.find_all('input', type='hidden')}
    fields.update(actor='fixture', reason='reviewed late posting', confirm_adjustment='1')
    assert web.post(action['path'], data=fields).status_code == 303
    assert _verify(client, revised, 2550) == txn


def test_unproven_credit_sign_cannot_force_a_tie(client, app_env, guide):
    queue, close = guide
    with engine.write_tx(app_env) as conn:
        card = _account(conn, kind='credit')
        _expense(conn, account_id=card, category_id=_category(conn), amount_cents=3000)
        _, pending = _pending_zero_activity_statement(conn, card, ASOF, 3000)
        _approve(conn, pending)
    before = snapshot(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    assert (row['ledger_cents'], row['asserted_cents']) == (-3000, 3000)
    assert row['blocked_by'] == 'unproven_credit_sign' and not row['actions']
    assert row['projected_amount_cents'] is None and _get(client, row['readback']) == row
    with engine.write_tx(app_env) as conn:
        with pytest.raises(repo_period_policy.PeriodTransitionError):
            adjust.create_adjustment(conn, account_id=card, asof_date=ASOF)
    assert snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, MONTH)
    before = snapshot(app_env)
    locked, = _get(client, close)['locked_assertions']
    assert locked['blocked_by'] == 'unproven_credit_sign' and not locked['allowed_actions']
    page = document(TestClient(client.app).get(f'/close?month={MONTH}'))
    assert not page.find_all('form', action='/close/assertion/adjust')
    assert 'card balance' in page.text.lower()
    fields = dict(account_id=card, asof_date=ASOF, actor='fixture', reason='cannot force credit',
                  confirm_adjustment='1', operation_key='unproven')
    assert client.post('/close/assertion/adjust', data={**fields, 'month': MONTH}).status_code == 409
    assert client.post('/recon/assertion/adjust', data={**fields, 'override': '1'}).status_code == 409
    assert snapshot(app_env) == before


@pytest.mark.parametrize('surface', ['queue', 'close', 'signoff'])
def test_forced_card_tie_still_needs_balance_evidence(client, app_env, guide, surface):
    queue, close = guide
    with engine.write_tx(app_env) as conn:
        card = _account(conn, 'Generated card', kind='credit')
        _expense(conn, account_id=card, category_id=_category(conn), amount_cents=3000, posted_on='2026-05-10')
        _post(conn, card, '2026-05-31', 6000, source='adjustment', flow_kind='adjustment')
        doc, pending = _pending_zero_activity_statement(conn, card, ASOF, 3000)
        _approve(conn, pending)
    _waive_required_matrix(app_env, MONTH)
    row = _get(client, f'/api/reconcile/assertions/{card}/{ASOF}')
    assert row['status'] == 'tie' and row['ledger_cents'] == row['asserted_cents'] == 3000
    assert row['blocked_by'] == 'unproven_credit_sign' and not row['actions']
    assert row['statement_evidence']['review_state'] == 'approved'
    if surface == 'queue':
        with engine.read_conn(app_env) as conn:
            check, = assertions.scan_assertion_exceptions(conn, month=MONTH, account_id=card)
            assert check.is_exception and check.status == 'tie' and check.reason_code == row['blocked_by']
        assert _get(client, queue)['balance_discrepancies'] == [row]
        return
    state = _get(client, close)
    assert not state['statement_blocker_count'] and not state['statement_setup_required']
    if surface == 'signoff':
        refused = client.post('/close/signoff', data=_signoff_data(month=MONTH))
        assert refused.status_code == 400 and 'acknowledge every active exception' in refused.json()['detail']
        assert not _get(client, close)['locked']
        return
    item, = state['exceptions']
    assert item['subject_kind'] == 'balance_assertion' and item['exception_type'] == 'evidence_gap'
    assert item['affected_ids']['assertion_id'] == row['assertion_id']
    assert item['affected_ids']['source_document_id'] == doc
    assert item['evidence']['blocked_by'] == row['blocked_by'] and item['evidence']['delta_cents'] == 0
    assert 'signoff' not in state['allowed_actions']
    web = TestClient(client.app)
    page = document(web.get(f'/close?month={MONTH}'))
    assert 'card balance' in page.text.lower() and 'Close cleanly' not in page.text
    link = one(page, 'a', href=f'/review/statement/{doc}')
    assert web.get(link.attrs['href']).status_code == 200
    path = item['allowed_actions']['acknowledge']
    assert client.post(path, data=ACK | {'month': MONTH}).status_code == 303
    assert client.post('/close/signoff', data=_signoff_data(month=MONTH)).status_code == 303
    saved = _get(client, close)
    assert saved['close_state'] == 'closed_with_exceptions'
    frozen, = saved['exceptions']
    assert frozen['is_acknowledged'] and frozen['evidence'] == item['evidence']
    live, = saved['locked_assertions']
    assert live['blocked_by'] == row['blocked_by'] and not live['allowed_actions']
    locked = document(web.get(f'/close?month={MONTH}'))
    assert not locked.find_all('form', action='/close/assertion/adjust')
    finding = one(locked, 'article', **{'data-assertion-account-id': str(card)})
    assert finding.attrs['data-exception-class'] == 'evidence_gap' and 'live difference' not in finding.text


@pytest.mark.parametrize('original, corrected', [(ASOF, '2026-06-29'), ('2026-06-29', ASOF)])
def test_corrected_card_date_retires_only_the_active_finding(client, app_env, guide, original, corrected):
    queue, close = guide
    with engine.write_tx(app_env) as conn:
        card = _account(conn, 'Generated card', kind='credit')
        doc, pending = _pending_zero_activity_statement(conn, card, original)
        approved = _approve(conn, pending)
    path = f'/api/reconcile/assertions/{card}/'
    old = _get(client, path + original)
    assert old['blocked_by'] == 'tie'
    with engine.write_tx(app_env) as conn:
        pending = _correct_closing_date(conn, approved, corrected)
    draft, = _get(client, queue)['balance_discrepancies']
    assert draft['assertion_id'] == old['assertion_id'] and draft['blocked_by'] == 'statement_evidence_changed'
    with engine.write_tx(app_env) as conn:
        _approve(conn, pending)
    _waive_required_matrix(app_env, MONTH)
    current = _get(client, path + corrected)
    assert current['source_document_id'] == doc and current['blocked_by'] == 'tie'
    assert not _get(client, queue)['balance_discrepancies']
    assert not _get(client, close)['exceptions']
    assert client.post('/close/signoff', data=_signoff_data(month=MONTH)).status_code == 303
    locked = _get(client, close)
    assert locked['close_state'] == 'clean_closed' and not locked['locked_assertions']
    retained = _get(client, old['readback'])
    assert retained['assertion_id'] == old['assertion_id'] and retained['source_document_id'] == doc
    assert retained['blocked_by'] == 'statement_evidence_changed' and not retained['actions']


def test_card_gap_acknowledgement_tracks_independent_balance(client, app_env, guide):
    _, close = guide
    with engine.write_tx(app_env) as conn:
        card = _account(conn, 'Generated card', kind='credit')
        purchase = _expense(conn, account_id=card, category_id=_category(conn), amount_cents=3000,
                            posted_on='2026-05-10')
        forced = _post(conn, card, '2026-05-31', 6000, source='adjustment', flow_kind='adjustment')
        _, pending = _pending_zero_activity_statement(conn, card, ASOF, 3000)
        _approve(conn, pending)
    _waive_required_matrix(app_env, MONTH)
    gap, = _get(client, close)['exceptions']
    assert gap['evidence']['blocked_by'] == 'unproven_credit_sign'
    assert gap['evidence']['ledger_cents'] == gap['evidence']['asserted_cents'] == 3000
    ack = ACK | {'month': MONTH}
    path = gap['allowed_actions']['acknowledge']
    assert client.post(path, data=ack).status_code == 303
    reviewed = _get(client, close)
    item, = reviewed['exceptions']
    assert item['exception_token'] == gap['exception_token'] and item['is_acknowledged']
    signoff = reviewed['allowed_actions']['signoff']
    with engine.write_tx(app_env) as conn:
        assert not repo_close.is_month_locked(conn, '2026-05')
        for txn, cents in [(purchase, -4000), (forced, 7000)]:
            conn.execute('UPDATE transactions SET amount_cents=? WHERE id=?', (cents, txn))
            conn.execute('UPDATE transaction_splits SET amount_cents=? WHERE transaction_id=?', (cents, txn))
    changed = _get(client, close)
    fresh, = changed['exceptions']
    assert fresh['evidence']['blocked_by'] == 'unproven_credit_sign'
    assert fresh['evidence']['ledger_cents'] == fresh['evidence']['asserted_cents'] == 3000
    assert fresh['exception_token'] != gap['exception_token']
    assert not fresh['is_acknowledged'] and fresh['acknowledgement_id'] is None
    assert 'signoff' not in changed['allowed_actions']
    assert client.post(path, data=ack).status_code == 404
    refused = client.post(signoff, data=_signoff_data(month=MONTH))
    assert refused.status_code == 400 and 'acknowledge every active exception' in refused.json()['detail']
    assert not _get(client, close)['locked']
    ack['operation_key'] = 'generated-recheck'
    assert client.post(fresh['allowed_actions']['acknowledge'], data=ack).status_code == 303
    assert client.post(signoff, data=_signoff_data(month=MONTH)).status_code == 303
    assert _get(client, close)['close_state'] == 'closed_with_exceptions'


@pytest.mark.parametrize('cents', [-3000, 0, 3000])
def test_independently_verified_card_tie_can_close_cleanly(client, app_env, guide, cents):
    queue, close = guide
    with engine.write_tx(app_env) as conn:
        card = _account(conn, 'Generated card', kind='credit')
        if cents:
            _post(conn, card, '2026-05-10', cents, source='manual', flow_kind='adjustment')
        _, pending = _pending_zero_activity_statement(conn, card, ASOF, cents)
        _approve(conn, pending)
    _waive_required_matrix(app_env, MONTH)
    assert _get(client, f'/api/reconcile/assertions/{card}/{ASOF}')['blocked_by'] == 'tie'
    assert not _get(client, queue)['balance_discrepancies']
    assert not _get(client, close)['exceptions']
    assert client.post('/close/signoff', data=_signoff_data(month=MONTH)).status_code == 303
    assert _get(client, close)['close_state'] == 'clean_closed'


def test_card_sign_uses_independent_splits_not_an_earlier_adjustment(client, app_env, guide):
    queue, _ = guide
    _, review_id = _review(app_env, _parsed(confidence=0.5))
    with engine.write_tx(app_env) as conn:
        review = repo_statement_reviews.get_review(conn, review_id)
        card = review['account_id']
        _require_monthly_statements(conn, card, MONTH)
        repo_statement_reviews.approve(conn, review_id, expected_revision=review['revision'], actor='fixture',
                                       reason='verified statement', override_reason='checked all rows')
        _post(conn, card, '2026-05-15', -11000, source='adjustment', flow_kind='adjustment')
    # A historical adjustment makes the arithmetic tie but cannot prove the sign.
    tied = _get(client, f'/api/reconcile/assertions/{card}/{ASOF}')
    assert tied['status'] == 'tie' and tied['blocked_by'] == 'unproven_credit_sign'
    with engine.write_tx(app_env) as conn:
        _expense(conn, account_id=card, category_id=_category(conn), amount_cents=11000)
    row, = _get(client, queue)['balance_discrepancies']
    assert row['statement_evidence']['review_state'] == 'approved_with_override'
    assert row['asserted_cents'] == -11000 and row['projected_amount_cents'] == 11000
    action = row['actions']['adjust']
    assert client.post(action['path'], data={**action['fields'], 'confirm_adjustment': '1'}).status_code == 303
    _verify(client, row, 11000)


@pytest.mark.parametrize('mode', ['legacy', 'reviewed', 'direct'])
def test_late_activity_retires_only_existing_adjustment_in_place(client, app_env, guide, mode):
    queue, _ = guide
    with engine.write_tx(app_env) as conn:
        account = _account(conn)
        repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=-900)
        first = adjust.create_adjustment(conn, account_id=account, asof_date=ASOF)
        assert first.status == 'created' and first.amount_cents == -900
        _expense(conn, account_id=account, category_id=_category(conn), amount_cents=900)
    row, = _get(client, queue)['balance_discrepancies']
    assert row['adjustment_cents'] == 900 and row['projected_amount_cents'] == 0
    if mode == 'legacy':
        response = client.post('/recon/assertion/adjust', data={'account_id': account, 'asof_date': ASOF})
        assert response.status_code == 303
    elif mode == 'reviewed':
        action = row['actions']['adjust']
        assert client.post(action['path'], data={**action['fields'], 'confirm_adjustment': '1'}).status_code == 303
    else:
        with engine.write_tx(app_env) as conn:
            retired = adjust.create_adjustment(conn, account_id=account, asof_date=ASOF)
            assert retired.status == 'rebooked' and retired.amount_cents == 0
    assert _verify(client, row, 0) == first.transaction_id
    assert _get(client, row['readback'])['adjustment']['split_id'] == row['adjustment']['split_id']
    with engine.write_tx(app_env) as conn:
        assert adjust.create_adjustment(conn, account_id=account, asof_date=ASOF).status == 'tie'
        audit = [r for r in repo_close.list_audit(conn, MONTH) if r['field'] == 'reconciliation_adjustment']
        assert [(r['entity_id'], r['old_value'], r['new_value']) for r in audit] == [
            (first.transaction_id, None, '-900'), (first.transaction_id, '-900', '0'),
        ]


def test_retired_adjustment_is_history_not_a_close_exception(client, app_env, guide):
    queue, close = guide
    _waive_required_matrix(app_env, MONTH)
    with engine.write_tx(app_env) as conn:
        account = repo_ledger.ensure_default_account(conn)
        opening = assertions.ledger_balance_cents(conn, account, ASOF)
        repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=opening - 3300)
        first = adjust.create_adjustment(conn, account_id=account, asof_date=ASOF)
    active, = _get(client, close)['exceptions']
    assert active['exception_type'] == 'manual_adjustment' and active['amount_cents'] == -3300
    assert active['affected_ids']['transaction_id'] == first.transaction_id
    _add_categorized_expense(app_env, month=MONTH)
    row, = _get(client, queue)['balance_discrepancies']
    action = row['actions']['adjust']
    assert row['projected_amount_cents'] == 0
    assert client.post(action['path'], data={**action['fields'], 'confirm_adjustment': '1'}).status_code == 303
    assert _verify(client, row, 0) == first.transaction_id
    assert _get(client, row['readback'])['adjustment']['split_id'] == row['adjustment']['split_id']
    ready = _get(client, close)
    assert not ready['exceptions'] and ready['acknowledgement_count'] == 0
    page = document(TestClient(client.app).get(f'/close?month={MONTH}'))
    assert not page.find_all('article', **{'data-exception-class': 'manual_adjustment'})
    assert '-3300 → 0' in page.text and 'Close cleanly' in page.text
    assert client.post(ready['allowed_actions']['signoff'], data=_signoff_data(month=MONTH)).status_code == 303
    saved = _get(client, close)
    assert saved['close_state'] == 'clean_closed' and saved['exception_count'] == 0
    assert _verify(client, row, 0) == first.transaction_id


@pytest.mark.parametrize('change', ['manual', 'unaudited', 'extra_split', 'moved', 'reactivated', 'stale_audit'])
def test_zero_alone_cannot_retire_a_close_exception(client, app_env, guide, change):
    queue, close = guide
    with engine.write_tx(app_env) as conn:
        account = _account(conn)
        repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=-900)
        txn = adjust.create_adjustment(conn, account_id=account, asof_date=ASOF).transaction_id
        _expense(conn, account_id=account, category_id=_category(conn), amount_cents=900)
        if change == 'unaudited':
            conn.execute('UPDATE transactions SET amount_cents=0 WHERE id=?', (txn,))
            conn.execute('UPDATE transaction_splits SET amount_cents=0 WHERE transaction_id=?', (txn,))
        else:
            assert adjust.create_adjustment(conn, account_id=account, asof_date=ASOF).amount_cents == 0
            if change == 'manual':
                conn.execute("UPDATE transactions SET source='manual' WHERE id=?", (txn,))
            elif change == 'extra_split':
                repo_ledger.insert_split(conn, transaction_id=txn, category_id=_category(conn), amount_cents=0)
            elif change == 'moved':
                conn.execute("UPDATE transactions SET posted_on='2026-06-29' WHERE id=?", (txn,))
            else:
                _expense(conn, account_id=account, category_id=_category(conn), amount_cents=100, external_id='late')
                assert adjust.create_adjustment(conn, account_id=account, asof_date=ASOF).amount_cents == 100
                if change == 'stale_audit':
                    # A later manual zero must not inherit a previous retirement.
                    retired = [r for r in repo_close.list_audit(conn, MONTH) if r['new_value'] == '0'][-1]
                    conn.execute('UPDATE transactions SET amount_cents=0, notes=? WHERE id=?', (retired['reason'], txn))
                    conn.execute('UPDATE transaction_splits SET amount_cents=0 WHERE transaction_id=?', (txn,))
    state = _get(client, close)
    if change in ('extra_split', 'moved'):
        conflict, = _get(client, queue)['balance_discrepancies']
        assert conflict['status'] == 'tie' and conflict['blocked_by'] == 'adjustment_conflict'
        gap, = [e for e in state['exceptions'] if e['subject_kind'] == 'balance_assertion']
        assert gap['evidence']['blocked_by'] == 'adjustment_conflict'
    item, = [e for e in state['exceptions'] if e['exception_type'] == 'manual_adjustment']
    assert item['affected_ids']['transaction_id'] == txn
    assert item['amount_cents'] == (100 if change == 'reactivated' else 0)


def test_open_balance_create_and_rebook_exact_signed_split(client, app_env, guide):
    queue, _ = guide
    account = _seed_under_exception(app_env)
    with engine.write_tx(app_env) as conn:
        other = _account(conn, 'Generated second account')
        repo_assertions.record_assertion(conn, account_id=other, asof_date=ASOF, asserted_cents=0)
        repo_assertions.record_assertion(conn, account_id=account, asof_date='2026-05-31', asserted_cents=3)
    before = snapshot(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    assert row['account_id'] == account and row['asof_date'] == ASOF and row['currency'] == 'CAD'
    assert row['status'] == 'under' and row['adjustment'] is None
    assert (row['ledger_cents'], row['asserted_cents'], row['delta_cents']) == (-100000, -90000, -10000)
    assert row['adjustment_cents'] == row['projected_amount_cents'] == 10000
    assert row['readback'] == f'/api/reconcile/assertions/{account}/{ASOF}'
    assert _get(client, row['readback']) == row
    assert snapshot(app_env) == before
    action = row['actions']['adjust']
    assert action['path'] == '/recon/assertion/adjust'
    fields = {**action['fields'], 'confirm_adjustment': '1'}
    assert client.post(action['path'], data=fields).status_code == 303
    assert not _get(client, queue)['balance_discrepancies']
    txn_id = _verify(client, row, 10000)
    tied = _get(client, f'/api/reconcile/assertions/{other}/{ASOF}')
    assert tied['status'] == 'tie' and tied['adjustment'] is None and not tied['actions']
    with engine.write_tx(app_env) as conn:
        repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=-110000)
    revised, = _get(client, queue)['balance_discrepancies']
    assert revised['status'] == 'over' and revised['adjustment']['transaction_id'] == txn_id
    assert revised['adjustment_cents'] == -20000 and revised['projected_amount_cents'] == -10000
    before = snapshot(app_env)
    assert client.post(action['path'], data=fields).status_code == 409
    assert snapshot(app_env) == before
    rebook = revised['actions']['adjust']
    assert client.post(rebook['path'], data={**rebook['fields'], 'confirm_adjustment': '1'}).status_code == 303
    assert _verify(client, revised, -10000) == txn_id


@pytest.mark.parametrize('locked', [False, True])
def test_reviewed_balance_cannot_change_before_confirmation(client, app_env, guide, monkeypatch, locked):
    queue, close = guide
    account = _seed_under_exception(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    open_action = row['actions']['adjust']
    extra = {'confirm_adjustment': '1'}
    if locked:
        with engine.write_tx(app_env) as conn:
            repo_close.mark_closed(conn, MONTH)
        before = snapshot(app_env)
        assert client.post(open_action['path'], data={**open_action['fields'], **extra}).status_code == 409
        assert not _get(client, row['readback'])['actions']
        state = _get(client, close)
        row, = state['locked_assertions']
        assert row['current_snapshot_id'] == state['current_snapshot_id']
        assert row['actions']['adjust']['path'] == row['allowed_actions']['adjust'] == '/close/assertion/adjust'
        assert snapshot(app_env) == before
        extra.update(actor='Generated reviewer', reason='Reviewed generated balance', operation_key='generated-reopen')
    action = row['actions']['adjust']
    fields = {**action['fields'], **extra}
    before = snapshot(app_env)
    decimal_id = str(fields['assertion_id']) + '.0'
    assert client.post(action['path'], data={**fields, 'assertion_id': decimal_id}).status_code == 422
    if locked:
        assert client.post(action['path'], data={**fields, 'asof_date': '20260630'}).status_code == 422
    for missing in ('assertion_id', 'evidence_fingerprint', *extra):
        incomplete = {k: v for k, v in fields.items() if k != missing}
        assert client.post(action['path'], data=incomplete).status_code in (400, 422)
    for invalid in ({'evidence_fingerprint': ''}, {'override': '1'}, {'amount_cents': '5'}):
        assert client.post(action['path'], data={**fields, **invalid}).status_code == 422
    assert client.post(action['path'], content='confirm_adjustment=0&' + urlencode(fields),
                       headers={'Content-Type': 'application/x-www-form-urlencoded'}).status_code == 422
    with monkeypatch.context() as ro:
        ro.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        assert not _get(client, row['readback'])['actions']
        assert not _get(client, queue)['balance_discrepancies'][0]['actions']
        if locked:
            assert not _get(client, close)['locked_assertions'][0]['actions']
        assert client.post(action['path'], data=fields).status_code == 403
    get_settings.cache_clear()
    assert snapshot(app_env) == before

    with engine.write_tx(app_env) as conn:
        if locked:
            repo_close.reopen(conn, MONTH)
            repo_close.mark_closed(conn, MONTH)
        else:
            # Same delta, changed ledger and statement. Reviewing just the proposed cents is unsafe.
            _expense(conn, account_id=account, category_id=_category(conn), amount_cents=50, external_id='late')
            repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=-90050)
    before = snapshot(app_env)
    assert client.post(action['path'], data=fields).status_code == 409
    current = (_get(client, close)['locked_assertions'][0] if locked else _get(client, row['readback']))
    assert current['delta_cents'] == row['delta_cents'] and current['adjustment'] is None
    assert current['actions']['adjust']['fields'] != action['fields']
    assert snapshot(app_env) == before
    assert client.post(action['path'], data={**current['actions']['adjust']['fields'], **extra}).status_code == 303
    _verify(client, current, 10000)
    if locked:
        assert _get(client, current['readback'])['close_state'] == 'reopened'
        reopened = _get(client, close)
        assert reopened['snapshot_reference_id'] == current['current_snapshot_id']
        assert not reopened['locked_assertions'] and reopened['current_snapshot_id'] is None


def test_readback_no_booking_is_not_a_receipt(client, app_env, guide):
    queue, close = guide
    account = _seed_under_exception(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    href = row['readback']
    action = row['actions']['adjust']
    fields = {**action['fields'], 'confirm_adjustment': '1'}
    before = snapshot(app_env)
    assert TestClient(client.app).get(href).status_code == 401
    _get(client, href + '?month=' + MONTH, 422)
    _get(client, href.replace(ASOF, '2026-06-31'), 422)
    _get(client, href.replace(ASOF, '20260630'), 422)
    _get(client, href.replace(ASOF, '2026-06-29'), 404)
    assert client.post(action['path'], data={**fields, 'month': '2026-05'}).status_code == 422
    assert client.post(action['path'], data={**fields, 'account_id': '9223372036854775808'}).status_code == 422
    assert snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (MONTH,))
    legacy = _get(client, href)
    assert legacy['blocked_by'] == 'reopen_required' and not legacy['actions']
    assert not _get(client, close)['locked_assertions']
    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, MONTH)
        repo_assertions.record_assertion(conn, account_id=account, asof_date=ASOF, asserted_cents=-100000)
    before = snapshot(app_env)
    assert client.post(action['path'], data=fields).status_code == 409
    # A compatibility submission can return 303 for an already tied balance.
    assert client.post(action['path'], data={'account_id': account, 'asof_date': ASOF}).status_code == 303
    current = _get(client, href)
    assert current['status'] == 'tie' and not current['actions'] and current['adjustment'] is None
    assert snapshot(app_env) == before


@pytest.mark.parametrize('change', ['date', 'splits', 'account'])
def test_changed_adjustment_cannot_be_claimed_or_overwritten(client, app_env, guide, change):
    queue, _ = guide
    account = _seed_under_exception(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    action = row['actions']['adjust']
    assert client.post(action['path'], data={**action['fields'], 'confirm_adjustment': '1'}).status_code == 303
    txn = _verify(client, row, 10000)
    with engine.write_tx(app_env) as conn:
        _expense(conn, account_id=account, category_id=_category(conn), amount_cents=50, external_id='late')
    held = _get(client, row['readback'])['actions']['adjust']
    with engine.write_tx(app_env) as conn:
        if change == 'date':
            conn.execute("UPDATE transactions SET posted_on='2026-05-31' WHERE id=?", (txn,))
            repo_close.mark_closed(conn, '2026-05')
        elif change == 'account':
            conn.execute('UPDATE transactions SET account_id=? WHERE id=?', (_account(conn, 'Other'), txn))
        else:
            conn.execute('UPDATE transaction_splits SET amount_cents=5000 WHERE transaction_id=?', (txn,))
            conn.execute('INSERT INTO transaction_splits(transaction_id, category_id, amount_cents) VALUES (?,?,5000)',
                         (txn, _category(conn)))
    before = snapshot(app_env)
    conflict = _get(client, row['readback'])
    assert conflict['blocked_by'] == 'adjustment_conflict' and conflict['adjustment'] is None
    assert not conflict['actions'] and conflict['projected_amount_cents'] is None
    assert client.post(held['path'], data={**held['fields'], 'confirm_adjustment': '1'}).status_code == 409
    assert snapshot(app_env) == before


@pytest.mark.parametrize(('active', 'currency', 'reason'), [
    (0, 'CAD', 'inactive_account'), (1, 'USD', 'unsupported_currency'),
])
def test_reviewed_account_must_still_be_eligible(client, app_env, guide, active, currency, reason):
    queue, _ = guide
    account = _seed_under_exception(app_env)
    row, = _get(client, queue)['balance_discrepancies']
    held = row['actions']['adjust']
    with engine.write_tx(app_env) as conn:
        conn.execute('UPDATE accounts SET is_active=?, currency=? WHERE id=?', (active, currency, account))
    before = snapshot(app_env)
    current = _get(client, row['readback'])
    assert current['blocked_by'] == reason and not current['actions']
    assert client.post(held['path'], data={'account_id': account, 'asof_date': ASOF}).status_code == 409
    assert client.post(held['path'], data={**held['fields'], 'confirm_adjustment': '1'}).status_code == 409
    assert snapshot(app_env) == before
