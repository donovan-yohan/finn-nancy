"""Generated keyed backlog workflow. No worker startup or network inference."""
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.backlog.jobs import JobConflict
from app.config import Settings, get_settings
from app.db import engine, repo_actions, repo_close, repo_jobs, repo_ledger
from app.workers.handlers import handle_job
from tests.test_backlog import _confirm_seed_expenses, _groceries_neighbors, _insert_backlog_txn
from tests.test_namako_finance import expense


@pytest.fixture
def keyed(app_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    key = str(uuid4())
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    from app.web.app import create_app

    return TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)


def _read(response):
    assert response.status_code == 200
    assert response.headers['X-FN-Caller'] == 'api'
    assert response.headers['Cache-Control'] == 'no-store'
    assert 'private-sentinel' not in response.text
    return response.json()


def _workflow(keyed):
    workflow = _read(keyed.get('/api/help'))['workflows']['category_review']
    assert workflow['start'] == 'GET /api/queues/approvals'
    assert workflow['operations'][workflow['start']]
    _read(keyed.get(workflow['start'].split()[1]))
    return workflow['operations']


def test_discover_unresolved_splits_and_proposal_without_changing_ledger(keyed, app_env, expense):
    multi, first, other, target = expense
    single = _insert_backlog_txn(app_env, description='private-sentinel')
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE transactions SET recon_status='cleared' WHERE id=?", (single,))
        proposal = repo_actions.enqueue_proposal(
            conn, kind='recategorization', payload={'transaction_id': single, 'to_category_id': target},
            evidence={'notes': 'private-sentinel'}, rationale='private-sentinel', agent_run_id='backlog:test',
        )
    operations = _workflow(keyed)
    inspect = operations['GET /api/backlog']
    assert all(term in inspect for term in ('include_closed', 'next_page', '409', 'restart'))
    data = _read(keyed.get('/api/backlog'))
    assert not data['include_closed'] and not data['read_only']
    splits = [row for row in data['rows'] if row['transaction_id'] == multi]
    assert [(r['transaction_split_id'], r['split_amount_cents']) for r in splits] == [(first, -800), (other, -400)]
    assert all(not r['mutation_supported'] and r['proposal_id'] is None for r in splits)
    row, = [r for r in data['rows'] if r['transaction_id'] == single]
    assert row['mutation_supported'] and row['has_active_recategorization']
    assert row['recon_status'] == 'cleared' and row['resolution_status'] == 'unresolved'
    assert row['currency'] == 'CAD' and row['split_amount_cents'] == -1234
    assert row['proposal_id'] == proposal
    assert row['proposal_href'] == f'/api/finance/proposals/{proposal}'
    assert keyed.get(row['proposal_href']).json()['status'] == 'proposed'
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, '2026-06')
    assert not any(r['transaction_id'] == multi for r in _read(keyed.get('/api/backlog'))['rows'])
    expanded = _read(keyed.get('/api/backlog?include_closed=1'))
    assert expanded['include_closed']
    assert {r['transaction_split_id'] for r in expanded['rows'] if r['transaction_id'] == multi and r['closed']} == {first, other}
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT id FROM jobs').fetchall()


