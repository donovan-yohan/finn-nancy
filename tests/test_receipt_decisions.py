"""Generated receipt decisions against deleted, replaced and corrected evidence."""
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.db import engine, repo_ledger
from app.ingest.pipeline import process_document
from app.ingest.schemas import ExtractedReceipt
from tests.test_design_evidence import Forms
from tests.test_review_api import _get, _path, _snapshot, keyed  # noqa: F401 - fixture reuse


def _stage(client, db, raw, fake_llm, *, cents=1728, day='2031-05-05'):
    saved = client.post('/captures', files={'file': ('generated.jpg', raw, 'image/jpeg')},
                        data={'client_capture_id': str(uuid4())}).json()
    doc = saved['source_document_id']
    receipt = ExtractedReceipt(merchant='Generated Books', purchased_on=day,
                               currency='CAD', total_cents=cents, confidence=0.2)
    result = process_document(db, doc, fake_llm(receipt))
    assert result['status'] == 'needs_review'
    detail = _get(client, f'/api/review/documents/{doc}')
    assert detail['extraction']['id'] == result['extraction_id']
    assert client.get(detail['original_href']).content == raw
    return detail


def _purchase(db, *, cents=1728, day='2031-05-05', ref='generated:statement'):
    with engine.write_tx(db) as conn:
        account = conn.execute("SELECT id FROM accounts WHERE currency='CAD' LIMIT 1").fetchone()[0]
        category = repo_ledger.ensure_uncategorized(conn)
        tid = repo_ledger.insert_transaction(
            conn, account_id=account, posted_on=day, amount_cents=-cents, flow_kind='purchase',
            description='Generated Books', counterparty='Generated Books', source='statement',
            external_id=ref, source_document_id=None, source_confidence=1.0,
        )
        assert tid is not None
        repo_ledger.insert_split(conn, transaction_id=tid, category_id=category, amount_cents=-cents)
        return tid


def _approval(detail):
    account = next(a for a in detail['accounts'] if a['currency'] == 'CAD' and a['is_active'])
    return {'merchant': 'Generated Books', 'total': '17.28', 'purchased_on': '2031-05-05',
            'category_name': 'Groceries', 'account_id': account['id']}


def _separate(detail):
    return {**_approval(detail), 'receipt_token': detail['receipt_token'],
            'acknowledge_separate_purchase': 'true', 'separate_purchase_reason': 'Verified two purchases'}


