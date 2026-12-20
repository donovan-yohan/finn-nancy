"""Generated originals through the shared structured confirmation writer."""
import pytest

from app.config import get_settings
from app.db import engine, repo_close, repo_documents, repo_statement_expectations, repo_structured_imports
from app.ingest.structured import service
from tests.test_structured_import_api import PREVIEW, ROOT, _id, _json, _upload, client
from tests.test_structured_imports import _csv, _ofx, _preview_csv


SALE = _csv(('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-20.00', 'CAD', 'posted', 'sale'))
OFX = _ofx(('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-20.00', 'sale'),
           account_token='generated-1234')


def _require_statement(db):
    with engine.write_tx(db) as conn:
        repo_statement_expectations.record_policy(
            conn, account_id=7, effective_from_month='2026-01', configuration_state='configured',
            requirement_mode='required', cadence='monthly', actor='test', reason='Generated statement')


def _status(conn, source):
    document = repo_documents.get_document(conn, source)
    assert document is not None
    return document['status']


def _submit(client, raw=OFX, **fields):
    return client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'ofx',
                                      'opening_balance': '100', **fields},
                       files={'file': ('generated.qfx', raw, 'application/x-ofx')})


def _interrupt_reparse(monkeypatch, action):
    reparse = service._reparse

    def interrupt(imported):
        parsed = reparse(imported)
        monkeypatch.setattr(service, '_reparse', reparse)
        action(imported)
        return parsed

    monkeypatch.setattr(service, '_reparse', interrupt)


@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('change', ['suffix', 'inactive', 'currency', 'preview', 'read_only'])
def test_writer_rechecks_account_and_latest_preview(client, empty_db, monkeypatch, automatic, change):
    _require_statement(empty_db)
    attempts = []

    def compete(imported):
        attempts.append(imported['id'])
        if change == 'preview':
            other = service.preview_import(raw=OFX, original_name='other.qfx', account_id=7,
                                           declared_mime='application/x-ofx', adapter_kind='ofx')
            assert other.imported['supersedes_import_id'] == imported['id']
        elif change == 'read_only':
            monkeypatch.setenv('READ_ONLY', 'true')
            get_settings.cache_clear()
        else:
            with engine.write_tx(empty_db) as conn:
                if change == 'suffix':
                    conn.execute("UPDATE accounts SET external_ref='generated-5678' WHERE id=7")
                elif change == 'inactive':
                    conn.execute('UPDATE accounts SET is_active=0 WHERE id=7')
                else:
                    conn.execute("UPDATE accounts SET currency='EUR' WHERE id=7")

    if not automatic:
        attempt = _id(_submit(client))
    _interrupt_reparse(monkeypatch, compete)
    if automatic:
        response = _submit(client, action='import')
    else:
        response = client.post(f'/review/import/{attempt}/confirm', data={'expected_revision': 1})
    assert response.status_code == 409
    original, = attempts
    with engine.read_conn(empty_db) as conn:
        saved = repo_structured_imports.get_import(conn, original)
        assert saved is not None
        assert saved['status'] == 'preview_ready' and saved['evaluated_at'] is None
        assert not conn.execute('SELECT 1 FROM structured_provider_account_bindings').fetchone()
        assert not conn.execute('SELECT 1 FROM statement_reviews').fetchone()
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()
        assert not conn.execute('SELECT 1 FROM transactions').fetchone()


def test_new_preview_after_route_preflight_prevents_automatic_confirmation(client, empty_db, monkeypatch):
    from app.web.routes import structured_imports

    def compete(import_id, **kwargs):
        other = service.preview_import(raw=OFX, original_name='other.qfx', account_id=7,
                                       declared_mime='application/x-ofx', adapter_kind='ofx')
        assert other.imported['supersedes_import_id'] == import_id
        return service.confirm_import(import_id, **kwargs)

    monkeypatch.setattr(structured_imports, 'confirm_import', compete)
    assert _submit(client, action='import').status_code == 409
    with engine.read_conn(empty_db) as conn:
        assert [r[0] for r in conn.execute('SELECT status FROM structured_statement_imports')] == [
            'preview_ready', 'preview_ready']
        assert not conn.execute('SELECT 1 FROM structured_provider_account_bindings').fetchone()


def test_inactive_account_before_explicit_confirmation_cannot_stage(client, empty_db):
    attempt = _id(_submit(client))
    with engine.write_tx(empty_db) as conn:
        conn.execute('UPDATE accounts SET is_active=0 WHERE id=7')
    response = client.post(f'/review/import/{attempt}/confirm', data={'expected_revision': 1})
    assert response.status_code == 409
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()
        assert not conn.execute('SELECT 1 FROM structured_provider_account_bindings').fetchone()