def test_job_receipt_recovery_past_recent_list_and_real_proposal(keyed, app_env, monkeypatch):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions',
                        lambda *args, **kwargs: _groceries_neighbors())
    operations = _workflow(keyed)
    submit = operations['POST /api/backlog/suggest']
    assert all(field in submit for field in ('operation_key', 'include_closed', 'limit', 'open', 'retries'))
    assert 'job_id' in operations['GET /api/backlog/requests/{operation_key}']
    assert 'proposal_ids' in operations['GET /api/backlog/jobs/{job_id}']
    before = _read(keyed.get(f'/api/finance/transactions/{txn}'))['splits']
    command = {'operation_key': str(uuid4()), 'limit': 1}
    path = '/api/backlog/suggest'
    receipt = _read(keyed.post(path, json=command))
    job_id = receipt['job_id']
    status = f'/api/backlog/jobs/{job_id}'
    assert receipt == {'job_id': job_id, 'limit': 1, 'include_closed': False, 'status_href': status}
    assert keyed.get(status + '.0').status_code == 422
    assert _read(keyed.get(status)) == {**receipt, 'status': 'pending', 'attempts': 0,
                                        'proposal_ids': [], 'next_page': None}
    for _ in range(6):
        assert keyed.post('/backlog/suggest', data={'limit': 'all', 'include_closed': '1'}).status_code == 200
    assert f'#{job_id} ·' not in keyed.get('/backlog/status').text
    recovered = _read(keyed.get('/api/backlog/requests/' + command['operation_key']))
    assert recovered == receipt
    assert keyed.post(path, json={**command, 'include_closed': True}).status_code == 409
    assert _read(keyed.post(path, json=command)) == receipt
    with engine.write_tx(app_env) as conn:
        ids = [row['id'] for row in conn.execute('SELECT id FROM jobs ORDER BY id')]
        assert len(ids) == 7 and ids[0] == job_id
        job = repo_jobs.claim_next(conn)
        assert job['id'] == job_id and job['type'] == 'backlog_suggest'
    assert _read(keyed.get(status))['status'] == 'running'
    summary = handle_job(app_env, job, llm=None)
    assert summary['suggested'] == 1 and summary['errors'] == 0
    with engine.write_tx(app_env) as conn:
        repo_jobs.mark_done(conn, job_id)
        proposal = conn.execute('SELECT id FROM proposed_actions').fetchone()['id']
    assert _read(keyed.get(status)) == {**receipt, 'status': 'done', 'attempts': 1,
                                        'proposal_ids': [proposal], 'next_page': None}
    assert keyed.get(f'/api/finance/proposals/{proposal}').raise_for_status().json()['status'] == 'proposed'
    assert _read(keyed.get(f'/api/finance/transactions/{txn}'))['splits'] == before
    sibling = _read(keyed.get(f'/api/backlog/jobs/{ids[1]}'))
    assert sibling['proposal_ids'] == [] and sibling['limit'] == 100_000 and sibling['include_closed']


def _claim(path, receipt, *, recover=False):
    with engine.write_tx(path) as conn:
        if recover:
            assert repo_jobs.recover_orphans(conn) == 1
        claim = repo_jobs.claim_next(conn)
        assert claim is not None and claim['id'] == receipt['job_id']
        return claim


@pytest.mark.parametrize('interruption', ['after_batch', 'mid_batch'])
def test_orphan_keeps_original_candidates_even_after_rejection(keyed, app_env, monkeypatch, interruption):
    _confirm_seed_expenses(app_env)
    first = _insert_backlog_txn(app_env, external_id='generated:first', amount_cents=-300)
    second = _insert_backlog_txn(app_env, external_id='generated:second', amount_cents=-200)
    limit = 1 if interruption == 'after_batch' else 2
    command = {'operation_key': str(uuid4()), 'limit': limit}
    path = '/api/backlog/suggest'
    receipt = _read(keyed.post(path, json=command))
    claim = _claim(app_env, receipt)
    calls = []

    def neighbors(conn, *, txn_id, k):
        calls.append(txn_id)
        if calls == [first, second]:
            raise InterruptedErrorForTest
        return _groceries_neighbors()

    class InterruptedErrorForTest(BaseException):
        pass  # A process stop, not a recoverable suggestion error.

    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions', neighbors)
    if interruption == 'mid_batch':
        with pytest.raises(InterruptedErrorForTest):
            handle_job(app_env, claim, llm=None)
    else:
        assert handle_job(app_env, claim, llm=None)['suggested'] == 1
    status = receipt['status_href']
    prior, = _read(keyed.get(status))['proposal_ids']
    pending, = _read(keyed.get('/api/queues/approvals'))['rows']
    assert pending['proposal_id'] == prior and pending['category_change']['transaction_id'] == first
    assert keyed.post(pending['forms']['reject'], data={'feedback': 'Generated rejection'}).status_code == 303
    assert keyed.get(pending['detail_href']).json()['status'] == 'rejected'
    larger = _insert_backlog_txn(app_env, external_id='generated:larger', amount_cents=-500)
    assert _read(keyed.get('/api/backlog/requests/' + command['operation_key'])) == receipt
    assert _read(keyed.post(path, json=command)) == receipt
    assert keyed.post(path, json={**command, 'limit': 3}).status_code == 409
    resumed = handle_job(app_env, _claim(app_env, receipt, recover=True), llm=None)
    assert len(_read(keyed.get(status))['proposal_ids']) == limit
    assert larger not in calls and calls.count(first) == 1
    assert resumed['suggested'] == limit - 1
    assert handle_job(app_env, _claim(app_env, receipt, recover=True), llm=None)['suggested'] == 0
    with engine.write_tx(app_env) as conn:
        repo_jobs.mark_done(conn, claim['id'])
    final = _read(keyed.get(status))
    assert final['attempts'] == 3 and final['status'] == 'done'
    ids = final['proposal_ids']
    assert ids[0] == prior
    assert [keyed.get(f'/api/finance/proposals/{pid}').json()['payload']['transaction_id']
            for pid in ids] == [first, second][:limit]
    # A separately authorized batch can select the new largest candidate.
    fresh = _read(keyed.post(path, json={'operation_key': str(uuid4()), 'limit': 1}))
    next_job = _claim(app_env, fresh)
    assert next_job['id'] != claim['id']
    assert handle_job(app_env, next_job, llm=None)['suggested'] == 1
    new_id, = _read(keyed.get(fresh['status_href']))['proposal_ids']
    assert keyed.get(f'/api/finance/proposals/{new_id}').json()['payload']['transaction_id'] == larger
    assert _read(keyed.get(status)) == final


