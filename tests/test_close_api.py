"""Inspect Close through the installed client and drive the existing household forms."""
import json
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_close, repo_period_policy, repo_statement_expectations
from tests.test_close_inbox import _unmatched_line
from tests.test_close_page import (
    _acknowledge_all_preclose, _add_uncategorized_expense, _reopen_data, _signoff_data, _waive_required_matrix,
)
from tests.test_close_policy_handoff import snapshot
from tests.test_design_close import document, one
from tests.test_goal_preview_browser import _server

MONTH = '2026-05'
URL = f'/api/close/{MONTH}'
FIELDS = {'month': MONTH, 'actor': 'Generated reviewer', 'reason': 'Awaiting evidence'}
ACK = FIELDS | {'evidence_note': 'Checked generated split', 'confirm_acknowledgement': '1',
                'operation_key': 'generated-review'}
WITHDRAW = FIELDS | {'evidence_note': 'New evidence available', 'confirm_withdrawal': '1',
                     'operation_key': 'generated-withdrawal'}


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', 'generated-close-test')
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    get_settings.cache_clear()
    from app.web.app import create_app
    return TestClient(create_app(), headers={'Authorization': 'Bearer generated-close-test'}, follow_redirects=False)


def inspect(client, month=MONTH):
    response = client.get(f'/api/close/{month}')
    assert response.status_code == 200 and response.headers['x-fn-caller'] == 'api'
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['month'] == month
    return response.json()


@pytest.mark.parametrize('lock', ['legacy', 'event', 'open'])
def test_close_lock_controls_keyed_ignore_even_with_stale_projection(client, app_env, lock):
    month = '2026-06'
    with engine.write_tx(app_env) as conn:
        line = _unmatched_line(conn, account_id=1, amount_cents=-4242, status='needs_review')
    queue = f'/api/reconcile/decisions?month={month}'
    url = f'/api/reconcile/lines/{line}?month={month}'
    ignore = client.get(url).json()['actions']['ignore']
    if lock != 'open':
        with engine.write_tx(app_env) as conn:
            if lock == 'legacy':
                conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (month,))
                assert repo_period_policy.get_state(conn, month) is None
            else:
                repo_close.mark_closed(conn, month)
                conn.execute("UPDATE closed_periods SET status='open' WHERE month=?", (month,))
        before = snapshot(app_env)
        closed = inspect(client, month)
        assert closed['locked'] and closed['allowed_actions'] == {'reopen': '/close/reopen'}
        assert (closed['current_snapshot_id'] is None) == (lock == 'legacy')
        decisions = client.get(queue).json()
        detail = client.get(url).json()
        item, = [i for i in decisions['review_items'] if i['line']['id'] == line]
        refused = client.post(ignore['path'], data=ignore['fields'])
        assert refused.status_code == 409 and refused.headers['x-fn-caller'] == 'api'
        assert decisions['locked'] and detail['locked'] and item['actions'] == detail['actions'] == {}
        assert snapshot(app_env) == before
        assert client.post(closed['allowed_actions']['reopen'], data=_reopen_data(month=month)).status_code == 303
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE closed_periods SET status='closed' WHERE month=?", (month,))
        assert inspect(client, month)['close_state'] == 'reopened'
    assert not inspect(client, month)['locked'] and not client.get(queue).json()['locked']
    assert client.get(url).json()['actions']['ignore'] == ignore
    assert client.post(ignore['path'], data=ignore['fields']).status_code == 303
    assert client.get(url).json()['line']['match_status'] == 'ignored'


