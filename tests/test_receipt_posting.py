"""Generated purchase evidence through capture, bank intake and statement approval."""
import json

import pytest

from app.banking.receipts import receipt_comparison, receipt_selection
from app.config import Settings, get_settings
from app.db import (
    engine, repo_activity, repo_card_holders, repo_documents, repo_period_policy, repo_statement_expectations,
)
from app.ingest.pipeline import process_document
from app.ingest.promote import promote_receipt
from app.ingest.schemas import ExtractedReceipt
from app.ingest.storage import capture
from app.ingest.structured.service import confirm_import
from app.reconcile import apply, intake, intake_sources, receipt_posting
from tests.test_automatic_intake import reader
from tests.test_banking_feed import banking, row
from tests.test_review_api import _get, _path
from tests.test_structured_imports import _csv, _preview_csv


@pytest.fixture
def card(banking, tmp_path, monkeypatch):
    service, connection, account, pages, _ = banking
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', service.db_path)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'generated'))
    monkeypatch.setenv('TRIAGE_ENABLED', 'false')
    get_settings.cache_clear()
    with engine.write_tx(service.db_path) as conn:
        conn.execute("UPDATE accounts SET kind='credit' WHERE id=?", (account,))
        conn.execute("INSERT INTO accounts(name,kind) VALUES ('Generated cash','cash')")
        [credit] = repo_card_holders.card_accounts(conn)
        repo_card_holders.register(conn, account_key=credit['account_key'], card_last4='0123',
                                   role='supplementary')
        repo_statement_expectations.record_policy(
            conn, account_id=account, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')
    pages[0]['added'] = [row(amount=20, name='CARD PURCHASE GENERATED CAFE')]
    yield service, connection, account, pages
    get_settings.cache_clear()


def _statement(account):
    raw = _csv(('2026-06-12', 'POS PURCHASE GENERATED CAFE', '-20.00', 'CAD', 'posted', 'sale'))
    imported = _preview_csv(raw, account_id=account).imported
    result = confirm_import(imported['id'], expected_revision=imported['revision'])
    assert result['status'] == 'confirmed'


def _receipt(**changes):
    return ExtractedReceipt(merchant='Generated-Cafe', purchased_on='2026-06-12',
                            total_cents=2000, currency='CAD', confidence=.99, card_last4='0123',
                            category_guess='Groceries').model_copy(update=changes)


def _capture(db, fake_llm, make_jpeg, receipt):
    doc = capture(raw=make_jpeg(), original_name='generated.jpg', channel='web')['source_document_id']
    return doc, process_document(db, doc, fake_llm(receipt))


@pytest.mark.parametrize('order', ['BRS', 'SBR', 'BSR', 'SRB', 'RBS', 'RSB'])
def test_one_booking_in_every_arrival_order(card, fake_llm, make_jpeg, order):
    service, connection, account, _ = card
    receipt = _receipt()
    for step in order:
        if step == 'B':
            service.sync(connection)
        elif step == 'S':
            _statement(account)
        else:
            doc, result = _capture(service.db_path, fake_llm, make_jpeg, receipt)
            assert result['status'] == ('inserted' if order.startswith('R') else 'attached')
        with engine.read_conn(service.db_path) as conn:
            [txn] = conn.execute('SELECT * FROM transactions')
            assert (txn['account_id'], txn['amount_cents'], txn['flow_kind']) == (account, -2000, 'purchase')
            assert [s[0] for s in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
    with engine.read_conn(service.db_path) as conn:
        assert {(s['source'], s['transaction_id']) for s in conn.execute('SELECT * FROM v_posting_sources')} == {
            ('bank', txn['id']), ('statement', txn['id'])}
        extraction = conn.execute("SELECT * FROM ingest_extractions WHERE doc_kind='receipt'").fetchone()
        assert extraction['transaction_id'] == txn['id'] and extraction['extracted_json'] == receipt.model_dump_json()
        assert conn.execute('SELECT status FROM source_documents WHERE id=?', (doc,)).fetchone()[0] == 'processed'
        if not order.startswith('R'):
            [evidence] = conn.execute('SELECT * FROM bank_receipt_evidence')
            assert (evidence['transaction_id'], evidence['actor']) == (txn['id'], 'system:intake')
            assert not conn.execute('SELECT 1 FROM merchant_resolution_claims').fetchone()


@pytest.mark.parametrize('changes', [
    {'purchased_on': ''}, {'purchased_on': '2026-06-31'}, {'purchased_on': '20260612'},
    {'purchased_on': '2026-06-11'}, {'card_last4': ''}, {'card_last4': '123%'},
    {'card_last4': '4567'}, {'merchant': 'Generated Cafe 2'}, {'merchant': ''},
    {'merchant': 'Generated Cafe REF:OTHER'}, {'unreadable_fields': ['purchased_on']},
])
def test_weak_receipt_cannot_attach_or_duplicate_a_posting(card, fake_llm, make_jpeg, changes):
    service, connection, _, pages = card
    pages[0]['added'][0]['name'] += ' REF:EXAMPLE'
    service.sync(connection)
    doc, result = _capture(service.db_path, fake_llm, make_jpeg, _receipt(**changes))
    assert result['status'] == 'needs_review'
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT status FROM source_documents WHERE id=?', (doc,)).fetchone()[0] == 'needs_review'
        assert tuple(conn.execute('SELECT transaction_id,review_status FROM ingest_extractions').fetchone()) == (None, 'pending')
        assert not conn.execute('SELECT 1 FROM bank_receipt_evidence').fetchone()
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]


@pytest.mark.parametrize('locked', [None, '2026-06', '2026-07'])
def test_reference_allows_posting_lag_only_with_both_months_open(card, fake_llm, make_jpeg, locked):
    service, connection, _, pages = card
    pages[0]['added'][0].update(date='2026-07-01', payment_meta={'reference_number': 'SALE-002'})
    service.sync(connection)
    if locked:
        with engine.write_tx(service.db_path) as conn:
            repo_period_policy.close_period(conn, locked, snapshot={'generated': True}, exceptions=[],
                actor='test', reason='Generated lock', operation_key='generated:lock')
    receipt = _receipt(purchased_on='2026-06-30', merchant='Generated Cafe REF:SALE-002')
    doc, result = _capture(service.db_path, fake_llm, make_jpeg, receipt)
    if not locked:
        assert result['status'] == 'attached'
        assert process_document(service.db_path, doc, fake_llm(receipt))['status'] == 'duplicate'
    else:
        assert result['status'] == 'needs_review'
    with engine.read_conn(service.db_path) as conn:
        assert [r[0] for r in conn.execute('SELECT posted_on FROM transactions')] == ['2026-07-01']
        assert conn.execute('SELECT COUNT(*) FROM bank_receipt_evidence').fetchone()[0] == (0 if locked else 1)
        assert conn.execute('SELECT status FROM source_documents WHERE id=?', (doc,)).fetchone()[0] == (
            'needs_review' if locked else 'processed')


@pytest.mark.parametrize('case', [
    'repeat', 'same_digits', 'other_account', 'two_accounts', 'marked_wrong', 'modified', 'fee', 'conflicting_merchant',
])
def test_ambiguous_or_disputed_evidence_stays_pending(card, make_jpeg, fake_llm, case):
    service, connection, account, pages = card
    sale = pages[0]['added'][0]
    if case == 'repeat':
        pages[0]['added'].append({**sale, 'transaction_id': 'second-sale'})
    if case == 'fee':
        sale['name'] = 'BANK FEE'
    if case == 'conflicting_merchant':
        sale['name'] = 'POS PURCHASE ANOTHER SHOP'
    service.sync(connection)
    if case in ('same_digits', 'other_account', 'two_accounts'):
        with engine.write_tx(service.db_path) as conn:
            other = conn.execute("INSERT INTO accounts(name,kind) VALUES ('Generated other','credit') RETURNING id").fetchone()[0]
            credit = next(a for a in repo_card_holders.card_accounts(conn) if a['account_id'] == other)
            repo_card_holders.register(conn, account_key=credit['account_key'],
                                       card_last4='0123' if case == 'same_digits' else '4567', role='primary')
            if case == 'two_accounts':
                repo_statement_expectations.record_policy(
                    conn, account_id=other, effective_from_month='2026-01', configuration_state='configured',
                    requirement_mode='required', cadence='monthly', actor='test', reason='Generated peer')
        if case == 'two_accounts':
            _statement(other)
    if case == 'marked_wrong':
        with engine.write_tx(service.db_path) as conn:
            [entry] = repo_activity.query(conn, home_currency='CAD', month='2026-06')['rows']
            repo_activity.review(conn, activity_id=entry['activity_id'], revision=entry['revision'],
                                 month='2026-06', expected_event_id=0, action='wrong',
                                 operation_key='generated:wrong', actor='test', home_currency='CAD')
    if case == 'modified':
        pages.append({'added': [], 'modified': [{**sale, 'amount': 30}], 'removed': [],
                      'has_more': False, 'next_cursor': 'second'})
        service.sync(connection)
    receipt = _receipt(card_last4='4567' if case == 'other_account' else '0123')
    _, result = _capture(service.db_path, fake_llm, make_jpeg, receipt)
    assert result['status'] == 'needs_review'
    with engine.read_conn(service.db_path) as conn:
        expected = [account, other] if case == 'two_accounts' else [account] * (2 if case == 'repeat' else 1)
        assert [t[0] for t in conn.execute('SELECT account_id FROM transactions ORDER BY id')] == expected
        assert not conn.execute('SELECT 1 FROM bank_receipt_evidence').fetchone()


def _promote(conn, receipt, account, *, human=False):
    sha = 'b' * 64
    doc = repo_documents.insert_source_document(conn, kind='receipt', original_name='generated.jpg',
            storage_ref='generated.jpg', sha256=sha, mime_type='image/jpeg')
    extraction = repo_documents.insert_extraction(conn, source_document_id=doc, doc_kind='receipt',
            extracted_json=receipt.model_dump_json(), confidence=.99, external_id='rcpt:' + sha[:16],
            proposed_account_id=None, proposed_category_id=None, review_status='pending' if human else 'auto')
    return promote_receipt(conn, source_document_id=doc, sha256=sha, receipt=receipt,
                           extraction_id=extraction, account_id=account, human_review=human)


@pytest.mark.parametrize('human', [True, False])
def test_explicit_account_does_not_turn_manual_approval_into_attachment(card, human):
    service, connection, account, _ = card
    service.sync(connection)
    with engine.write_tx(service.db_path) as conn:
        result = _promote(conn, _receipt(card_last4=''), account, human=human)
    assert result['status'] == ('needs_review' if human else 'attached')
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM bank_receipt_evidence').fetchone()[0] == (0 if human else 1)


def test_provisional_proof_is_independent_of_posting_uniqueness(card):
    service, connection, account, pages = card
    with engine.write_tx(service.db_path) as conn:
        result = _promote(conn, _receipt(card_last4=''), account)
    # Two real posted purchases compete for one receipt. Neither may claim it.
    pages[0]['added'].append({**pages[0]['added'][0], 'transaction_id': 'second-sale'})
    service.sync(connection)
    with engine.read_conn(service.db_path) as conn:
        events = [intake_sources.validate(conn, source, 'CAD', service)
                  for source in intake_sources.bank_rows(conn, connection)]
        assert len(events) == 2
        assert all(receipt_posting.receipt_matches(conn, event, result['transaction_id']) for event in events)
        assert not any(receipt_posting.has_unplaced_receipt(conn, event) for event in events)
        assert not conn.execute('SELECT 1 FROM bank_associations').fetchone()
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]