def test_orphan_does_not_reopen_an_empty_selection(keyed, app_env, monkeypatch):
    _confirm_seed_expenses(app_env)
    command = {'operation_key': str(uuid4()), 'limit': 1}
    receipt = _read(keyed.post('/api/backlog/suggest', json=command))
    claim = _claim(app_env, receipt)
    assert handle_job(app_env, claim, llm=None)['scanned'] == 0
    _insert_backlog_txn(app_env)
    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions',
                        lambda *args, **kwargs: _groceries_neighbors())
    assert handle_job(app_env, _claim(app_env, receipt, recover=True), llm=None)['scanned'] == 0
    assert _read(keyed.get(receipt['status_href']))['proposal_ids'] == []


@pytest.mark.parametrize('legacy', [True, False])
def test_include_closed_cannot_spend_open_suggestion_limit_on_locked_row(keyed, app_env, monkeypatch, legacy):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    open_txn = _insert_backlog_txn(app_env, amount_cents=-100, external_id='generated:open')
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE transactions SET posted_on='2026-05-03' WHERE id=?", (open_txn,))
        if legacy:
            conn.execute("INSERT INTO closed_periods(month, status) VALUES ('2026-04', 'closed')")
        else:
            repo_close.mark_closed(conn, '2026-04')
    rows = _read(keyed.get('/api/backlog?include_closed=1'))['rows']
    assert [(r['transaction_id'], r['closed']) for r in rows] == [(txn, True), (open_txn, False)]
    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions',
                        lambda *args, **kwargs: _groceries_neighbors())
    command = {'operation_key': str(uuid4()), 'limit': 1, 'include_closed': True}
    receipt = _read(keyed.post('/api/backlog/suggest', json=command))
    claim = _claim(app_env, receipt)
    result = handle_job(app_env, claim, llm=None)
    assert result['scanned'] == 1 and result['errors'] == 0
    assert _read(keyed.get('/api/backlog/requests/' + command['operation_key'])) == receipt
    assert receipt['include_closed'] and receipt['limit'] == 1
    proposal, = _read(keyed.get(receipt['status_href']))['proposal_ids']
    assert keyed.get(f'/api/finance/proposals/{proposal}').json()['payload']['transaction_id'] == open_txn