@pytest.mark.parametrize(('posted_on', 'method'), [
    ('2026-06-11', 'recover'), ('2026-05-31', 'recover'), ('2026-05-31', 'promote'),
])
def test_close_credit_follows_recovery_without_rewriting_saved_link(client, app_env, posted_on, method):
    month = '2026-06'
    web = TestClient(client.app)
    with engine.write_tx(app_env) as conn:
        line = _unmatched_line(conn, account_id=1, amount_cents=4242, merchant='Synthetic credit', status='needs_review')
        conn.execute('UPDATE statement_lines SET posted_on=? WHERE id=?', (posted_on, line))
    _waive_required_matrix(app_env, month)
    queue = f'/api/reconcile/decisions?month={month}'
    intake_href = f'/recon?month={month}#positive-intake-{line}'

    def follow_credit(href):
        item, = [e for e in inspect(client, month)['exceptions'] if e['exception_type'] == 'unclassified_positive_flow'
                 and e['affected_ids'].get('statement_line_id') == line]
        assert item['evidence_href'] == href
        page = document(web.get(f'/close?month={month}'))
        article, = [r for r in page.find_all('article', **{'data-exception-class': 'unclassified_positive_flow'})
                    if 'Synthetic credit' in r.text]
        link = one(article, 'a').attrs['href']
        assert link == href
        target = document(web.get(link))
        credit = one(target, id=link.split('#')[1])
        assert 'Synthetic credit' in credit.text and posted_on in credit.text and '42.42' in credit.text
        return target

    follow_credit(intake_href)
    intake, = [i for i in client.get(queue).json()['positive_flow_intake'] if i['line']['statement_line_id'] == line]
    if method == 'recover':
        action = intake['actions']['recover']
        fields = action['fields']
    else:
        action = client.get(intake['readback']).json()['actions']['promote']
        fields = action['fields'] | {'flow_kind': 'unknown'}
    response = client.post(action['path'], data=fields)
    assert response.status_code == 303 and response.headers['location'] == f'/recon?month={month}'
    txn = client.get(intake['readback']).json()['transaction']
    assert txn['flow_kind'] == 'unknown' and txn['posted_on'] == posted_on
    anchor = f"positive-flow-{txn['transaction_id']}"
    href = f'/recon?month={month}#{anchor}'
    before = snapshot(app_env)
    assert not document(web.get('/recon?month=2026-05')).find_all(id=anchor)
    assert not follow_credit(href).find_all(id=f'positive-intake-{line}')
    assert snapshot(app_env) == before
    _acknowledge_all_preclose(app_env, month=month)
    assert client.post('/close/signoff', data=_signoff_data(month=month)).status_code == 303
    before = snapshot(app_env)
    follow_credit(href)
    with engine.read_conn(app_env) as conn:
        saved = repo_period_policy.list_current_exceptions(conn, month)
        row, = [e for e in saved if e['exception_type'] == 'unclassified_positive_flow'
                and e['affected_ids'].get('statement_line_id') == line]
        assert row['resolution_href'] == intake_href and row['is_acknowledged']
    assert snapshot(app_env) == before


@pytest.mark.parametrize('surface', ['activity', 'browser', 'report', 'browser_csv', 'api_csv'])
def test_legacy_close_blocks_live_reads_until_explicit_reopen(client, app_env, surface):
    from tests.test_recon_adjustment import MONTH as june, _seed_under_exception

    account = _seed_under_exception(app_env)
    path = {
        'activity': f'/api/activity?month={june}',
        'browser': f'/statements?month={june}',
        'report': f'/api/period-statements/{june}',
        'browser_csv': f'/statements/export?month={june}&format=csv',
        'api_csv': f'/api/period-statements/{june}/export?format=csv',
    }[surface]
    with engine.write_tx(app_env) as conn:
        conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (june,))
    before = snapshot(app_env)
    closed = client.get(path)
    if surface == 'activity':
        row, = [r for r in closed.json()['rows'] if r['account_id'] == account]
        assert row['can_review'] is False
    else:
        assert closed.status_code == 409 and 'content-disposition' not in closed.headers
        if surface == 'browser':
            assert 'No saved report for this older close' in closed.text and 'Open report' not in closed.text
    assert snapshot(app_env) == before

    reopen = inspect(client, june)['allowed_actions']['reopen']
    assert client.post(reopen, data=_reopen_data(month=june)).status_code == 303
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE closed_periods SET status='closed' WHERE month=?", (june,))
    reopened = client.get(path)
    assert reopened.status_code == 200
    if surface == 'activity':
        same, = [r for r in reopened.json()['rows'] if r['activity_id'] == row['activity_id']]
        assert same['can_review'] is True
    elif surface == 'report':
        assert reopened.json()['close']['state'] == 'reopened'
    elif surface == 'browser':
        assert 'Reopened' in reopened.text
    else:
        assert reopened.headers['content-type'].startswith('text/csv') and reopened.content


def test_legacy_close_requires_explicit_reopen_before_override(client, app_env):
    from tests.test_recon_adjustment import ASOF, MONTH as june, _seed_under_exception

    account = _seed_under_exception(app_env)
    with engine.write_tx(app_env) as conn:
        conn.execute("INSERT INTO closed_periods(month, status) VALUES (?, 'closed')", (june,))
    before = snapshot(app_env)
    fields = FIELDS | {'month': june, 'account_id': account, 'asof_date': ASOF,
                       'operation_key': 'no-event', 'confirm_adjustment': '1'}
    refused = client.post('/close/assertion/adjust', data=fields)
    assert refused.status_code == 409 and 'reopen' in refused.json()['detail']
    assert not inspect(client, june)['locked_assertions']
    with engine.write_tx(app_env) as conn:
        txn = conn.execute('SELECT id FROM transactions WHERE account_id=?', (account,)).fetchone()[0]
        with pytest.raises(repo_close.MonthLockedError):
            repo_close.guard_transaction_write(conn, txn, override=True)
        with pytest.raises(repo_close.MonthLockedError):
            repo_close.guard_transaction_insert(conn, ASOF, override=True)
    assert snapshot(app_env) == before