@pytest.mark.parametrize('surface', ['browser', 'keyed'])
@pytest.mark.parametrize('correction', ['total', 'date'])
def test_separate_purchase_requires_corrected_candidates(keyed, app_env, make_jpeg, fake_llm, surface, correction):
    browser = TestClient(keyed.app, follow_redirects=False)
    first = _purchase(app_env)
    total, day = ('71.28', '2031-05-05') if correction == 'total' else ('17.28', '2031-05-14')
    second = _purchase(app_env, cents=7128 if correction == 'total' else 1728, day=day, ref='generated:second')
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm)
    assert [row['id'] for row in detail['candidates']] == [first]
    workflow = keyed.get('/api/help').json()['workflows']['review_documents']
    assert workflow['start'] == 'GET /api/review'
    extraction = detail['extraction']['id']
    preview_op, approve_op = 'POST /review/{extraction_id}/preview-purchases', 'POST /review/{extraction_id}/approve'
    for op in (preview_op, approve_op):
        for field in ('total', 'purchased_on', 'receipt_token', 'candidate_revision'):
            assert field in workflow['operations'][op]
    path = _path(workflow, approve_op, extraction_id=extraction)
    preview = _path(workflow, preview_op, extraction_id=extraction)
    form = Forms(browser.get('/review').text).at(path)
    assert any(button.get('formaction') == preview for button in form['buttons'])
    assert 'acknowledge_separate_purchase' in form['fields']
    revision = form['fields']['candidate_revision']
    assert revision['type'] == 'hidden' and revision['value'] == detail['candidate_revision']
    client = browser if surface == 'browser' else keyed
    held = {**_separate(detail), 'total': total, 'purchased_on': day,
            'candidate_revision': revision['value'] if surface == 'browser' else detail['candidate_revision']}
    before = _snapshot(app_env)
    refused = client.post(path, data=held, headers={'Accept': 'text/html,application/xhtml+xml'})
    assert refused.status_code == 409
    if surface == 'browser':
        href = f"/processing/{detail['doc_id']}/review/{detail['receipt_token']}"
        assert f'href="{href}"' in refused.text and 'Review receipt' in refused.text
        assert refused.headers['cache-control'] == 'no-store'
        assert held['separate_purchase_reason'] not in refused.text
        reopened = Forms(browser.get(href).raise_for_status().text).at(path)['fields']
        assert 'checked' not in reopened['acknowledge_separate_purchase']
    else:
        assert 'Check possible matches' in refused.json()['detail']
    assert _snapshot(app_env) == before

    terms = {k: held[k] for k in ('receipt_token', 'total', 'purchased_on')}
    assert keyed.post(preview, data=dict(terms, receipt_token='stale')).status_code == 409
    result = keyed.post(preview, data=terms)
    assert result.status_code == 200 and result.headers['X-FN-Caller'] == 'api'
    assert result.headers['Cache-Control'] == 'no-store'
    checked = result.json()
    assert checked['extraction_id'] == extraction and checked['receipt_token'] == held['receipt_token']
    assert checked['purchased_on'] == day and checked['total_cents'] == (7128 if correction == 'total' else 1728)
    assert [row['id'] for row in checked['candidates']] == [second]
    assert not checked['candidates'][0]['can_attach']
    assert checked['candidate_revision'] and checked['candidate_revision'] != held['candidate_revision']
    page = browser.post(preview, data=held).raise_for_status().text
    matches = page.split('Possible matches for ', 1)[1].split('</ul>', 1)[0]
    assert f'#{second} · {day}' in matches and f'#{first} · 2031-05-05' not in matches
    assert f'/review/{extraction}/attach' not in page and held['separate_purchase_reason'] not in page
    fresh = Forms(page).at(path)['fields']
    assert 'checked' not in fresh['acknowledge_separate_purchase']
    assert fresh['total']['value'] == total and fresh['purchased_on']['value'] == day
    assert fresh['candidate_revision']['value'] == checked['candidate_revision']
    assert client.post(path, data=held).status_code == 409 and _snapshot(app_env) == before
    decision = dict(held, candidate_revision=fresh['candidate_revision']['value'] if surface == 'browser'
                    else checked['candidate_revision'])
    assert client.post(path, data=decision).status_code == 303
    settled = _get(keyed, f"/api/review/documents/{detail['doc_id']}")
    assert settled['receipt'] == detail['receipt'] and settled['candidate_revision'] is None
    new_id = settled['extraction']['transaction_id']
    assert new_id not in (None, first, second)
    txn = keyed.get(f'/api/finance/transactions/{new_id}').raise_for_status().json()
    assert txn['posted_on'] == day and txn['amount_cents'] == -checked['total_cents']
    assert [s['amount_cents'] for s in txn['splits']] == [txn['amount_cents']]
    event, = txn['evidence']['bank_receipt_decisions']
    assert json.loads(event['candidate_transaction_ids_json']) == [second]