@pytest.mark.parametrize('changes', [
    {'card_last4': ''}, {'purchased_on': ''}, {'unreadable_fields': ['purchased_on']},
])
def test_ambiguous_receipt_first_cannot_hide_behind_a_fallback(card, fake_llm, make_jpeg, changes):
    service, connection, account, _ = card
    _, receipt = _capture(service.db_path, fake_llm, make_jpeg, _receipt(**changes))
    assert receipt['status'] == 'inserted'  # Existing provisional receipt path.
    with engine.write_tx(service.db_path) as conn:
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=?', (account,))
    service.sync(connection)
    with engine.write_tx(service.db_path) as conn:
        conn.execute('UPDATE accounts SET is_active=1 WHERE id=?', (account,))
    with engine.read_conn(service.db_path) as conn:
        [source] = intake_sources.bank_rows(conn, connection)
        event = intake_sources.validate(conn, source, 'CAD', service)
        assert not receipt_posting.receipt_matches(conn, event, receipt['transaction_id'])
        assert receipt_posting.has_unplaced_receipt(conn, event)
    assert intake.recover(service)
    with engine.read_conn(service.db_path) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
        assert not conn.execute('SELECT 1 FROM bank_receipt_evidence').fetchone()
        assert not conn.execute('SELECT 1 FROM bank_associations').fetchone()
        assert conn.execute('SELECT state FROM intake_events ORDER BY id DESC LIMIT 1').fetchone()[0] == 'held'