def test_inspection_and_rendered_forms_share_statement_scope(client, app_env):
    with engine.write_tx(app_env) as conn:
        line = _unmatched_line(conn, account_id=1, amount_cents=-4242, posted_on='2026-06-01')
        doc = conn.execute("UPDATE statement_lines SET posted_on='2026-05-31' WHERE id=? RETURNING source_document_id",
                           (line,)).fetchone()[0]
    before = snapshot(app_env)
    june = inspect(client, '2026-06')
    assert june['statement_setup_required'] and june['allowed_actions'] == {'prepare': '/close/prepare'}
    assert not any(e['allowed_actions'] for e in june['exceptions'])
    assert not any(e['affected_ids'].get('statement_line_id') == line for e in inspect(client)['exceptions'])
    row, = [r for r in june['statement_matrix'] if r['account_id'] == 1]
    assert row['blocking'] and row['materialized'] and row['expectation_id']
    assert row['document_count'] == row['line_count'] == row['unresolved_line_count'] == 1
    assert row['requirement_state'] == 'required' and not row['allowed_actions']
    item, = [e for e in june['exceptions'] if e['affected_ids'].get('statement_line_id') == line]
    assert item['evidence']['match_status'] == 'unmatched' and item['amount_cents'] == -4242
    assert item['evidence_href'] == f'/recon?month=2026-06#statement-doc-{doc}'
    page = document(TestClient(client.app).get('/close?month=2026-06'))
    assert row['account_name'] in one(page, id='statement-expectation-1').text
    one(page, 'a', href=item['evidence_href'])
    assert snapshot(app_env) == before
    fields = FIELDS | {'month': '2026-06', 'confirm_prepare': '1'}
    assert client.post(june['allowed_actions']['prepare'], data=fields).status_code == 303
    ready = inspect(client, '2026-06')
    assert not ready['statement_setup_required'] and not ready['allowed_actions']
    page = document(TestClient(client.app).get('/close?month=2026-06'))
    for e in ready['exceptions']:
        path = e['allowed_actions']['acknowledge']
        assert path == f"/close/preclose-exception/{e['exception_token']}/acknowledge"
        form = one(page, 'form', action=path)
        assert one(form, 'input', name='month').attrs['value'] == '2026-06'
    waiver = next(r for r in ready['statement_matrix'] if 'waive' in r['allowed_actions'])
    waive = waiver['allowed_actions']['waive']
    one(page, 'form', action=waive)
    assert client.post(waive, data=FIELDS | {'month': '2026-06'}).status_code == 303
    waived, = [r for r in inspect(client, '2026-06')['statement_matrix'] if r['account_id'] == waiver['account_id']]
    assert waived['requirement_state'] == 'waived' and not waived['blocking']
    assert waived['allowed_actions'] == {'restore': f"/close/statement/{waiver['expectation_id']}/restore"}


