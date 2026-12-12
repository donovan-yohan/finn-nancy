"""Discover server queues through keyed HTTP without running workers or scraping pages."""
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import engine, repo_actions, repo_close, repo_documents
from tests.test_namako_finance import expense
from tests.test_processing_review import receipt


@pytest.fixture
def keyed(app_env, monkeypatch):
    from app.web.app import create_app

    key = str(uuid4())
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    return TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)


def _start(client, task, name):
    workflow = client.get('/api/help').json()['workflows'][task]
    assert workflow['start'] == f'GET /api/queues/{name}'
    assert workflow['operations'][workflow['start']]
    return workflow['start'].removeprefix('GET ')


def _queue(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200
    assert response.headers['X-FN-Caller'] == 'api'
    assert response.headers['Cache-Control'] == 'no-store'
    for private in ('storage_ref', 'metadata_json', 'extracted_json', 'payload_json',
                    'evidence_json', 'revert_json', 'private-sentinel'):
        assert private not in response.text
    return response.json()


def _propose(conn):
    return repo_actions.enqueue_proposal(
        conn, kind='recategorization', payload={'transaction_id': 3, 'to_category_id': 5},
        evidence={'notes': 'private-sentinel'}, rationale='private-sentinel',
    )


def _review_receipt(client, row):
    detail = client.get(f"/api/review/documents/{row['doc_id']}").raise_for_status().json()
    assert detail['doc_id'] == row['doc_id'] and detail['sha256'] == row['sha256']
    assert detail['extraction']['id'] == row['review']['extraction_id']
    assert detail['receipt_token'] and row['review']['href'].endswith('/' + detail['receipt_token'])
    return detail


def test_processing_review_then_exact_document_readback(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        doc, extraction = receipt(conn, 'private-sentinel.txt', 'a' * 64, merchant='private-sentinel')
    path = _start(keyed, 'capture', 'processing')
    row = _queue(keyed, path)['rows'][0]
    assert row['doc_id'] == doc and row['status'] == 'needs_review'
    assert row['detail_href'] == f'/api/documents/{doc}'
    assert row['review']['kind'] == 'receipt' and row['retry_href'] is None
    assert row['review']['extraction_id'] == extraction
    assert keyed.get(row['review']['href']).status_code == 200
    before = keyed.get(row['detail_href']).json()
    assert before['sha256'] == row['sha256'] == 'a' * 64
    assert before['extractions'][0]['review_status'] == 'pending'
    reject = f"/review/{row['review']['extraction_id']}/reject"
    reviewed = _review_receipt(keyed, row)
    assert keyed.post(reject, data={'receipt_token': reviewed['receipt_token']}).status_code == 303
    after = keyed.get(row['detail_href']).json()
    assert after['doc_id'] == doc and after['sha256'] == row['sha256']
    assert after['status'] == 'archived' and after['transaction_ids'] == []
    assert after['extractions'][0]['review_status'] == 'rejected'
    assert keyed.get(row['review']['href']).status_code == 409
    done = next(r for r in _queue(keyed, path)['rows'] if r['doc_id'] == doc)
    assert done['review'] is None and done['retry_href'] is None


def test_approval_then_exact_proposal_and_split_readback_and_undo(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        proposal = _propose(conn)
    path = _start(keyed, 'category_review', 'approvals')
    pending, = _queue(keyed, path)['rows']
    assert pending['proposal_id'] == proposal and pending['status'] == 'proposed'
    assert pending['locked_month'] is None and pending['category_change']['to_category_id'] == 5
    exact = pending['detail_href']
    assert exact == f'/api/finance/proposals/{proposal}'
    assert keyed.get(exact).json()['status'] == 'proposed'
    txn = f"/api/finance/transactions/{pending['category_change']['transaction_id']}"
    before = keyed.get(txn).json()['splits']
    assert before[0]['id'] == pending['category_change']['split_id']
    assert before[0]['category_id'] == pending['category_change']['current_category_id'] == 4
    assert keyed.post(pending['forms']['approve']).status_code == 303
    assert _queue(keyed, path)['rows'] == []
    completed, = _queue(keyed, path, scope='completed')['rows']
    assert completed['proposal_id'] == proposal and completed['status'] == 'approved'
    assert completed['detail_href'] == exact
    assert keyed.get(exact).json()['audit'][-1]['to_status'] == 'approved'
    assert keyed.get(txn).json()['splits'] == [{**before[0], 'category_id': 5}]
    assert keyed.post(completed['forms']['revert']).status_code == 303
    assert keyed.get(txn).json()['splits'] == before
    assert [a['to_status'] for a in keyed.get(exact).json()['audit']] == ['proposed', 'approved', 'reverted']
    reverted, = _queue(keyed, path, scope='completed')['rows']
    assert reverted['status'] == 'reverted' and reverted['forms'] == {}


@pytest.fixture(params=['web_ui', 'api'])
def form_caller(request, keyed):
    client = keyed if request.param == 'api' else TestClient(keyed.app, follow_redirects=False)
    return client, request.param


def _snapshot(path):
    with engine.read_conn(path, read_only=True) as conn:
        return list(conn.iterdump())


def _income_target(conn):
    # An originally valid proposal can outlive its target's expense classification.
    conn.execute("UPDATE categories SET kind='expense' WHERE id=1")
    proposal = repo_actions.enqueue_proposal(
        conn, kind='recategorization', payload={'transaction_id': 3, 'to_category_id': 1},
        rationale='Generated target change',
    )
    conn.execute("UPDATE categories SET kind='income' WHERE id=1")
    return proposal


def test_edit_only_approval_requires_an_explicit_valid_replacement(keyed, form_caller, app_env):
    from tests.test_design_evidence import Forms

    with engine.write_tx(app_env) as conn:
        proposal = _income_target(conn)
    path = _start(keyed, 'category_review', 'approvals')
    client, caller = form_caller
    before = _snapshot(app_env)
    row, = _queue(keyed, path)['rows']
    assert row['proposal_id'] == proposal and row['category_change']['to_category_id'] == 1
    transaction = '/api/finance/transactions/3'
    original = keyed.get(transaction).json()
    assert original['flow_kind'] == 'purchase'
    categories = {c['id']: c['kind'] for c in keyed.get('/api/finance/categories').json()['rows']}
    assert categories[1] == 'income' and categories[5] == 'expense'
    target = f'/actions/{proposal}/approve'
    for data in ({}, {'to_category_id': '1'}, {'to_category_id': '999999'}):
        assert client.post(target, data=data).status_code == 400
        assert _snapshot(app_env) == before
    assert 'approve' not in row['forms'] and row['forms'].get('edit-approve') == target
    html = client.get('/actions').text
    edit_form, = [form for form in Forms(html).forms if form['action'] == target]
    assert set(edit_form['fields']) == {'to_category_id'}
    assert 'Edit then approve' in html and 'Approve as-is' not in html
    response = client.post(row['forms']['edit-approve'] if caller == 'api' else edit_form['action'],
                           data={'to_category_id': '5'})
    assert response.status_code == 303 and response.headers['X-FN-Caller'] == caller
    exact = keyed.get(row['detail_href']).json()
    assert exact['status'] == 'edited_approved'
    assert exact['original_payload'] == {'transaction_id': 3, 'to_category_id': 1}
    assert exact['payload'] == {'transaction_id': 3, 'to_category_id': 5}
    assert [a['to_status'] for a in exact['audit']] == ['proposed', 'proposed', 'edited_approved']
    assert exact['audit'][1]['detail']['event'] == 'payload_edited'
    split, = original['splits']
    assert split['id'] == row['category_change']['split_id'] and split['category_id'] == 4
    saved = keyed.get(transaction).json()
    assert saved['amount_cents'] == original['amount_cents']
    assert saved['splits'] == [{**split, 'category_id': 5}]
    done, = _queue(keyed, path, scope='completed')['rows']
    assert done['proposal_id'] == proposal and set(done['forms']) == {'revert'}
    assert keyed.post(done['forms']['revert']).status_code == 303
    assert keyed.get(transaction).json()['splits'] == original['splits']


def test_processing_primary_receipt_and_attachment_are_distinct(keyed, app_env):
    from app.db import repo_ledger

    path = _start(keyed, 'capture', 'processing')
    with engine.write_tx(app_env) as conn:
        primary, first = receipt(conn, 'primary.txt', 'c' * 64)
        attached, second = receipt(conn, 'attachment.txt', 'd' * 64)
    rows = {row['doc_id']: row for row in _queue(keyed, path)['rows']}
    primary_detail = _review_receipt(keyed, rows[primary])
    assert keyed.post(f'/review/{first}/approve', data={
        'receipt_token': primary_detail['receipt_token'],
        'merchant': 'Generated market', 'purchased_on': '2026-06-13', 'total': '1.25',
        'category_name': 'Groceries', 'account_id': '1',
    }).status_code == 303
    with engine.write_tx(app_env) as conn:
        txn = repo_ledger.insert_transaction(
            conn, account_id=1, posted_on='2026-06-14', description='Generated purchase',
            counterparty='', amount_cents=-125, source='statement', external_id='generated-posting',
            source_document_id=None, source_confidence=1, flow_kind='purchase',
        )
        repo_ledger.insert_split(conn, transaction_id=txn, category_id=4, amount_cents=-125)
        count = conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0]
    before = keyed.get(f'/api/finance/transactions/{txn}').json()
    attachment_detail = _review_receipt(keyed, rows[attached])
    assert txn in {candidate['id'] for candidate in attachment_detail['candidates']}
    assert keyed.post(f'/review/{second}/attach', data={
        'receipt_token': attachment_detail['receipt_token'],
        'transaction_id': txn, 'reason': 'Generated statement match',
    }).status_code == 303
    rows = {row['doc_id']: row for row in _queue(keyed, path)['rows']}
    assert rows[primary]['booked'] is True and rows[attached]['booked'] is False
    for doc in (primary, attached):
        detail = keyed.get(rows[doc]['detail_href']).json()
        assert detail['doc_id'] == doc and detail['sha256'] == rows[doc]['sha256']
        extraction, = detail['extractions']
        assert extraction['review_status'] == 'approved' and rows[doc]['review'] is None
        if doc == primary:
            assert detail['transaction_ids'] == [extraction['transaction_id']]
            assert extraction['transaction_id'] not in (None, txn)
        else:
            assert detail['transaction_ids'] == [] and extraction['transaction_id'] == txn
    after = keyed.get(f'/api/finance/transactions/{txn}').json()
    assert after['splits'] == before['splits'] and after['source_document_id'] is None
    evidence, = after['evidence']['bank_receipt_evidence']
    assert evidence['source_document_id'] == attached and evidence['extraction_id'] == second
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == count


def _post_after_read_only(form_caller, path, data, app_env, monkeypatch):
    """Replay a previously offered form on the same app before and after unlocking."""
    client, caller = form_caller
    before = _snapshot(app_env)
    with patch.object(engine, 'write_tx', wraps=engine.write_tx) as writes:
        refused = client.post(path, data=data)
    assert refused.headers['X-FN-Caller'] == caller
    assert (refused.status_code, writes.call_count, _snapshot(app_env) == before) == (403, 0, True)
    assert refused.json() == {'detail': 'read_only'}
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    result = client.post(path, data=data)
    assert result.headers['X-FN-Caller'] == caller
    return result


@pytest.mark.parametrize('decision, data, status, category', [
    ('approve', {}, 'approved', 5),
    ('edit-approve', {'to_category_id': '6'}, 'edited_approved', 6),
    ('reject', {'feedback': 'Incorrect category'}, 'rejected', 4),
    ('request-evidence', {'feedback': 'Check source'}, 'needs_evidence', 4),
    ('snooze', {'snoozed_until': '9999-12-31'}, 'snoozed', 4),
    ('revert', {}, 'reverted', 4),
])
def test_read_only_approval_forms(keyed, form_caller, app_env, monkeypatch, decision, data, status, category):
    with engine.write_tx(app_env) as conn:
        proposal = _propose(conn)
    path = _start(keyed, 'category_review', 'approvals')
    scope = 'pending'
    row, = _queue(keyed, path)['rows']
    page = '/actions'
    if decision == 'revert':
        assert keyed.post(row['forms']['approve']).status_code == 303
        scope = 'completed'
        row, = _queue(keyed, path, scope=scope)['rows']
        assert row['status'] == 'approved' and row['category_change']['current_category_id'] == 5
        page = f'/actions/{proposal}/audit'
    assert row['proposal_id'] == proposal
    target = row['forms'][decision]
    client, _ = form_caller
    assert f'action="{target}"' in client.get(page).text
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    view = client.get(page)
    assert view.status_code == 200 and f'action="/actions/{proposal}/' not in view.text
    assert ('Audit trail' if decision == 'revert' else 'Audit history') in view.text
    assert 'Other review options' not in view.text and 'Override the lock' not in view.text
    assert _queue(keyed, path, scope=scope)['rows'] == [{**row, 'forms': {}}]
    result = _post_after_read_only(form_caller, target, data, app_env, monkeypatch)
    assert result.status_code == 303 and result.headers['location'] == '/actions'
    exact = keyed.get(row['detail_href']).json()
    assert exact['status'] == exact['audit'][-1]['to_status'] == status
    if 'feedback' in data:
        assert exact['audit'][-1]['feedback'] == data['feedback']
    if decision == 'snooze':
        assert exact['snoozed_until'] == data['snoozed_until']
    split, = keyed.get('/api/finance/transactions/3').json()['splits']
    assert split['id'] == row['category_change']['split_id'] and split['category_id'] == category


def test_read_only_and_failed_extraction_retry(keyed, form_caller, app_env, monkeypatch):
    with engine.write_tx(app_env) as conn:
        _propose(conn)
        doc, _ = receipt(conn, 'failed.txt', 'b' * 64, status='staged')
        repo_documents.record_extraction_failure(conn, doc, reason='private-sentinel', attempts=3)
    processing = _start(keyed, 'capture', 'processing')
    approvals = _start(keyed, 'category_review', 'approvals')
    retry = _queue(keyed, processing)['rows'][0]['retry_href']
    assert retry == f'/documents/{doc}/retry'
    client, _ = form_caller
    from app.web.processing import file_key

    with engine.read_conn(app_env) as conn:
        key = file_key(repo_documents.processing_document(conn, doc))
    pages = ['/processing', f'/processing/{doc}/status?source={key}', f'/documents/{doc}/status']
    for page in pages:
        assert f'hx-post="{retry}"' in client.get(page).text
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    with engine.read_conn(app_env) as conn:
        before = list(conn.iterdump())
        files = _queue(keyed, processing)
        decisions = _queue(keyed, approvals)
        assert files['read_only'] and decisions['read_only']
        assert decisions['rows'][0]['forms'] == {}
        failed = files['rows'][0]
        assert failed['doc_id'] == doc and failed['extraction_failed']
        assert failed['retry_href'] is None and failed['review'] is None
        for page in pages:
            view = client.get(page)
            assert view.status_code == 200 and "couldn't read this file" in view.text.lower()
            assert retry not in view.text and 'Try again' not in view.text
        assert list(conn.iterdump()) == before
    result = _post_after_read_only(form_caller, retry, {}, app_env, monkeypatch)
    assert result.status_code == 200
    exact = keyed.get(failed['detail_href']).json()
    assert exact['status'] == 'staged' and exact['job']['type'] == 'ingest_document'
    assert exact['doc_id'] == doc and exact['job']['status'] == 'pending'
    assert _queue(keyed, processing)['rows'][0]['retry_href'] is None
    assert keyed.post(retry).status_code == 409
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT COUNT(*) FROM jobs WHERE source_document_id=?', (doc,)).fetchone()[0] == 1


def test_read_only_processing_keeps_file_context_without_editor_links(keyed, app_env, monkeypatch):
    from app.web.processing import file_key

    with engine.write_tx(app_env) as conn:
        doc, _ = receipt(conn, 'pending.txt', 'e' * 64)
        key = file_key(repo_documents.processing_document(conn, doc))
    path = _start(keyed, 'capture', 'processing')
    row, = _queue(keyed, path)['rows']
    pages = ['/processing', f'/processing/{doc}/status?source={key}']
    for page in pages:
        assert row['review']['href'] in keyed.get(page).text
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    for page in pages:
        html = keyed.get(page).text
        assert 'Generated market' in html and f'File #{doc}' in html
        assert row['review']['href'] not in html and 'Needs review' in html
    assert keyed.get(row['detail_href']).json()['status'] == 'needs_review'


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('action, fields', [
    ('approve', {'to_category_id': '6', 'override': '1'}),
    ('request-evidence', {'feedback': 'Show evidence'}),
    ('snooze', {'snoozed_until': '2027-01-01'}),
    ('reject', {'feedback': 'Wrong category'}),
])
def test_closed_proposal_refuses_held_edits(keyed, app_env, legacy, action, fields):
    with engine.write_tx(app_env) as conn:
        proposal = _propose(conn)
    path = '/api/queues/approvals'
    pending, = _queue(keyed, path)['rows']
    target = pending['forms']['edit-approve' if action == 'approve' else action]
    with engine.write_tx(app_env) as conn:
        if legacy:
            conn.execute("INSERT INTO closed_periods(month, status) VALUES ('2026-01', 'closed')")
        else:
            repo_close.mark_closed(conn, '2026-01')
    before = _snapshot(app_env)
    response = keyed.post(target, data=fields)
    assert response.status_code == 400 and 'closed' in response.text
    assert _snapshot(app_env) == before
    locked, = _queue(keyed, path)['rows']
    assert locked['forms'] == {} and locked['proposal_id'] == proposal
    page = TestClient(keyed.app).get('/actions')
    assert page.status_code == 200 and '2026-01 is closed' in page.text
    assert 'Edit then approve' not in page.text and 'Other review options' not in page.text
    if legacy:
        assert 'Approve as-is' not in page.text and 'Override the lock' not in page.text
    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, '2026-01', reason='Generated reopen')
    assert keyed.post(target, data=fields).status_code == 303
    assert keyed.get(pending['detail_href']).json()['status'] == {
        'approve': 'edited_approved', 'request-evidence': 'needs_evidence',
        'snooze': 'snoozed', 'reject': 'rejected',
    }[action]


def test_legacy_close_needs_reopen_before_revert(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        proposal = _propose(conn)
    base = f'/actions/{proposal}'
    assert keyed.post(f'{base}/approve').status_code == 303
    with engine.write_tx(app_env) as conn:
        conn.execute("INSERT INTO closed_periods(month, status) VALUES ('2026-01', 'closed')")
    before = _snapshot(app_env)
    audit = keyed.get(f'{base}/audit')
    assert audit.status_code == 200 and '2026-01 is closed' in audit.text
    assert f'{base}/revert' not in audit.text and 'Override the lock' not in audit.text
    assert keyed.post(f'{base}/revert', data={'override': '1'}).status_code == 400
    assert _snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, '2026-01', reason='Generated reopen')
    assert f'{base}/revert' in keyed.get(f'{base}/audit').text
    assert keyed.post(f'{base}/revert').status_code == 303
    with engine.read_conn(app_env) as conn:
        reverted = repo_actions.get_proposal(conn, proposal)
        assert reverted is not None and reverted['status'] == 'reverted'
        assert conn.execute('SELECT category_id FROM transaction_splits WHERE transaction_id=3').fetchone()[0] == 4


def test_pending_tracks_due_snoozes_and_locks(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        locked = _propose(conn)
        later = _propose(conn)
        repo_actions.snooze(conn, later, snoozed_until='9999-12-31')
        repo_actions.snooze(conn, locked, snoozed_until='2000-01-01')
        repo_close.mark_closed(conn, '2026-01')
    path = _start(keyed, 'category_review', 'approvals')
    row, = _queue(keyed, path)['rows']
    assert row['proposal_id'] == locked and row['status'] == 'snoozed'
    assert row['locked_month'] == '2026-01' and row['forms'] == {}
    before = _snapshot(app_env)
    for data in ({}, {'to_category_id': '6'}):
        assert keyed.post(f'/actions/{locked}/approve', data=data).status_code == 400
        assert _snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, '2026-01', reason='Generated review')
    row, = _queue(keyed, path)['rows']
    assert row['proposal_id'] == locked and row['locked_month'] is None
    assert keyed.post(row['forms']['reject'], data={'feedback': 'Generated refusal'}).status_code == 303
    assert keyed.get(row['detail_href']).json()['status'] == 'rejected'
    assert _queue(keyed, path)['rows'] == []
    done, = _queue(keyed, path, scope='completed')['rows']
    assert done['proposal_id'] == locked and done['status'] == 'rejected' and done['forms'] == {}


@pytest.mark.parametrize('name', ['processing', 'approvals'])
def test_auth_and_private_query_refusals(keyed, name):
    path = f'/api/queues/{name}'
    assert TestClient(keyed.app).get(path).status_code == 401
    assert keyed.get(path, headers={'Authorization': 'Bearer invalid'}).status_code == 401
    for query in ('page=0', 'page=1&page=2', 'scope=private-sentinel', 'extra=private-sentinel'):
        response = keyed.get(f'{path}?{query}')
        assert response.status_code == 422 and response.headers['Cache-Control'] == 'no-store'
        assert 'private-sentinel' not in response.text


def test_processing_and_approval_page_boundaries(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        docs = [repo_documents.insert_source_document(
            conn, kind='other', original_name='test', storage_ref=f'private-sentinel/{i}',
            sha256=f'{i:064x}', mime_type='text/plain',
        ) for i in range(51)]
        proposals = [_propose(conn) for _ in range(51)]
    for name, key, ids in [('processing', 'doc_id', docs), ('approvals', 'proposal_id', proposals)]:
        path = f'/api/queues/{name}'
        first = _queue(keyed, path)
        assert first['next_page'] == 2 and first['page'] == 1
        assert [r[key] for r in first['rows']] == ids[:0:-1]
        last = _queue(keyed, path, page=first['next_page'])
        assert last['next_page'] is None and last['rows'][0][key] == ids[0]


def test_stale_split_is_not_offered_for_approval(keyed, app_env):
    before = keyed.get('/api/finance/transactions/3').json()
    split = before['splits'][0]
    with engine.write_tx(app_env) as conn:
        proposal = repo_actions.enqueue_proposal(conn, kind='recategorization', payload={
            'transaction_id': 3, 'split_id': split['id'], 'to_category_id': 5,
            'expected_state_digest': before['state_digest'],
        })
    path = _start(keyed, 'category_review', 'approvals')
    row, = _queue(keyed, path)['rows']
    assert row['category_change']['split_amount_cents'] == split['amount_cents']
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE transactions SET description='Generated update' WHERE id=3")
    stale, = _queue(keyed, path)['rows']
    assert stale['proposal_id'] == proposal and 'approve' not in stale['forms']
    assert 'edit-approve' not in stale['forms']
    snapshot = _snapshot(app_env)
    for action, data in [('approve', {}), ('edit-approve', {'to_category_id': '6'})]:
        assert keyed.post(row['forms'][action], data=data).status_code == 400
        assert _snapshot(app_env) == snapshot
    assert keyed.get(stale['detail_href']).json()['status'] == 'proposed'
    assert keyed.post(stale['forms']['request-evidence'], data={'feedback': 'Check source'}).status_code == 303
    assert keyed.get(stale['detail_href']).json()['status'] == 'needs_evidence'


def test_subscription_decision_choices_and_edited_approval(keyed, app_env):
    with engine.write_tx(app_env) as conn:
        proposal = repo_actions.enqueue_proposal(conn, kind='subscription_label', payload={
            'account_id': 1, 'merchant': 'private-sentinel', 'decision': 'subscription',
        })
    path = _start(keyed, 'category_review', 'approvals')
    pending = _queue(keyed, path)
    row, = pending['rows']
    assert row['category_change'] is None and row['proposal_id'] == proposal
    decision = 'not_subscription'
    assert decision in pending['subscription_decisions']
    assert row['forms']['edit-approve'] == row['forms']['approve']
    assert keyed.post(row['forms']['edit-approve'], data={'decision': decision}).status_code == 303
    done, = _queue(keyed, path, scope='completed')['rows']
    assert done['status'] == 'edited_approved' and done['detail_href'] == row['detail_href']
    exact = keyed.get(done['detail_href']).json()
    assert exact['payload']['decision'] == decision and exact['original_payload']['decision'] == 'subscription'
    assert exact['audit'][-1]['to_status'] == 'edited_approved'


def test_keyed_split_proposal_preserves_sibling_and_read_only_hides_undo(keyed, expense, monkeypatch):
    txn, split, sibling, target = expense
    path = _start(keyed, 'category_review', 'approvals')
    detail = f'/api/finance/transactions/{txn}'
    before = keyed.get(detail).json()
    proposal = keyed.post('/api/finance/category-proposals', json={
        'operation_key': str(uuid4()), 'transaction_id': txn, 'split_id': split,
        'to_category_id': target, 'expected_state_digest': before['state_digest'],
        'rationale': 'Generated split choice',
    })
    assert proposal.status_code == 200
    row, = _queue(keyed, path)['rows']
    assert row['proposal_id'] == proposal.json()['id']
    assert row['category_change'] == {
        'transaction_id': txn, 'transaction_amount_cents': -1200, 'currency': 'CAD',
        'split_id': split, 'split_amount_cents': -800,
        'current_category_id': before['splits'][0]['category_id'], 'to_category_id': target,
        'unavailable': [],
    }
    assert keyed.post(row['forms']['approve']).status_code == 303
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    done, = _queue(keyed, path, scope='completed')['rows']
    assert done['forms'] == {} and done['proposal_id'] == row['proposal_id']
    assert keyed.get(done['detail_href']).json()['status'] == 'approved'
    selected, other = keyed.get(detail).json()['splits']
    assert selected == {**before['splits'][0], 'category_id': target}
    assert other['id'] == sibling and other == before['splits'][1]


def test_processing_statement_and_import_select_their_own_revision(keyed, app_env):
    from tests.test_design_evidence import seed_evidence
    from tests.test_structured_import_web import _preview

    ids = seed_evidence(app_env)
    response = _preview(keyed, b'date,description,amount,currency,pending,fitid\n'
                               b'2026-06-10,Generated,-10.00,CAD,posted,generated-1\n')
    assert response.status_code == 303
    with engine.read_conn(app_env) as conn:
        imported = conn.execute('SELECT * FROM structured_statement_imports').fetchone()
        statement = conn.execute('SELECT * FROM statement_reviews WHERE source_document_id=?',
                                 (ids['statement'],)).fetchone()
    queue = _queue(keyed, _start(keyed, 'capture', 'processing'))
    reviews = {r['doc_id']: r['review'] for r in queue['rows']}
    for kind, source in [('import', imported), ('statement', statement)]:
        review = reviews[source['source_document_id']]
        assert review['kind'] == kind and review['revision'] == source['revision']
        assert review['extraction_id'] is None
        assert review['import_id'] == (source['id'] if kind == 'import' else None)
        assert keyed.get(review['href']).status_code == 200