def test_explicit_separate_purchase_cannot_be_auto_claimed_later(card):
    service, connection, account, pages = card
    sale = pages[0]['added'][0]
    service.sync(connection)
    receipt = _receipt()
    with engine.write_tx(service.db_path) as conn:
        pending = _promote(conn, receipt, account, human=True)
        extraction = conn.execute('SELECT * FROM ingest_extractions WHERE id=?', (pending['extraction_id'],)).fetchone()
        selection = receipt_selection(conn, extraction)
        assert selection is not None
        comparison = receipt_comparison(conn, receipt.model_dump_json(), 'CAD', writable=True, receipt_token=selection[0])
        separate = promote_receipt(conn, source_document_id=extraction['source_document_id'], sha256='b' * 64,
                receipt=receipt, extraction_id=extraction['id'], account_id=account, human_review=True,
                acknowledge_separate_purchase=True, separate_purchase_reason='Generated review',
                candidate_revision=comparison.candidate_revision)
    pages.append({'added': [{**sale, 'transaction_id': 'second-sale'}], 'modified': [],
                  'removed': [], 'has_more': False, 'next_cursor': 'second'})
    service.sync(connection)
    with engine.read_conn(service.db_path) as conn:
        [source] = intake_sources.bank_rows(conn, connection)
        event = intake_sources.validate(conn, source, 'CAD', service)
        assert not receipt_posting.receipt_matches(conn, event, separate['transaction_id'])
        assert conn.execute('SELECT transaction_id FROM bank_receipt_decisions').fetchone()[0] == separate['transaction_id']
        assert conn.execute('SELECT COUNT(*) FROM bank_associations').fetchone()[0] == 1