@pytest.mark.parametrize('caller', ['web_ui', 'api'])
@pytest.mark.parametrize('changed', [True, False])
def test_held_backlog_approval_requires_unchanged_purchase(keyed, app_env, monkeypatch, changed, caller):
    from tests.test_design_evidence import Forms

    web = TestClient(keyed.app, follow_redirects=False)
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions',
                        lambda *args, **kwargs: _groceries_neighbors())
    receipt = _read(keyed.post('/api/backlog/suggest', json={'operation_key': str(uuid4())}))
    claim = _claim(app_env, receipt)
    assert handle_job(app_env, claim, llm=None)['suggested'] == 1
    with engine.write_tx(app_env) as conn:
        repo_jobs.mark_done(conn, claim['id'])
    proposal_id, = _read(keyed.get(receipt['status_href']))['proposal_ids']
    row, = _read(keyed.get('/api/queues/approvals'))['rows']
    assert row['proposal_id'] == proposal_id and row['category_change']['transaction_id'] == txn
    approve = row['forms']['approve']
    form = Forms(web.get('/backlog').raise_for_status().text).at(approve)
    assert form['method'] == 'post' and not form['fields']
    assert any('disabled' not in button for button in form['buttons'])
    if changed:
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE transactions SET description='Different purchase' WHERE id=?", (txn,))
    before = _snapshot(app_env)
    result = keyed.post(approve) if caller == 'api' else web.post(form['action'])
    assert result.headers['X-FN-Caller'] == caller
    detail = keyed.get(row['detail_href']).raise_for_status().json()
    assert detail['status'] == ('proposed' if changed else 'approved')
    if not changed:
        assert result.status_code == 303
        split, = _read(keyed.get(f'/api/finance/transactions/{txn}'))['splits']
        assert split['id'] == row['category_change']['split_id']
        assert split['category_id'] == row['category_change']['to_category_id']
        return
    assert result.status_code == 400
    assert _snapshot(app_env) == before
    stale, = _read(keyed.get('/api/queues/approvals'))['rows']
    assert 'approve' not in stale['forms'] and 'edit-approve' not in stale['forms']
    html = web.get('/backlog').raise_for_status().text
    assert f'id="txn-{txn}"' in html and 'Different purchase' in html and 'Suggested:' in html
    assert not any(f['action'] == approve for f in Forms(html).forms)
    assert _snapshot(app_env) == before


def test_action_instructions_distinguish_decision_forms_from_suggestion_json(keyed):
    operations = _workflow(keyed)
    assert 'JSON' in operations['POST /api/backlog/suggest']
    assert 'forms' in operations['GET /api/queues/approvals']
    assert 'expected_state_digest' in operations['GET /api/finance/proposals/{proposal_id}']
    for action, field in (('approve', 'to_category_id'), ('reject', 'feedback'),
                          ('request-evidence', 'feedback'), ('snooze', 'snoozed_until'),
                          ('revert', 'empty')):
        instructions = operations['POST /actions/{proposal_id}/' + action]
        assert '--form' in instructions and field in instructions


def test_reclaim_before_selection_and_during_inference_fences_old_attempt(keyed, app_env, monkeypatch):
    _confirm_seed_expenses(app_env)
    _insert_backlog_txn(app_env)
    receipt = _read(keyed.post('/api/backlog/suggest', json={'operation_key': str(uuid4()), 'limit': 1}))
    with engine.write_tx(app_env) as conn:
        assert repo_jobs.claim_next(conn) is not None
    claim = _claim(app_env, receipt, recover=True)
    recovered = []

    def reclaim_during_inference(*args, **kwargs):
        if not recovered:
            recovered.append(_claim(app_env, receipt, recover=True))
        return _groceries_neighbors()

    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions', reclaim_during_inference)
    with pytest.raises(JobConflict, match='claim'):
        handle_job(app_env, claim, llm=None)
    assert _read(keyed.get(receipt['status_href']))['proposal_ids'] == []
    assert handle_job(app_env, recovered[0], llm=None)['suggested'] == 1
    assert len(_read(keyed.get(receipt['status_href']))['proposal_ids']) == 1


