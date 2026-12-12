"""Generated receipt decisions against deleted, replaced and corrected evidence."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.db import engine, repo_ledger
from app.ingest.pipeline import process_document
from app.ingest.schemas import ExtractedReceipt
from tests.test_design_evidence import Forms
from tests.test_review_api import _get, _snapshot, keyed  # noqa: F401 - fixture reuse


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


def _purchase(db):
    with engine.write_tx(db) as conn:
        account = conn.execute("SELECT id FROM accounts WHERE currency='CAD' LIMIT 1").fetchone()[0]
        category = repo_ledger.ensure_uncategorized(conn)
        tid = repo_ledger.insert_transaction(
            conn, account_id=account, posted_on='2031-05-05', amount_cents=-1728, flow_kind='purchase',
            description='Generated Books', counterparty='Generated Books', source='statement',
            external_id='generated:statement', source_document_id=None, source_confidence=1.0,
        )
        assert tid is not None
        repo_ledger.insert_split(conn, transaction_id=tid, category_id=category, amount_cents=-1728)
        return tid


def _approval(detail):
    account = next(a for a in detail['accounts'] if a['currency'] == 'CAD' and a['is_active'])
    return {'merchant': 'Generated Books', 'total': '17.28', 'purchased_on': '2031-05-05',
            'category_name': 'Groceries', 'account_id': account['id']}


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