def test_second_photo_cannot_duplicate_an_already_cleared_receipt(card, fake_llm, make_jpeg):
    service, _, account, _ = card
    receipt = _receipt(merchant='Generated Kiosk')
    _, first = _capture(service.db_path, fake_llm, make_jpeg, receipt)
    _statement(account)
    with engine.write_tx(service.db_path) as conn:
        [line] = conn.execute('SELECT id FROM statement_lines')
        apply.confirm_match(conn, line['id'], first['transaction_id'])
    _, second = _capture(service.db_path, fake_llm, lambda: make_jpeg(color=(20, 60, 40)), receipt)
    assert second['status'] == 'needs_review'
    with engine.read_conn(service.db_path) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
        assert not conn.execute('SELECT 1 FROM bank_receipt_evidence').fetchone()


def test_statement_cleared_receipt_requires_current_separate_purchase_review(card, reader, fake_llm, make_jpeg):
    service, _, account, _ = card
    _, first = _capture(service.db_path, fake_llm, make_jpeg, _receipt())
    _statement(account)
    with engine.read_conn(service.db_path) as conn:
        [line] = conn.execute('SELECT * FROM statement_lines')
        assert line['matched_transaction_id'] == first['transaction_id']
        assert not conn.execute('SELECT 1 FROM bank_associations').fetchone()

    other = _receipt(merchant='Generated Kiosk', purchased_on='2026-06-19')
    doc, pending = _capture(service.db_path, fake_llm, lambda: make_jpeg(color=(20, 60, 40)), other)
    assert pending['status'] == 'needs_review'
    client = reader()
    client.follow_redirects = False
    workflow = client.get('/api/help').json()['workflows']['review_documents']
    href = _path(workflow, 'GET /api/review/documents/{doc_id}', doc_id=doc)
    detail = _get(client, href)
    [choice] = detail['candidates']
    assert (choice['id'], choice['source'], choice['recon_status']) == (first['transaction_id'], 'receipt', 'cleared')
    assert not choice['can_attach'] and not choice['period_locked']
    review = client.get('/review')
    assert review.status_code == 200 and 'Already has a receipt' in review.text
    assert 'Closed period' not in review.text
    assert detail['candidate_revision']
    extraction = pending['extraction_id']
    attach = _path(workflow, 'POST /review/{extraction_id}/attach', extraction_id=extraction)
    refused = client.post(attach, data={'receipt_token': detail['receipt_token'], 'transaction_id': choice['id'],
                                        'reason': 'Generated attachment attempt'})
    assert refused.status_code == 409 and 'invalid_receipt_target' in refused.text
    approve = _path(workflow, 'POST /review/{extraction_id}/approve', extraction_id=extraction)
    form = {'receipt_token': detail['receipt_token'], 'merchant': other.merchant, 'total': '20.00',
            'purchased_on': other.purchased_on, 'category_name': 'Uncategorized', 'account_id': account}
    assert client.post(approve, data=form).status_code == 409
    decision = dict(form, acknowledge_separate_purchase='true', separate_purchase_reason='Verified another purchase')
    assert client.post(approve, data=decision).status_code == 409

    # Restoring the same match leaves the displayed transaction unchanged, but invalidates the review.
    with engine.write_tx(service.db_path) as conn:
        apply.unreconcile_document(conn, line['source_document_id'])
        apply.confirm_match(conn, line['id'], first['transaction_id'])
    current = _get(client, href)
    assert current['candidates'] == detail['candidates'] and current['receipt_token'] == detail['receipt_token']
    assert current['candidate_revision'] != detail['candidate_revision']
    assert client.post(approve, data=dict(decision, candidate_revision=detail['candidate_revision'])).status_code == 409
    with engine.read_conn(service.db_path) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
        assert not conn.execute('SELECT 1 FROM bank_receipt_decisions').fetchone()

    reviewed = dict(decision, candidate_revision=current['candidate_revision'])
    assert client.post(approve, data=reviewed).status_code == 303
    assert client.post(approve, data=reviewed).status_code == 303
    saved = _get(client, href)
    new_id = saved['extraction']['transaction_id']
    assert new_id and new_id != first['transaction_id']
    assert saved['separate_purchase'] == {'transaction_id': new_id, 'reason': decision['separate_purchase_reason']}
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT matched_transaction_id FROM statement_lines').fetchone()[0] == first['transaction_id']
        assert not conn.execute('SELECT 1 FROM bank_receipt_evidence').fetchone()
        [audit] = conn.execute('SELECT * FROM bank_receipt_decisions')
        assert audit['transaction_id'] == new_id and json.loads(audit['candidate_transaction_ids_json']) == [choice['id']]
        assert [tuple(r) for r in conn.execute('''SELECT t.id, t.amount_cents, SUM(s.amount_cents)
            FROM transactions t LEFT JOIN transaction_splits s ON s.transaction_id=t.id GROUP BY t.id ORDER BY t.id''')] == [
            (first['transaction_id'], -2000, -2000), (new_id, -2000, -2000)]