def test_older_explicit_preview_cannot_override_a_different_posting_choice(client, empty_db):
    _require_statement(empty_db)
    original = _id(_upload(client, SALE, closing_balance='80'))
    later = _id(_upload(client, SALE, closing_balance='80', pending_column=''))
    assert later != original
    assert client.post(f'/review/import/{original}/confirm', data={'expected_revision': 1}).status_code == 409
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()
        assert not conn.execute('SELECT 1 FROM transactions').fetchone()


def test_recovered_mapping_cannot_race_confirmation_of_the_latest_mapping(client, empty_db, monkeypatch):
    raw = SALE.replace(b'fitid\n', b'fitid,other\n').replace(b'sale\n', b'sale,-20.00\n')
    original = _id(_upload(client, raw, closing_balance='80'))
    latest = _id(_upload(client, raw, closing_balance='80', amount_column='other'))

    def compete(imported):
        assert imported['id'] == original
        assert service.confirm_import(latest, expected_revision=1)['status'] == 'confirmed'

    _interrupt_reparse(monkeypatch, compete)
    response = client.post(f'/review/import/{original}/confirm', data={'expected_revision': 1})
    assert response.status_code == 409
    assert _json(client.get(f'{ROOT}/{original}'))['evaluated_at'] is None
    with engine.read_conn(empty_db) as conn:
        assert [row[0] for row in conn.execute('SELECT import_id FROM structured_statement_import_rows')] == [latest]


@pytest.mark.parametrize('raw', [SALE, SALE.replace(b'CAD', b'EUR')], ids=['confirmed', 'blocked'])
def test_competing_confirmation_returns_existing_evaluation(app_env, monkeypatch, raw):
    attempt = _preview_csv(raw).imported
    winners = []

    def compete(imported):
        winners.append(service.confirm_import(imported['id'], expected_revision=1, actor='test:winner'))

    _interrupt_reparse(monkeypatch, compete)
    result = service.confirm_import(attempt['id'], expected_revision=1)
    assert result == winners[0] and result['evaluated_at'] is not None
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT count(*) FROM structured_statement_import_audit WHERE import_id=?',
                            (attempt['id'],)).fetchone()[0] == 2


def test_preview_replay_does_not_reopen_a_confirmed_or_duplicate_document(client, empty_db):
    _require_statement(empty_db)
    for raw, status in [(SALE, 'confirmed'), (SALE + b'\n', 'duplicate')]:
        attempt = _id(_upload(client, raw, closing_balance='80', action='import'))
        detail = _json(client.get(f'{ROOT}/{attempt}'))
        assert detail['status'] == status
        source = detail['source_document_id']
        with engine.read_conn(empty_db) as conn:
            before = _status(conn, source)
            assert before == ('matched' if status == 'confirmed' else 'processed')
        assert _id(_upload(client, raw, closing_balance='80')) == attempt
        assert _json(client.get(f'{ROOT}/{attempt}')) == detail
        with engine.read_conn(empty_db) as conn:
            assert _status(conn, source) == before
            assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == 1


@pytest.mark.parametrize('adapter', ['csv', 'ofx'])
def test_reexport_compares_the_scoped_id_not_just_merchant_amount_and_date(client, empty_db, adapter):
    _require_statement(empty_db)

    def submit(raw):
        if adapter == 'csv':
            response = _upload(client, raw, closing_balance='80', action='import')
        else:
            response = _submit(client, raw, action='import')
        return _json(client.get(f'{ROOT}/{_id(response)}'))

    raw = SALE if adapter == 'csv' else OFX
    original = submit(raw)
    assert original['status'] == 'confirmed'
    assert submit(raw + b'\n')['status'] == 'duplicate'
    conflict = submit(raw.replace(b'sale', b'other-sale'))
    assert conflict['status'] == 'needs_review' and conflict['review_reasons'] == ['identity_conflict']
    assert conflict['staged_count'] == 0 and conflict['overlap_kind'] == 'ambiguous'
    assert not conflict['duplicate_count']
    if adapter == 'ofx':
        other = submit(raw.replace(b'generated-1234', b'other-1234'))
        assert other['status'] == 'needs_review' and other['overlap_kind'] == 'ambiguous'
    with engine.read_conn(empty_db) as conn:
        assert [tuple(row) for row in conn.execute('SELECT source_document_id,amount_cents FROM transactions')] == [
            (original['source_document_id'], -2000)]
        assert conn.execute('SELECT count(*) FROM statement_lines').fetchone()[0] == 1


