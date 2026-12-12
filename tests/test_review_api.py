"""Drive the served review workflow with generated evidence and no background worker."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, repo_close, repo_ledger
from app.ingest.pipeline import process_document
from app.ingest.schemas import ExtractedReceipt
from tests.test_review import _seed_statement_review


@pytest.fixture
def keyed(app_env, monkeypatch):
    from app.web.app import create_app

    key = str(uuid4())
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('READ_ONLY', 'false')
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('TRIAGE_ENABLED', 'false')
    get_settings.cache_clear()
    return TestClient(create_app(), headers={'Authorization': f'Bearer {key}'}, follow_redirects=False)


def _get(client, path):
    response = client.get(path)
    assert response.status_code == 200 and response.headers['X-FN-Caller'] == 'api'
    assert response.headers['Cache-Control'] == 'no-store'
    for field in ('storage_ref', 'extracted_json', 'metadata_json', 'locator_json', 'original_json',
                  'reviewed_json', 'external_ref', 'private-sentinel'):
        assert field not in response.text
    return response.json()


def _path(workflow, operation, **ids):
    assert operation in workflow['operations']
    return operation.split(' ')[1].format(**ids)


def _snapshot(db):
    with engine.read_conn(db) as conn:
        return list(conn.iterdump())


def test_capture_to_review_decision(keyed, app_env, make_jpeg, fake_llm, monkeypatch):
    workflows = keyed.get('/api/help').json()['workflows']
    workflow = workflows['review_documents']
    raw, capture_id = make_jpeg(), str(uuid4())
    saved = keyed.post(_path(workflows['capture'], 'POST /captures'),
                       files={'file': ('generated.jpg', raw, 'image/jpeg')},
                       data={'client_capture_id': capture_id, 'shared_text': 'private-sentinel'})
    assert saved.json()['durable'] is True and saved.json()['client_capture_id'] == capture_id
    doc = saved.json()['source_document_id']
    receipt = ExtractedReceipt(merchant='Generated Bakery', purchased_on='2031-05-05',
                               currency='CAD', total_cents=1173, confidence=0.2,
                               category_guess='Groceries', card_last4='private-sentinel')
    assert process_document(app_env, doc, fake_llm(receipt))['status'] == 'needs_review'
    status = _path(workflows['capture'], 'GET /api/documents/{doc_id}', doc_id=doc)
    assert keyed.get(status).json()['status'] == 'needs_review'
    before = _snapshot(app_env)
    queue = _path(workflow, workflow['start'])
    item = next(i for i in _get(keyed, queue)['items'] if i['doc_id'] == doc)
    assert item['detail_href'] == _path(workflow, 'GET /api/review/documents/{doc_id}', doc_id=doc)
    href = item['detail_href']
    detail = _get(keyed, href)
    assert detail['doc_id'] == doc and detail['extraction']['id'] == item['extraction_id']
    assert detail['extraction']['review_status'] == 'pending' and detail['read_only'] is False
    assert detail['receipt']['merchant'] == receipt.merchant and detail['receipt']['total_cents'] == 1173
    assert detail['candidates'] == [] and detail['original_href'] == item['original_href']
    assert '?original=' in detail['original_href'] and keyed.get(detail['original_href']).content == raw
    assert _snapshot(app_env) == before
    account = next(a for a in detail['accounts'] if a['currency'] == detail['home_currency'] and a['is_active'])
    category = next(c for c in detail['expense_categories'] if c['name'] == 'Groceries')
    command = _path(workflow, 'POST /review/{extraction_id}/approve', extraction_id=item['extraction_id'])
    form = {'receipt_token': detail['receipt_token'], 'merchant': 'Reviewed Bakery',
            'total': '11.73', 'purchased_on': detail['receipt']['purchased_on'],
            'category_name': category['name'], 'account_id': account['id']}
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert keyed.post(command, data=form).status_code == 403
    assert _get(keyed, href)['read_only'] and _snapshot(app_env) == before
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    assert keyed.post(command, data=form).status_code == 303
    settled = _get(keyed, href)
    assert settled['status'] == 'processed' and settled['extraction']['review_status'] == 'approved'
    assert settled['receipt']['merchant'] == receipt.merchant
    tid = settled['extraction']['transaction_id']
    assert keyed.get(status).json()['transaction_ids'] == [tid]
    assert doc not in [i['doc_id'] for i in _get(keyed, queue)['items']]
    txn = keyed.get(f'/api/finance/transactions/{tid}').json()
    assert txn['description'] == 'Reviewed Bakery' and txn['amount_cents'] == -1173
    assert [(s['category_id'], s['amount_cents']) for s in txn['splits']] == [(category['id'], -1173)]
    before = _snapshot(app_env)
    # These existing forms can silently redirect on stale requests. Readback is authoritative.
    assert keyed.post(command, data={**form, 'total': '99.00'}).status_code == 303
    assert _get(keyed, href) == settled and _snapshot(app_env) == before


@pytest.mark.parametrize('separate', [False, True])
def test_possible_duplicate_requires_a_decision(keyed, app_env, make_jpeg, fake_llm, separate):
    workflow = keyed.get('/api/help').json()['workflows']['review_documents']
    doc = keyed.post('/captures', files={'file': ('generated.jpg', make_jpeg(), 'image/jpeg')},
                     data={'client_capture_id': str(uuid4())}).json()['source_document_id']
    receipt = ExtractedReceipt(merchant='Generated Books', purchased_on='2031-05-05',
                               currency='CAD', total_cents=1728, confidence=0.2)
    with engine.write_tx(app_env) as conn:
        account = conn.execute("SELECT id FROM accounts WHERE currency='CAD' LIMIT 1").fetchone()[0]
        category = repo_ledger.ensure_uncategorized(conn)
        for day in ('2031-05-13', '2031-05-12'):
            tid = repo_ledger.insert_transaction(
                conn, account_id=account, posted_on=day, amount_cents=-1728, flow_kind='purchase',
                description='Generated Books', counterparty='Generated Books', source='statement',
                external_id=f'generated:{day}', source_document_id=None, source_confidence=1.0,
                notes='private-sentinel',
            )
            assert tid is not None
            repo_ledger.insert_split(conn, transaction_id=tid, category_id=category, amount_cents=-1728)
        count = conn.execute('SELECT count(*) FROM transactions').fetchone()[0]
    assert process_document(app_env, doc, fake_llm(receipt))['status'] == 'needs_review'
    href = _path(workflow, 'GET /api/review/documents/{doc_id}', doc_id=doc)
    detail = _get(keyed, href)
    candidate, = detail['candidates']
    assert candidate['id'] == tid and candidate['amount_cents'] == -1728 and candidate['account_id'] == account
    extraction = detail['extraction']['id']
    approve = _path(workflow, 'POST /review/{extraction_id}/approve', extraction_id=extraction)
    form = {'receipt_token': detail['receipt_token'], 'merchant': receipt.merchant,
            'purchased_on': receipt.purchased_on, 'total': '17.28',
            'category_name': 'Groceries', 'account_id': account}
    assert keyed.post(approve, data=form).status_code == 409
    if separate:
        reason = 'Verified second generated purchase'
        decision = {**form, 'acknowledge_separate_purchase': 'true', 'separate_purchase_reason': reason,
                    'candidate_revision': detail['candidate_revision']}
        assert keyed.post(approve, data=decision).status_code == 303
        settled = _get(keyed, href)
        new_id = settled['extraction']['transaction_id']
        assert new_id and new_id != tid and settled['attachment'] is None
        assert settled['separate_purchase'] == {'transaction_id': new_id, 'reason': reason}
        assert keyed.get(f'/api/documents/{doc}').json()['transaction_ids'] == [new_id]
        return
    attach = _path(workflow, 'POST /review/{extraction_id}/attach', extraction_id=extraction)
    link = {'transaction_id': candidate['id'], 'reason': 'Generated matching evidence'}
    decision = {**link, 'receipt_token': detail['receipt_token']}
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, '2031-05')
    before = _snapshot(app_env)
    refused = keyed.post(attach, data=decision)
    assert refused.status_code == 409 and 'closed' in refused.text and _snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        repo_close.reopen(conn, '2031-05', reason='Generated period reopened')
    assert keyed.post(attach, data=decision).status_code == 303
    settled = _get(keyed, href)
    assert settled['extraction']['transaction_id'] == tid and settled['extraction']['review_status'] == 'approved'
    assert settled['attachment'] == link and settled['candidates'] is None and settled['separate_purchase'] is None
    assert keyed.post(attach, data=decision).status_code == 303
    assert keyed.post(attach, data={**decision, 'reason': 'different'}).status_code == 409
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == count
        assert [tuple(r) for r in conn.execute(
            'SELECT category_id, amount_cents FROM transaction_splits WHERE transaction_id=?', (tid,)
        )] == [(category, -1728)]


def test_statement_detail_correction_and_guards(keyed, app_env, monkeypatch):
    doc, extraction = _seed_statement_review(app_env, staged_account_id=1)
    workflows = keyed.get('/api/help').json()['workflows']
    flow = workflows['correct_statement']
    detail = _get(keyed, f'/api/review/documents/{doc}')
    assert detail['review_kind'] == 'statement' and detail['extraction']['id'] == extraction
    path = detail['statement_href']
    before = _snapshot(app_env)
    statement = _get(keyed, path)
    assert path == _path(flow, flow['start'], doc_id=doc)
    review = statement['review']
    assert review['extraction_id'] == extraction and review['account_id'] == 1
    assert review['period_month'] == '2026-06' and review['closing_balance_cents'] == 8750
    assert statement['completeness']['active_row_count'] == 1 and statement['period_locked'] is False
    assert statement['original_href'] == detail['original_href']
    line, = statement['lines']
    assert line['amount_cents'] == -1250 and line['review_disposition'] == 'active'
    assert line['source_page'] == statement['pages'][0]['page_number'] == 1
    assert _snapshot(app_env) == before
    command = _path(flow, 'POST /review/statement/{doc_id}/row/{line_id}', doc_id=doc, line_id=line['id'])
    form = {'expected_review_revision': review['revision'], 'expected_line_revision': line['review_revision'],
            'source_page': line['source_page'], 'posted_on': line['posted_on'], 'currency': line['currency'],
            'description': 'Corrected generated shop', 'amount': '-12.50', 'reason': 'Check generated page'}
    monkeypatch.setenv('READ_ONLY', 'true')
    get_settings.cache_clear()
    assert keyed.post(command, data=form).status_code == 403
    assert TestClient(keyed.app).post(command, data=form).status_code == 403
    assert _get(keyed, path)['read_only'] is True and _snapshot(app_env) == before
    monkeypatch.setenv('READ_ONLY', 'false')
    get_settings.cache_clear()
    assert keyed.post(command, data=form).status_code == 303
    updated = _get(keyed, path)
    corrected, = updated['lines']
    assert corrected['id'] == line['id'] and corrected['description'] == form['description']
    assert corrected['review_revision'] == line['review_revision'] + 1
    assert updated['review']['revision'] == review['revision'] + 1
    assert updated['audit'][0]['event_kind'] == 'row_corrected'
    before = _snapshot(app_env)
    assert keyed.post(command, data=form).status_code == 409
    current = {**form, 'expected_line_revision': corrected['review_revision'],
               'expected_review_revision': updated['review']['revision']}
    assert keyed.post(command, data={**current, 'expected_review_revision': 0}).status_code == 409
    stale_line = keyed.post(command, data={**current, 'expected_line_revision': line['review_revision']})
    assert stale_line.status_code == 409 and 'statement row changed' in stale_line.text
    assert _snapshot(app_env) == before
    with engine.write_tx(app_env) as conn:
        repo_close.mark_closed(conn, review['period_month'])
    before = _snapshot(app_env)
    assert _get(keyed, path)['period_locked'] is True
    refused = keyed.post(command, data={**current, 'description': 'Forbidden change'})
    assert refused.status_code == 409 and 'closed' in refused.text
    assert _snapshot(app_env) == before


@pytest.mark.parametrize('change_account', [False, True])
def test_statement_metadata_preserves_queued_rows_but_cannot_move_them(keyed, app_env, change_account):
    from app.db import repo_statements

    doc, _ = _seed_statement_review(app_env, staged_account_id=1)
    with engine.write_tx(app_env) as conn:
        line, = repo_statements.lines_for_document(conn, doc)
        repo_statements.set_match(conn, line['id'], status='needs_review')
        queued, = repo_statements.lines_for_document(conn, doc)
    flow = keyed.get('/api/help').json()['workflows']['correct_statement']
    path = _path(flow, flow['start'], doc_id=doc)
    command = _path(flow, 'POST /review/statement/{doc_id}/metadata', doc_id=doc)
    statement = _get(keyed, path)
    review = statement['review']
    other = next(a['id'] for a in statement['accounts'] if a['id'] != review['account_id'])
    form = {k: review[k] for k in ('account_id', 'period_start_on', 'period_end_on', 'currency',
                                   'activity_kind', 'declared_page_count', 'declared_row_count')}
    form.update(expected_revision=review['revision'], source_page=statement['pages'][0]['page_number'],
                statement_issued_on='2026-07-02', opening_balance='100.00', closing_balance='87.50',
                reason='Correct issue date from the first page')
    if change_account:
        before = _snapshot(app_env)
        refused = keyed.post(command, data={**form, 'account_id': other})
        assert refused.status_code == 409 and 'unreconcile' in refused.text.lower()
        assert _snapshot(app_env) == before
        return

    assert keyed.post(command, data=form).status_code == 303
    saved = _get(keyed, path)
    assert saved['review']['statement_issued_on'] == form['statement_issued_on']
    assert saved['review']['revision'] == review['revision'] + 1
    assert saved['audit'][0]['event_kind'] == 'metadata_corrected'
    assert saved['audit'][0]['reason'] == form['reason']
    assert saved['lines'] == statement['lines']
    with engine.read_conn(app_env) as conn:
        assert repo_statements.lines_for_document(conn, doc) == [queued]
    after = _snapshot(app_env)
    assert keyed.post(command, data=form).status_code == 409
    assert _snapshot(app_env) == after


def test_statement_approval_checks_the_account_period(keyed, app_env):
    from app.db import repo_statement_expectations

    with engine.write_tx(app_env) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=1, effective_from_month='2026-05', configuration_state='unconfigured',
            actor='fixture', reason='Generated account without a statement rule',
        )
    doc, _ = _seed_statement_review(app_env, staged_account_id=1)
    tasks = keyed.get('/api/help').json()['workflows']
    flow = tasks['correct_statement']
    path = _path(flow, flow['start'], doc_id=doc)
    statement = _get(keyed, path)
    review = statement['review']
    assert not statement['completeness']['hard_blockers']
    assert not statement['completeness']['review_blockers']
    op = 'POST /review/statement/{doc_id}/approve'
    approve = _path(flow, op, doc_id=doc)
    form = {'expected_revision': review['revision'], 'reason': 'Checked generated evidence'}
    close = tasks['close_month']['start'].split()[1].format(month=review['period_month'])

    def requirement():
        matrix = _get(keyed, close)['statement_matrix']
        row, = [r for r in matrix if r['account_id'] == review['account_id']]
        return row['requirement_state']

    assert requirement() == 'unconfigured'
    before = _snapshot(app_env)
    assert keyed.post(approve, data=form).status_code == 409
    assert _snapshot(app_env) == before
    policy = _path(tasks['manage'], 'POST /manage/accounts/{account_id}/statement-policy', account_id=1)
    assert keyed.post(policy, data={
        'effective_from_month': '2026-06', 'configuration_state': 'configured',
        'requirement_mode': 'required', 'cadence': 'monthly', 'reason': 'Generated monthly account',
    }).status_code == 303
    assert requirement() == 'required'
    assert _get(keyed, path)['review'] == review
    assert keyed.post(approve, data=form).status_code == 303
    approved = _get(keyed, path)
    assert approved['review']['review_state'] == 'approved'
    assert approved['expectation']['account_id'] == 1
    assert approved['expectation']['period_month'] == '2026-06'
    assert approved['lines'][0]['matched_transaction_id'] is None
    assert 'statement_matrix' in flow['operations'][op] and '/api/close/{month}' in flow['operations'][op]


def test_private_queue_scope_paging_and_auth(keyed, app_env):
    first, _ = _seed_statement_review(app_env)
    second, _ = _seed_statement_review(app_env)
    before = _snapshot(app_env)
    page = _get(keyed, '/api/review?limit=1')
    assert [row['doc_id'] for row in page['items']] == [second]
    following = _get(keyed, f"/api/review?limit=1&before_doc_id={page['next_before_doc_id']}")
    assert [row['doc_id'] for row in following['items']] == [first]
    assert following['next_before_doc_id'] is None
    for path in ('/api/review', f'/api/review/documents/{first}', f'/api/review/statements/{first}'):
        assert TestClient(keyed.app).get(path).status_code == 401
        assert keyed.get(path, headers={'Authorization': f'Bearer {uuid4()}'}).status_code == 401
    for path, status in (('/api/review?limit=101', 422), ('/api/review/documents/0', 422),
                         ('/api/review/documents/987654', 404), ('/api/review/statements/987654', 404)):
        response = keyed.get(path)
        assert response.status_code == status and response.headers['Cache-Control'] == 'no-store'
    assert _snapshot(app_env) == before