def test_fn_uses_served_help_to_review_and_withdraw_without_html(client, app_env, tmp_path):
    _add_uncategorized_expense(app_env)
    _waive_required_matrix(app_env)
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}

    def api(method, path, data=None):
        args = [str(Path(__file__).resolve().parents[1] / '.venv/bin/fn'), 'api', method, path]
        if data is not None:
            args.extend(['--form', '--data', '-'])
        proc = subprocess.run(args, env=env, cwd=tmp_path, text=True, input=json.dumps(data),
                              capture_output=True, timeout=20, check=True)
        result = json.loads(proc.stdout)
        assert result['status_code'] == (303 if data else 200)
        assert result['caller'] == 'api' and result['request_id']
        if not data:
            return result['data']

    with _server() as origin:
        env.update(FN_API_URL=origin, FN_API_KEY='generated-close-test')
        guide = api('GET', '/api/help')['workflows']['close_month']
        assert guide['start'] == 'GET /api/close/{month}' and '--form' in guide['verify']
        for operation, instructions in guide['operations'].items():
            if operation.endswith(('/acknowledge', '/withdraw')):
                assert 'evidence_note' in instructions
                assert ('confirm_withdrawal=1' if operation.endswith('/withdraw') else 'confirm_acknowledgement=1') in instructions
        method, path = guide['start'].format(month=MONTH).split()
        before = api(method, path)
        item, = before['exceptions']
        assert item['exception_token'] and item['evidence']['resolution_status'] == 'unresolved'
        api('POST', item['allowed_actions']['acknowledge'], ACK)
        after = api(method, path)
        reviewed, = after['exceptions']
        assert reviewed['exception_token'] == item['exception_token'] and reviewed['is_acknowledged']
        assert reviewed['acknowledgement_actor'] == ACK['actor'] and reviewed['acknowledgement_reason'] == ACK['reason']
        assert after['acknowledgement_count'] == after['exception_count'] == 1
        assert after['allowed_actions'] == {'signoff': '/close/signoff'}
        assert reviewed['allowed_actions'] == {'withdraw': f"/close/preclose-acknowledgement/{reviewed['acknowledgement_id']}/withdraw"}
        api('POST', reviewed['allowed_actions']['withdraw'], WITHDRAW)
        assert api(method, path) == before


def test_keyed_locked_review_and_stale_actions(client, app_env):
    _add_uncategorized_expense(app_env)
    _waive_required_matrix(app_env)
    item, = inspect(client)['exceptions']
    path = item['allowed_actions']['acknowledge']
    assert client.post(path, data=ACK | {'evidence_note': ''}).status_code == 400
    assert client.post(path, data=ACK).status_code == 303
    reviewed = inspect(client)
    old = reviewed['exceptions'][0]['allowed_actions']['withdraw']
    page = document(TestClient(client.app).get(f'/close?month={MONTH}'))
    one(page, 'form', action=old)
    assert client.post(reviewed['allowed_actions']['signoff'], data=_signoff_data()).status_code == 303
    locked = inspect(client)
    assert locked['locked'] and locked['current_snapshot_id'] and locked['close_state'] == 'closed_with_exceptions'
    assert locked['allowed_actions'] == {'reopen': '/close/reopen'}
    assert not any(r['allowed_actions'] for r in locked['statement_matrix'])
    saved, = locked['exceptions']
    assert saved['exception_token'] is None and saved['evidence'] == item['evidence']
    assert saved['allowed_actions'] == {'withdraw': f"/close/exception/{saved['exception_id']}/acknowledgement/{saved['acknowledgement_id']}/withdraw"}
    assert not {'snapshot_json', 'snapshot_history', 'operation_nonce', 'audit', 'summary', 'inbox'} & locked.keys()
    assert not {'evidence_json', 'affected_ids_json', 'cycle_id', 'operation_key'} & saved.keys()
    assert ACK['evidence_note'] not in json.dumps(locked)
    before = snapshot(app_env)
    assert client.post(path, data=ACK).status_code == 409
    assert client.post(old, data=WITHDRAW).status_code == 409
    assert snapshot(app_env) == before
    withdraw = saved['allowed_actions']['withdraw']
    one(document(TestClient(client.app).get(f'/close?month={MONTH}')), 'form', action=withdraw)
    assert client.post(withdraw, data=WITHDRAW).status_code == 303
    updated = inspect(client)
    assert updated['current_snapshot_id'] == locked['current_snapshot_id']
    pending, = updated['exceptions']
    assert not pending['is_acknowledged'] and pending['acknowledgement_id'] is None
    ack = pending['allowed_actions']['acknowledge']
    assert ack == f"/close/exception/{saved['exception_id']}/acknowledge"
    assert client.post(ack, data=ACK | {'operation_key': 'generated-locked'}).status_code == 303
    again = inspect(client)
    assert again['exceptions'][0]['acknowledgement_id'] != saved['acknowledgement_id']
    assert client.post(withdraw, data=WITHDRAW).status_code == 409
    assert inspect(client) == again