@pytest.mark.parametrize('description, amount, balance', [
    ('REFUND ORIGINAL:AB-123 REF:EVENT1', '20.00', '120'),
    ('POS PURCHASE NORTH REF:AB-123', '-20.00', '80'),
    ('TRANSFER COUNTERPART:AB-123', '-20.00', '80'),
])
def test_changed_reference_is_not_a_reexport(client, empty_db, description, amount, balance):
    _require_statement(empty_db)
    def submit(raw):
        response = _upload(client, raw, closing_balance=balance, action='import')
        return _json(client.get(f'{ROOT}/{_id(response)}'))

    raw = _csv(('2026-06-10', description, amount, 'CAD', 'posted', 'sale'))
    original = submit(raw)
    assert original['status'] == 'confirmed'
    assert submit(raw + b'\n')['status'] == 'duplicate'
    changed = submit(raw.replace(b'AB-123', b'AB_123'))
    assert changed['status'] == 'needs_review' and changed['review_reasons'] == ['identity_conflict']
    assert not changed['staged_count'] and not changed['duplicate_count']
    with engine.read_conn(empty_db) as conn:
        assert [tuple(r) for r in conn.execute('SELECT raw_description,source_document_id FROM statement_lines')] == [
            (description, original['source_document_id'])]


def test_changed_csv_amount_under_the_same_id_is_not_a_second_posting(client, empty_db):
    _require_statement(empty_db)
    _id(_upload(client, SALE, closing_balance='80', action='import'))
    changed = _id(_upload(client, SALE.replace(b'-20.00', b'-21.00'), closing_balance='79', action='import'))
    blocked = _json(client.get(f'{ROOT}/{changed}'))
    assert blocked['status'] == 'needs_review' and blocked['review_reasons'] == ['identity_conflict']
    with engine.read_conn(empty_db) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transactions')] == [-2000]
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]


def test_csv_and_ofx_must_agree_when_both_supply_ids(client, empty_db):
    _id(_upload(client, SALE, closing_balance='80', action='import'))
    other = _id(_submit(client, OFX.replace(b'sale', b'other-sale'), action='import'))
    result = _json(client.get(f'{ROOT}/{other}'))
    assert result['status'] == 'needs_review' and result['review_reasons'] == ['identity_conflict']
    exact = _id(_submit(client, action='import'))
    assert _json(client.get(f'{ROOT}/{exact}'))['status'] == 'duplicate'
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT count(*) FROM statement_lines').fetchone()[0] == 1


@pytest.mark.parametrize('prior_status', [b'pending', b'posted'])
def test_blank_status_cannot_replace_pending_or_posted_evidence(app_env, prior_status):
    previous = _preview_csv(SALE.replace(b'posted', prior_status)).imported
    service.confirm_import(previous['id'], expected_revision=1)
    blank = _preview_csv(SALE.replace(b'posted', b'')).imported
    assert service.confirm_import(blank['id'], expected_revision=1)['status'] == 'needs_review'
    with engine.read_conn(app_env) as conn:
        assert [tuple(row) for row in conn.execute('SELECT is_pending,review_disposition FROM statement_lines')] == [
            (int(prior_status == b'pending'), 'active')]
        assert not conn.execute('SELECT 1 FROM structured_statement_row_supersessions').fetchone()


def test_repeated_csv_id_is_not_a_second_occurrence(client, empty_db):
    _require_statement(empty_db)
    row = ('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-10.00', 'CAD', 'posted', 'sale')
    distinct = _csv(row, (*row[:-1], 'other'))
    original = _id(_upload(client, distinct, closing_balance='80', action='import'))
    assert _json(client.get(f'{ROOT}/{original}'))['staged_count'] == 2
    reordered = _csv((*row[:-1], 'other'), row)
    duplicate = _id(_upload(client, reordered, closing_balance='80', action='import'))
    assert _json(client.get(f'{ROOT}/{duplicate}'))['status'] == 'duplicate'
    repeat = _id(_upload(client, _csv(row, row), closing_balance='80', action='import'))
    assert _json(client.get(f'{ROOT}/{repeat}'))['status'] == 'needs_review'
    with engine.read_conn(empty_db) as conn:
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-1000, -1000]