@pytest.mark.parametrize('changes', [{'card_last4': '9876'}, {'unreadable_fields': ['card_last4']}])
def test_an_observed_or_unreadable_card_is_not_a_registration(card, fake_llm, make_jpeg, changes):
    service, _, account, _ = card
    with engine.write_tx(service.db_path) as conn:
        repo_card_holders.observe(conn, '9876', account_id=account)
        conn.execute("UPDATE accounts SET external_ref='generated9876' WHERE id=?", (account,))
    _, result = _capture(service.db_path, fake_llm, make_jpeg, _receipt(**changes))
    assert result['status'] == 'inserted'
    with engine.read_conn(service.db_path) as conn:
        [txn] = conn.execute('SELECT a.kind FROM transactions t JOIN accounts a ON a.id=t.account_id')
        assert txn['kind'] == 'cash'


def test_newer_pending_extraction_prevents_claiming_the_old_receipt(card, fake_llm, make_jpeg):
    service, connection, _, _ = card
    doc, first = _capture(service.db_path, fake_llm, make_jpeg, _receipt())
    newer = process_document(service.db_path, doc, fake_llm(_receipt(merchant='Unknown', confidence=0)))
    assert newer['status'] == 'needs_review'
    service.sync(connection)
    with engine.read_conn(service.db_path) as conn:
        [source] = intake_sources.bank_rows(conn, connection)
        event = intake_sources.validate(conn, source, 'CAD', service)
        assert not receipt_posting.receipt_matches(conn, event, first['transaction_id'])
        assert not conn.execute('SELECT 1 FROM bank_associations').fetchone()
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