def test_stale_token_after_waiver_and_runtime_read_only(client, app_env, monkeypatch):
    assert client.post('/close/prepare', data=FIELDS | {'confirm_prepare': '1'}).status_code == 303
    state = inspect(client)
    row = next(r for r in state['statement_matrix'] if 'waive' in r['allowed_actions'])
    item, = [e for e in state['exceptions'] if e['affected_ids'].get('expectation_id') == row['expectation_id']]
    path = item['allowed_actions']['acknowledge']
    before = snapshot(app_env)
    with monkeypatch.context() as ro:
        ro.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        ro.setattr(engine, 'write_tx', lambda *_: pytest.fail('writer admitted'))
        readonly = inspect(client)
        assert readonly['read_only'] and not readonly['allowed_actions']
        assert not any(r['allowed_actions'] for r in readonly['statement_matrix'] + readonly['exceptions'])
        for caller in (client, TestClient(client.app)):
            assert caller.post(path, data=ACK).status_code == 403
            assert caller.post(row['allowed_actions']['waive'], data=FIELDS).status_code == 403
        page = document(TestClient(client.app).get(f'/close?month={MONTH}'))
        assert not [f for f in page.find_all('form', method='post') if f.attrs['action'].startswith('/close/')]
    get_settings.cache_clear()
    assert snapshot(app_env) == before
    assert client.post(row['allowed_actions']['waive'], data=FIELDS).status_code == 303
    changed = inspect(client)
    assert item['exception_token'] not in json.dumps(changed)
    assert client.post(path, data=ACK).status_code == 404
    assert inspect(client) == changed


def test_close_read_refuses_invalid_or_ambiguous_month(client, app_env):
    before = snapshot(app_env)
    assert TestClient(client.app).get(URL).status_code == 401
    for suffix in ('2026-13', '2026-5', '0000-01', '9999-12', '2026-05%20', '2026-05?month=2026-06'):
        response = client.get(f'/api/close/{suffix}')
        assert response.status_code == 400 and response.headers['cache-control'] == 'no-store'
    assert snapshot(app_env) == before


def test_unconfigured_policy_has_the_same_account_specific_destination(client, app_env):
    with engine.write_tx(app_env) as conn:
        repo_statement_expectations.record_policy(conn, account_id=1, effective_from_month=MONTH,
                                                 configuration_state='unconfigured', actor='fixture', reason='generated')
    item, = [e for e in inspect(client)['exceptions'] if e['affected_ids'].get('account_id') == 1]
    assert item['evidence']['requirement_state'] == 'unconfigured'
    page = document(TestClient(client.app).get(f'/close?month={MONTH}'))
    row = one(page, id='statement-expectation-1')
    assert item['evidence_href'] == one(row, 'a').attrs['href'] == f'/manage/accounts/1/statement-policy?month={MONTH}#policy-review'


def test_live_assertion_on_locked_month_has_signed_override_and_readback(client, app_env, monkeypatch):
    from tests.test_recon_adjustment import ASOF, MONTH as june, _seed_locked_exception

    account = _seed_locked_exception(app_env)
    locked = inspect(client, june)
    assertion, = locked['locked_assertions']
    assert (assertion['account_id'], assertion['asof_date']) == (account, ASOF)
    assert (assertion['delta_cents'], assertion['adjustment_cents']) == (-10000, 10000)
    path = assertion['allowed_actions']['adjust']
    form = one(document(TestClient(client.app).get(f'/close?month={june}')), 'form', action=path)
    fields = FIELDS | {'month': june, 'account_id': str(account), 'asof_date': ASOF,
                       'operation_key': 'generated-override', 'confirm_adjustment': '1'}
    for key in ('month', 'account_id', 'asof_date'):
        assert one(form, 'input', name=key).attrs['value'] == fields[key]
    before = snapshot(app_env)
    with monkeypatch.context() as ro:
        ro.setenv('READ_ONLY', 'true')
        get_settings.cache_clear()
        state = inspect(client, june)
        assert not state['allowed_actions'] and not state['locked_assertions'][0]['allowed_actions']
        assert client.post(path, data=fields).status_code == 403
    get_settings.cache_clear()
    assert snapshot(app_env) == before
    assert client.post(path, data=fields).status_code == 303
    reopened = inspect(client, june)
    assert reopened['close_state'] == 'reopened' and not reopened['locked_assertions']
    assert reopened['current_snapshot_id'] is None and reopened['snapshot_reference_id'] == locked['current_snapshot_id']
    adjustment, = [e for e in reopened['exceptions'] if e['exception_type'] == 'manual_adjustment']
    assert adjustment['amount_cents'] == 10000 and set(adjustment['evidence']) == {'posted_on'}


def test_read_only_blocks_even_preparation_before_writer_admission(client, app_env, monkeypatch):
    before = snapshot(app_env)
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    monkeypatch.setattr(engine, 'write_tx', lambda *_: pytest.fail('writer admitted'))
    refused = client.post('/close/prepare', data=FIELDS | {'confirm_prepare': '1'})
    assert refused.status_code == 403 and refused.json()['detail'] == 'read_only'
    assert snapshot(app_env) == before