def test_legacy_interruption_without_selection_never_starts_a_second_batch(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        job_id = repo_jobs.enqueue(conn, 'backlog_suggest', {'batch': '20260601000000', 'limit': 1})
        assert repo_jobs.claim_next(conn) is not None
    claim = _claim(app_env, {'job_id': job_id}, recover=True)
    before = _snapshot(app_env)
    with pytest.raises(JobConflict, match='untracked'):
        handle_job(app_env, claim, llm=None)
    assert _snapshot(app_env) == before
    assert _read(keyed.get(f'/api/backlog/jobs/{job_id}'))['proposal_ids'] is None


def _snapshot(path):
    with engine.read_conn(path) as conn:
        return tuple(conn.iterdump())


def test_lost_response_wrong_kind_and_failure_are_not_success(keyed, app_env):
    key = str(uuid4())
    with engine.write_tx(app_env) as conn:
        wrong = repo_jobs.enqueue(conn, 'ingest_document', {'operation_key': key, 'note': 'private-sentinel'})
        legacy = repo_jobs.enqueue(conn, 'backlog_suggest', {'batch': '20260101000000'})
        repo_jobs.mark_done(conn, wrong)
        repo_jobs.mark_done(conn, legacy)
    recover = '/api/backlog/requests/' + key
    wrong_path = f'/api/backlog/jobs/{wrong}'
    before = _snapshot(app_env)
    assert keyed.get(recover).status_code == 404
    assert keyed.get(wrong_path).status_code == 404
    assert _read(keyed.get(f'/api/backlog/jobs/{legacy}'))['proposal_ids'] is None
    assert _snapshot(app_env) == before
    # Lose the POST body. Only the operation key was saved before sending.
    assert keyed.post('/api/backlog/suggest', json={'operation_key': key, 'include_closed': True}).status_code == 200
    receipt = _read(keyed.get(recover))
    assert receipt['limit'] == 25 and receipt['include_closed']
    job_id = receipt['job_id']
    with engine.write_tx(app_env) as conn:
        assert repo_jobs.claim_next(conn)['id'] == job_id
        repo_jobs.mark_failed(conn, job_id, 'private-sentinel')
    pending = _read(keyed.get(receipt['status_href']))
    assert pending['attempts'] == 1 and pending['status'] == 'pending'
    with engine.write_tx(app_env) as conn:
        conn.execute('UPDATE jobs SET max_attempts=2, available_at=CURRENT_TIMESTAMP WHERE id=?', (job_id,))
        assert repo_jobs.claim_next(conn)['id'] == job_id
        repo_jobs.mark_failed(conn, job_id, 'private-sentinel')
    assert _read(keyed.get(receipt['status_href'])) == {
        **receipt, 'attempts': 2, 'status': 'dead', 'proposal_ids': [], 'next_page': None,
    }


def test_saved_request_refused_when_read_only_and_inspection_remains_available(keyed, app_env, monkeypatch):
    command = {'operation_key': str(uuid4()), 'limit': 2, 'include_closed': True}
    path = '/api/backlog/suggest'
    assert not _read(keyed.get('/api/backlog'))['read_only']
    prior_key = str(uuid4())
    prior = _read(keyed.post(path, json={**command, 'operation_key': prior_key}))
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    before = _snapshot(app_env)
    assert _read(keyed.get('/api/backlog'))['read_only']
    assert _read(keyed.get('/api/backlog/requests/' + prior_key)) == prior
    assert _read(keyed.get(prior['status_href']))['status'] == 'pending'
    assert keyed.post(path, json=command).status_code == 400
    assert keyed.post('/backlog/suggest', data={'limit': '2', 'include_closed': '1'}).status_code == 400
    assert _snapshot(app_env) == before


def test_no_authority_from_bad_key_or_ambiguous_fields(keyed, app_env):
    command = {'operation_key': str(uuid4())}
    path = '/api/backlog/suggest'
    before = _snapshot(app_env)
    anonymous = TestClient(keyed.app)
    for url in ('/api/backlog', '/api/backlog/jobs/1', '/api/backlog/requests/' + command['operation_key']):
        assert anonymous.get(url).status_code == 401
    assert anonymous.post(path, json=command).status_code == 401
    for url in ('/api/backlog?include_closed=true', '/api/backlog?include_closed=0&include_closed=1',
                '/api/backlog?page=0', '/api/backlog/jobs/9223372036854775808',
                '/api/backlog/jobs/1?job_id=2', '/api/backlog/requests/private-sentinel'):
        assert keyed.get(url).status_code == 422
    for bad in ({}, {'operation_key': 'private-sentinel'}, {**command, 'limit': True},
                {**command, 'limit': 100001}, {**command, 'limit': 0}, {**command, 'include_closed': '1'},
                {**command, 'approve': True}, {**command, 'transaction_id': 3}):
        response = keyed.post(path, json=bad)
        assert response.status_code == 422 and 'private-sentinel' not in response.text
    repeated = json.dumps(command)[:-1] + ',"include_closed":false,"include_closed":true}'
    assert keyed.post(path, content=repeated, headers={'content-type': 'application/json'}).status_code == 422
    assert keyed.post(path + '?include_closed=1', json=command).status_code == 422
    assert keyed.post('/backlog/suggest', data={'limit': ['1', '2']}).status_code == 422
    assert keyed.post('/backlog/suggest', json=command).status_code == 415
    assert _snapshot(app_env) == before


def test_worker_rechecks_current_candidates_after_close(keyed, app_env):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    assert [r['transaction_id'] for r in _read(keyed.get('/api/backlog'))['rows']] == [txn]
    receipt = _read(keyed.post('/api/backlog/suggest', json={'operation_key': str(uuid4())}))
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, '2026-04')
        job = repo_jobs.claim_next(conn)
    assert job['id'] == receipt['job_id']
    assert handle_job(app_env, job, llm=None)['scanned'] == 0
    with engine.write_tx(app_env) as conn:
        repo_jobs.mark_done(conn, job['id'])
        assert not conn.execute('SELECT id FROM proposed_actions').fetchall()
    result = _read(keyed.get(receipt['status_href']))
    assert result['status'] == 'done' and result['proposal_ids'] == []