@pytest.mark.parametrize('automatic', [False, True])
def test_verified_csv_status_correction_preserves_original_and_books_once(client, empty_db, automatic):
    _require_statement(empty_db)

    def submit(raw):
        fields = {'action': 'import'} if automatic else {}
        attempt = _id(_upload(client, raw, closing_balance='80', **fields))
        if not automatic:
            preview = _json(client.get(f'{ROOT}/{attempt}'))
            if preview['evaluated_at'] is not None:
                return preview
            assert preview['status'] == 'preview_ready' and not preview['staged_count']
            assert client.post(f'/review/import/{attempt}/confirm',
                               data={'expected_revision': preview['revision']}).status_code == 303
        return _json(client.get(f'{ROOT}/{attempt}'))

    blank = SALE.replace(b'posted', b'')
    original = submit(blank)
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM transactions').fetchone()
    corrected = submit(SALE)
    assert corrected['status'] == 'confirmed' and corrected['staged_count'] == 1
    assert corrected['overlap_kind'] == 'supersession'
    assert _json(client.get(f"{ROOT}/{original['import_id']}")) == original
    assert client.get(f"/review/doc/{original['source_document_id']}/file").content == blank
    assert submit(blank) == original
    assert submit(SALE) == corrected
    assert submit(SALE + b'\n')['status'] == 'duplicate'
    with engine.read_conn(empty_db) as conn:
        assert _status(conn, original['source_document_id']) == 'archived'
        assert _status(conn, corrected['source_document_id']) == 'matched'
        assert [tuple(row) for row in conn.execute("""SELECT i.import_id, json_type(a.locator_json,'$.posted')
            FROM structured_statement_import_rows i JOIN statement_source_anchors a ON a.id=i.source_anchor_id
            ORDER BY i.id""")] == [(original['import_id'], 'false'), (corrected['import_id'], 'true')]
        assert [tuple(row) for row in conn.execute('SELECT source_document_id,amount_cents FROM transactions')] == [
            (corrected['source_document_id'], -2000)]
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == [-2000]
        assert [r[0] for r in conn.execute("SELECT source_document_id FROM statement_lines "
                                           "WHERE review_disposition='active'")] == [corrected['source_document_id']]


@pytest.mark.parametrize('changed_id', [False, True])
def test_status_correction_matches_all_rows_independent_of_export_order(client, empty_db, changed_id):
    _require_statement(empty_db)
    row = ('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-10.00', 'CAD')
    blank = _csv((*row, '', 'a'), (*row, '', 'b'))
    verified = _csv((*row, 'posted', 'b'), (*row, 'posted', 'c' if changed_id else 'a'))

    def submit(raw):
        upload = _id(_upload(client, raw, closing_balance='80', action='import'))
        return _json(client.get(f'{ROOT}/{upload}'))

    original = submit(blank)
    corrected = submit(verified)
    assert original['staged_count'] == 2
    assert corrected['status'] == ('needs_review' if changed_id else 'confirmed')
    assert corrected['staged_count'] == (0 if changed_id else 2)
    assert submit(verified) == corrected
    assert client.get(f"/review/doc/{original['source_document_id']}/file").content == blank
    with engine.read_conn(empty_db) as conn:
        prior = _status(conn, original['source_document_id'])
        assert (prior == 'archived') is (not changed_id)
        assert [r[0] for r in conn.execute('SELECT amount_cents FROM transaction_splits')] == (
            [] if changed_id else [-1000, -1000])


def test_changed_identifier_is_not_a_status_correction(client, empty_db):
    _require_statement(empty_db)
    blank = SALE.replace(b'posted', b'')
    previous = _id(_upload(client, blank, closing_balance='80', action='import'))
    changed = _id(_upload(client, SALE.replace(b'sale', b'other'), closing_balance='80', action='import'))
    assert _json(client.get(f'{ROOT}/{changed}'))['status'] == 'needs_review'
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM transactions').fetchone()
        assert [r[0] for r in conn.execute("SELECT import_id FROM structured_statement_import_rows")] == [previous]


@pytest.mark.parametrize('failure', ['closed', 'interrupted'])
def test_status_correction_never_retires_the_old_evidence_on_failure(app_env, monkeypatch, failure):
    previous = _preview_csv(SALE.replace(b'posted', b'')).imported
    service.confirm_import(previous['id'], expected_revision=1)
    corrected = _preview_csv(SALE).imported
    source = previous['source_document_id']
    with engine.read_conn(app_env) as conn:
        link = repo_statement_expectations.active_link_for_document(conn, source)
        assert link is not None
    if failure == 'closed':
        with engine.write_tx(app_env) as conn:
            repo_close.mark_closed(conn, '2026-06', reason='Generated closed month')
        error = repo_close.MonthLockedError
    else:
        def interrupt(conn, **kwargs):
            assert _status(conn, source) == 'archived'
            raise OSError('interrupted during replacement')

        monkeypatch.setattr(service, '_create_review', interrupt)
        error = OSError
    with pytest.raises(error):
        service.confirm_import(corrected['id'], expected_revision=1)
    with engine.read_conn(app_env) as conn:
        assert repo_statement_expectations.active_link_for_document(conn, source) == link
        assert repo_structured_imports.get_import(conn, corrected['id']) == corrected
        assert [tuple(row) for row in conn.execute('SELECT source_document_id,review_disposition FROM statement_lines')] == [
            (source, 'active')]
        assert not conn.execute('SELECT 1 FROM transactions WHERE source_document_id IN (?,?)',
                                (source, corrected['source_document_id'])).fetchone()