@pytest.mark.parametrize('change', ['appeared', 'additional', 'edited', 'restored', 'replaced', 'removed'])
def test_separate_purchase_binds_current_candidate_lifetimes(keyed, app_env, make_jpeg, fake_llm, change):
    browser = TestClient(keyed.app, follow_redirects=False)
    if change != 'appeared':
        tid = _purchase(app_env)
    old = _stage(keyed, app_env, make_jpeg(), fake_llm)
    path = f"/review/{old['extraction']['id']}/approve"
    held = _separate(old)
    if change != 'appeared':
        held['candidate_revision'] = Forms(browser.get('/review').text).at(path)['fields']['candidate_revision']['value']
    if change in ('appeared', 'additional'):
        _purchase(app_env, ref='generated:late')
    elif change in ('edited', 'restored'):
        with engine.write_tx(app_env) as conn:
            conn.execute("UPDATE transactions SET counterparty='Other merchant' WHERE id=?", (tid,))
            if change == 'restored':
                conn.execute("UPDATE transactions SET counterparty='Generated Books' WHERE id=?", (tid,))
    else:
        with engine.write_tx(app_env) as conn:
            conn.execute('DELETE FROM transaction_splits WHERE transaction_id=?', (tid,))
            conn.execute('DELETE FROM transactions WHERE id=?', (tid,))
        if change == 'replaced':
            assert _purchase(app_env) == tid
    current = _get(keyed, f"/api/review/documents/{old['doc_id']}")
    assert current['receipt_token'] == old['receipt_token']
    assert current['candidate_revision'] != old['candidate_revision']
    if change in ('restored', 'replaced'):
        assert old['candidates'] == current['candidates']
    before = _snapshot(app_env)
    for client in (browser, keyed):
        assert client.post(path, data=held).status_code == 409
        assert client.post(path, data=_separate(current)).status_code == 409
        if change != 'removed':
            repeated = [held.get('candidate_revision', 'stale'), current['candidate_revision']]
            assert client.post(path, data=dict(held, candidate_revision=repeated)).status_code == 409
    assert _snapshot(app_env) == before
    if change != 'removed':
        fresh = dict(held, candidate_revision=current['candidate_revision'])
        assert keyed.post(path, data=fresh).status_code == 303
        result = _get(keyed, f"/api/review/documents/{old['doc_id']}")
        assert result['separate_purchase']['reason'] == held['separate_purchase_reason']


def test_candidate_revision_cannot_move_between_receipts_or_dates(keyed, app_env, make_jpeg, fake_llm):
    _purchase(app_env)
    first = _stage(keyed, app_env, make_jpeg(), fake_llm)
    second = _stage(keyed, app_env, make_jpeg(color=(20, 30, 40)), fake_llm)
    assert first['candidates'] == second['candidates']
    path = f"/review/{first['extraction']['id']}/approve"
    held = _separate(first)
    before = _snapshot(app_env)
    assert keyed.post(path, data=dict(held, candidate_revision=second['candidate_revision'])).status_code == 409
    # The same purchase remains within seven days of both dates.
    changed = dict(held, purchased_on='2031-05-06', candidate_revision=first['candidate_revision'])
    assert keyed.post(path, data=changed).status_code == 409
    assert _snapshot(app_env) == before
    # Correcting away from the match needs no separate-purchase override.
    ordinary = dict(_approval(first), receipt_token=first['receipt_token'], total='71.28')
    assert keyed.post(path, data=ordinary).status_code == 303
    saved = _get(keyed, f"/api/review/documents/{first['doc_id']}")
    assert saved['separate_purchase'] is None and saved['extraction']['review_status'] == 'approved'


@pytest.mark.parametrize('action', ['approve', 'attach', 'reject'])
def test_receipt_decision_refuses_reused_ids(keyed, app_env, make_jpeg, fake_llm, action):
    browser = TestClient(keyed.app, follow_redirects=False)
    if action == 'attach':
        tid = _purchase(app_env)
    old = _stage(keyed, app_env, make_jpeg(), fake_llm)
    doc, extraction = old['doc_id'], old['extraction']['id']
    path = f'/review/{extraction}/{action}'
    form = Forms(browser.get('/review').text).at(path)
    fields = {}
    if action == 'approve':
        fields = _approval(old)
    elif action == 'attach':
        assert [c['id'] for c in old['candidates']] == [tid]
        fields = {'transaction_id': tid, 'reason': 'Generated matching purchase'}
    assert keyed.post(f'/review/doc/{doc}/delete').status_code == 303
    new = _stage(keyed, app_env, make_jpeg(color=(10, 30, 50)), fake_llm)
    assert new['doc_id'] == doc and new['extraction']['id'] == extraction
    assert new['receipt'] == old['receipt'] and new['sha256'] != old['sha256']
    before = _snapshot(app_env)
    held = {**fields, 'receipt_token': old['receipt_token']}
    assert keyed.post(path, data=held).status_code == 409
    assert old['receipt_token'] and old['receipt_token'] != new['receipt_token']
    assert form['fields']['receipt_token']['value'] == old['receipt_token']
    assert browser.post(path, data=held).status_code == 409
    assert keyed.post(path, data=fields).status_code == 409
    assert browser.post(path, data=fields).status_code == 409
    repeated = {**fields, 'receipt_token': [old['receipt_token'], new['receipt_token']]}
    assert keyed.post(path, data=repeated).status_code == 409
    assert _snapshot(app_env) == before
    page = browser.get('/review').text
    assert new['original_href'] in page and old['original_href'] not in page
    current = Forms(page).at(path)['fields']['receipt_token']
    assert current['type'] == 'hidden' and current['value'] == new['receipt_token']
    assert browser.post(path, data={**fields, 'receipt_token': current['value']}).status_code == 303
    result = _get(keyed, f'/api/review/documents/{doc}')
    assert result['receipt_token'] is None
    if action == 'reject':
        assert result['status'] == 'archived' and result['extraction']['review_status'] == 'rejected'
    else:
        assert result['status'] == 'processed' and result['extraction']['review_status'] == 'approved'
        if action == 'attach':
            assert result['attachment'] == fields
        else:
            booked = keyed.get(f'/api/documents/{doc}').json()['transaction_ids']
            assert booked == [result['extraction']['transaction_id']]