@pytest.mark.parametrize('reopened', [False, True])
def test_backlog_and_worker_use_close_event_over_stale_projection(keyed, app_env, reopened, monkeypatch):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, '2026-04')
        if reopened:
            repo_close.reopen(conn, '2026-04', reason='Generated correction')
        conn.execute("UPDATE closed_periods SET status=? WHERE month='2026-04'",
                     ('closed' if reopened else 'open',))
    row, = _read(keyed.get('/api/backlog?include_closed=1'))['rows']
    assert row['transaction_id'] == txn and row['closed'] is not reopened
    assert _read(keyed.get('/api/backlog'))['rows'] == ([row] if reopened else [])
    assert (f'id="txn-{txn}"' in keyed.get('/backlog').text) is reopened
    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions',
                        lambda *args, **kwargs: _groceries_neighbors())
    receipt = _read(keyed.post('/api/backlog/suggest', json={'operation_key': str(uuid4())}))
    with engine.write_tx(app_env) as conn:
        job = repo_jobs.claim_next(conn)
    assert job is not None and job['id'] == receipt['job_id']
    summary = handle_job(app_env, job, llm=None)
    assert summary['scanned'] == summary['suggested'] == int(reopened)
    assert len(_read(keyed.get(receipt['status_href']))['proposal_ids']) == int(reopened)


@pytest.mark.parametrize('change', ['close', 'edit', 'legacy_close'])
def test_change_during_suggestion_stops_proposal(keyed, app_env, monkeypatch, change):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    command = {'operation_key': str(uuid4()), 'include_closed': change == 'legacy_close'}
    receipt = _read(keyed.post('/api/backlog/suggest', json=command))
    with engine.write_tx(app_env) as conn:
        job = repo_jobs.claim_next(conn)
    assert job is not None and job['id'] == receipt['job_id']

    def change_and_return_neighbors(*args, **kwargs):
        with engine.write_tx(app_env) as conn:
            if change == 'legacy_close':
                conn.execute("INSERT INTO closed_periods(month, status) VALUES ('2026-04', 'closed')")
            elif change == 'close':
                repo_close.mark_closed(conn, '2026-04')
            else:
                conn.execute("UPDATE transactions SET description='New purchase' WHERE id=?", (txn,))
        return _groceries_neighbors()

    monkeypatch.setattr('app.backlog.suggest.repo_embeddings.similar_transactions', change_and_return_neighbors)
    summary = handle_job(app_env, job, llm=None)
    if change in ('close', 'legacy_close'):
        assert _read(keyed.get('/api/backlog?include_closed=1'))['rows'][0]['closed']
    else:
        assert _read(keyed.get(f'/api/finance/transactions/{txn}'))['description'] == 'New purchase'
    assert summary['scanned'] == 1 and summary['errors'] == 0
    assert _read(keyed.get(receipt['status_href']))['proposal_ids'] == []


def test_backlog_distinguishes_report_labels_from_open_review(keyed, app_env):
    _confirm_seed_expenses(app_env)
    txn = _insert_backlog_txn(app_env)
    before = _read(keyed.get('/api/backlog'))
    assert [row['transaction_id'] for row in before['rows']] == [txn]
    counts = before['all_months_expense_splits']
    assert counts['uncategorized_count'] >= 1
    assert f"{counts['uncategorized_count']} of {counts['total']}" in keyed.get('/backlog').text
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, '2026-04')
    after = _read(keyed.get('/api/backlog'))
    assert after['rows'] == [] and after['all_months_expense_splits'] == counts


def _equal_purchases(app_env, count):
    _confirm_seed_expenses(app_env)
    expected = []
    with engine.write_tx(app_env) as conn:
        category = repo_ledger.ensure_uncategorized(conn)
        for index in range(count):
            txn = repo_ledger.insert_transaction(
                conn, account_id=3, posted_on='2026-04-03', description='Generated expense',
                counterparty='', amount_cents=-100, source='test', external_id=f'generated:{index}',
                source_document_id=None, source_confidence=1, flow_kind='purchase',
            )
            split = repo_ledger.insert_split(conn, transaction_id=txn, category_id=category, amount_cents=-100)
            expected.append((txn, split))
    return expected