def test_only_latest_pending_extraction_can_be_rejected(keyed, app_env, make_jpeg, fake_llm):
    raw = make_jpeg()
    first = _stage(keyed, app_env, raw, fake_llm)
    latest = _stage(keyed, app_env, raw, fake_llm)
    assert first['doc_id'] == latest['doc_id'] and first['receipt'] == latest['receipt']
    assert first['extraction']['id'] != latest['extraction']['id']
    assert first['receipt_token'] != latest['receipt_token']
    before = _snapshot(app_env)
    old_path = f"/review/{first['extraction']['id']}/reject"
    path = f"/review/{latest['extraction']['id']}/reject"
    for url, token in ((old_path, first['receipt_token']), (old_path, latest['receipt_token']),
                       (path, first['receipt_token'])):
        assert keyed.post(url, data={'receipt_token': token}).status_code == 409
    assert _snapshot(app_env) == before
    assert keyed.post(path, data={'receipt_token': latest['receipt_token']}).status_code == 303
    settled = _get(keyed, f"/api/review/documents/{latest['doc_id']}")
    assert settled['status'] == 'archived' and settled['extraction']['review_status'] == 'rejected'


def test_changed_extraction_invalidates_review_of_same_file(keyed, app_env, make_jpeg, fake_llm):
    old = _stage(keyed, app_env, make_jpeg(), fake_llm)
    extraction = old['extraction']['id']
    # Fault injection on the generated fixture only: IDs and original bytes are unchanged.
    with engine.write_tx(app_env) as conn:
        conn.execute("""UPDATE ingest_extractions
                         SET extracted_json=json_set(extracted_json, '$.total_cents', 7128) WHERE id=?""",
                     (extraction,))
    current = _get(keyed, f"/api/review/documents/{old['doc_id']}")
    assert current['sha256'] == old['sha256'] and current['receipt']['total_cents'] == 7128
    before = _snapshot(app_env)
    response = keyed.post(f'/review/{extraction}/approve',
                          data={**_approval(old), 'receipt_token': old['receipt_token']})
    assert response.status_code == 409 and _snapshot(app_env) == before
    assert old['receipt_token'] != current['receipt_token']


@pytest.mark.parametrize('cents,day', [(7128, '2031-05-05'), (1728, '2031-05-13')])
def test_correction_cannot_turn_existing_purchase_into_new_booking(keyed, app_env, make_jpeg, fake_llm, cents, day):
    tid = _purchase(app_env)
    detail = _stage(keyed, app_env, make_jpeg(), fake_llm, cents=cents, day=day)
    assert detail['candidates'] == []
    path = f"/review/{detail['extraction']['id']}"
    before = _snapshot(app_env)
    decision = {'receipt_token': detail['receipt_token']}
    blocked = keyed.post(path + '/approve', data={**decision, **_approval(detail)})
    assert blocked.status_code == 409 and 'leave this receipt in review' in blocked.text
    refused = keyed.post(path + '/attach', data={**decision, 'transaction_id': tid, 'reason': 'Same purchase'})
    assert refused.status_code == 409 and 'invalid_receipt_target' in refused.text
    assert _snapshot(app_env) == before