@pytest.mark.parametrize('which, amount', [('first', -50), ('tail', -150)])
def test_backlog_restarts_when_a_non_anchor_crosses_pages(keyed, app_env, which, amount):
    expected = _equal_purchases(app_env, 101)
    first = _read(keyed.get('/api/backlog'))
    assert [r['transaction_split_id'] for r in first['rows']] == [s for _, s in expected[:0:-1]]
    continuation = {'page': first['next_page']}
    txn, split = expected[-1] if which == 'first' else expected[0]
    with engine.write_tx(app_env) as conn:
        conn.execute('UPDATE transactions SET amount_cents=? WHERE id=?', (amount, txn))
        conn.execute('UPDATE transaction_splits SET amount_cents=? WHERE id=?', (amount, split))
    stale = keyed.get('/api/backlog', params=continuation)
    assert stale.status_code == 409 and 'restart' in stale.text.lower(), stale.text
    assert stale.headers['Cache-Control'] == 'no-store'
    restarted = _read(keyed.get('/api/backlog'))
    tail = _read(keyed.get('/api/backlog', params={'page': restarted['next_page']}))
    ordered = [s for _, s in expected[::-1] if s != split]
    ordered.insert(0 if which == 'tail' else len(ordered), split)
    assert [r['transaction_split_id'] for r in restarted['rows'] + tail['rows']] == ordered
    assert tail['next_page'] is None


def test_pages_bound_both_backlog_and_correlated_results(keyed, app_env):
    expected = _equal_purchases(app_env, 101)
    first = _read(keyed.get('/api/backlog'))
    assert len(first['rows']) == 100 and first['next_page']
    continuation = {'page': first['next_page']}
    last = _read(keyed.get('/api/backlog', params=continuation))
    assert last['page'] == 2 and last['next_page'] is None
    assert [(r['transaction_id'], r['transaction_split_id']) for r in first['rows'] + last['rows']] == expected[::-1]
    receipt = _read(keyed.post('/api/backlog/suggest', json={'operation_key': str(uuid4()), 'limit': 101}))
    with engine.write_tx(app_env) as conn:
        job = repo_jobs.claim_next(conn)
        batch = json.loads(job['payload_json'])['batch']
        proposals = [repo_actions.enqueue_proposal(
            conn, kind='recategorization', payload={'transaction_id': txn, 'to_category_id': 4},
            evidence={}, agent_run_id=f'backlog:{batch}',
        ) for txn, split in expected]
        repo_jobs.mark_done(conn, job['id'])
    first = _read(keyed.get(receipt['status_href']))
    assert len(first['proposal_ids']) == 100 and first['next_page'] == 2
    last = _read(keyed.get(receipt['status_href'], params={'page': first['next_page']}))
    assert last['next_page'] is None
    assert first['proposal_ids'] + last['proposal_ids'] == proposals

    # The original page one lost a row. The final split must not silently disappear.
    pending = _read(keyed.get('/api/queues/approvals'))['rows'][0]
    assert pending['category_change']['split_id'] == expected[-1][1]
    assert keyed.post(pending['forms']['approve']).status_code == 303
    assert keyed.get(pending['detail_href']).json()['status'] == 'approved'
    remaining = _read(keyed.get('/api/backlog'))
    assert len(remaining['rows']) == 100 and remaining['next_page'] is None
    resumed = _read(keyed.get('/api/backlog', params=continuation))
    assert [r['transaction_split_id'] for r in resumed['rows']] == [expected[0][1]]
    assert resumed['next_page'] is None
    assert keyed.get('/api/backlog?page=2').status_code == 422
    assert keyed.get('/api/backlog', params={**continuation, 'include_closed': '1'}).status_code == 409
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE transactions SET posted_on='2026-04-02' WHERE id=?", (expected[1][0],))
    stale = keyed.get('/api/backlog', params=continuation)
    assert stale.status_code == 409 and 'restart' in stale.text.lower()
    restarted = _read(keyed.get('/api/backlog'))
    assert {r['transaction_split_id'] for r in restarted['rows']} == {s for _, s in expected[:-1]}
