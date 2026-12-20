"""Posted evidence through real staging and fresh keyed reads, no agent or worker."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import engine, migrate
from app.ingest.structured.service import confirm_import
from app.web.app import create_app
from tests.test_banking_feed import banking, row
from tests.test_review_api import keyed
from tests.test_structured_imports import _csv, _preview_csv


@pytest.fixture
def reader(household_db, tmp_path, monkeypatch):
    key = str(uuid4())
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    monkeypatch.setenv('DB_PATH', household_db)
    monkeypatch.setenv('DATA_DIR', str(tmp_path / 'generated'))
    monkeypatch.setenv('API_TOKEN', key)
    monkeypatch.setenv('STRICT_LOCAL_MODE', 'true')
    monkeypatch.setenv('PLAID_ENABLED', 'false')
    get_settings.cache_clear()
    try:
        yield lambda: TestClient(create_app(), headers={'Authorization': f'Bearer {key}'})
    finally:
        get_settings.cache_clear()


def transactions(client, account):
    result = client.get('/api/finance/transactions', params={
        'account_id': account, 'date_from': '2026-06-01', 'date_to': '2026-06-30'})
    assert result.status_code == 200 and result.headers['X-FN-Caller'] == 'api'
    return result.json()['rows']


def detail(client, entry):
    result = client.get(f"/api/finance/transactions/{entry['id']}")
    assert result.status_code == 200 and result.headers['Cache-Control'] == 'no-store'
    return result.json()


def test_one_posted_source_counts_now_and_survives_replay(banking, reader):
    service, connection, account, pages, calls = banking
    sale = row(transaction_code='purchase')
    pages[0]['added'] = [sale]
    service.sync(connection)
    with engine.read_conn(service.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM transactions').fetchone()[0] == 1
    client = reader()
    [entry] = transactions(client, account)
    posted = detail(client, entry)
    assert (posted['amount_cents'], posted['flow_kind'], posted['posted_on']) == (-1234, 'purchase', '2026-06-12')
    assert [s['amount_cents'] for s in posted['splits']] == [-1234]
    assert len(posted['evidence']['bank_source_state']) == 1
    assert posted['flow_resolution']['report_eligible'] == 1
    assert migrate.init_db(service.db_path) == []
    pages.append({'added': [sale, {**sale, 'transaction_id': 'other-sale'}], 'modified': [],
                  'removed': [], 'has_more': False, 'next_cursor': 'second'})
    service.sync(connection)
    fresh = reader()
    entries = transactions(fresh, account)
    assert [t['amount_cents'] for t in entries] == [-1234, -1234]
    assert detail(fresh, entry)['splits'] == posted['splits']
    assert not any(r['needs_review'] for r in service.feed())
    assert calls == ['/transactions/sync', '/transactions/sync']


def test_unknown_flow_foreign_pending_and_wrong_sign_do_not_hold_payroll(banking, reader):
    service, connection, account, pages, _ = banking
    pages[0]['added'] = [row(), row(transaction_id='pay', amount=-300, name='PAYROLL DEPOSIT EXAMPLE'),
                         row(transaction_id='pending', transaction_code='purchase', pending=True),
                         row(transaction_id='foreign', transaction_code='purchase', iso_currency_code='USD'),
                         row(transaction_id='bad-sign', transaction_code='purchase', amount=-8)]
    service.sync(connection)
    [posted] = transactions(reader(), account)
    assert (posted['flow_kind'], posted['amount_cents']) == ('income', 30000)
    assert len(service.feed()) == 5


def test_statement_only_reconciles_on_intake_not_on_read(app_env, keyed):
    staged = _preview_csv(_csv(('2026-06-10', 'POS PURCHASE CORNER SHOP', '-20.00', 'CAD', 'posted', 'sale')))
    source = staged.imported['source_document_id']
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM transactions WHERE source_document_id=?', (source,)).fetchone()
    confirmed = confirm_import(staged.imported['id'], expected_revision=staged.imported['revision'],
                               actor='test:structured')
    assert confirmed['status'] == 'confirmed'
    with engine.read_conn(app_env) as conn:
        line = conn.execute('SELECT * FROM statement_lines WHERE source_document_id=?', (source,)).fetchone()
        assert line['matched_transaction_id'] is not None
    [entry] = [t for t in transactions(keyed, 3) if t['id'] == line['matched_transaction_id']]
    posted = detail(keyed, entry)
    assert (posted['flow_kind'], posted['amount_cents'], posted['source_document_id']) == ('purchase', -2000, source)
    assert [s['amount_cents'] for s in posted['splits']] == [-2000]
    assert posted['recon_status'] == 'cleared'


def test_ofx_native_sale_without_descriptive_label_is_counted(app_env, keyed):
    imported = _ofx_attempt(b'')
    confirm_import(imported['id'], expected_revision=imported['revision'])
    with engine.read_conn(app_env) as conn:
        assert conn.execute('SELECT count(*) FROM transactions WHERE source_document_id=?',
                            (imported['source_document_id'],)).fetchone()[0] == 1
    assert any(t['flow_kind']=='purchase' and t['amount_cents']==-2000 for t in transactions(keyed,3))


@pytest.mark.parametrize('status', ['','pending'])
def test_missing_or_pending_csv_status_does_not_establish_posting(app_env, status):
    imported = _preview_csv(_csv(('2026-06-10','POS PURCHASE CORNER SHOP','-20.00','CAD',status,'sale'))).imported
    assert imported['status'] == 'preview_ready'
    confirm_import(imported['id'], expected_revision=imported['revision'])
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM transactions WHERE source_document_id=?',
                                (imported['source_document_id'],)).fetchone()


def _ofx_attempt(extra, memo=b''):
    from app.ingest.structured.service import preview_import
    from tests.test_structured_imports import _metadata, _ofx
    raw = _ofx(('2026-06-10','Station','-20.00','generated-sale')).replace(
        b'<STMTTRN>', b'<STMTTRN><TRNTYPE>POS</TRNTYPE>'+extra).replace(
        b'</STMTTRN>',memo+b'</STMTTRN>')
    return preview_import(raw=raw, original_name='statement.qfx', declared_mime='application/x-ofx',
                          account_id=3, adapter_kind='ofx', metadata=_metadata()).imported


@pytest.mark.parametrize('extra', [b'<TRNTYPE>CREDIT</TRNTYPE>',b'<TRNAMT>40.00</TRNAMT>',
                                   b'<FITID>another-id</FITID>',b'<DTPOSTED>20260615120000</DTPOSTED>'])
def test_competing_fields_do_not_identify_a_posting(app_env, extra):
    imported = _ofx_attempt(extra)
    assert imported['status']=='needs_review'
    with engine.read_conn(app_env) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines WHERE source_document_id=?',
                                (imported['source_document_id'],)).fetchone()


def test_ofx_memo_remains_evidence_but_cannot_set_type_or_reference(app_env):
    imported = _ofx_attempt(b'', b'<MEMO>North REF:UNRELATED</MEMO>')
    confirm_import(imported['id'], expected_revision=imported['revision'])
    with engine.read_conn(app_env) as conn:
        row = conn.execute('SELECT matched_transaction_id,raw_description FROM statement_lines '
                           'WHERE source_document_id=?',(imported['source_document_id'],)).fetchone()
        assert row['raw_description']=='Station — North REF:UNRELATED'
        assert row['matched_transaction_id']
        assert tuple(conn.execute('SELECT state,reference_hash FROM intake_events').fetchone()) == ('posted','')


@pytest.mark.parametrize('explicit', [True,False])
def test_extractor_default_is_not_a_posted_status(app_env, explicit):
    from app.ingest.pipeline import process_document
    from app.ingest.schemas import ExtractedStatement
    from app.ingest.storage import capture
    from tests.test_statement_extract import _make_pdf, _clean_statement, _RecordingLLM, _STATEMENT_MARKER_LINES
    with engine.write_tx(app_env) as conn:
        conn.execute("UPDATE accounts SET external_ref='Synthetic Bank:chequing:9003' WHERE id=1")
    cap = capture(raw=_make_pdf(_STATEMENT_MARKER_LINES), original_name='statement.pdf', channel='web')
    document = _clean_statement()
    document.rows[0].description = 'POS PURCHASE NORTH'
    if explicit:
        document.rows[0].is_pending = False
    result = process_document(app_env, cap['source_document_id'], _RecordingLLM({ExtractedStatement:document}))
    assert result['lines']==2
    with engine.read_conn(app_env) as conn:
        [first,second] = conn.execute('SELECT * FROM statement_lines WHERE source_document_id=? ORDER BY posted_on',
                                      (cap['source_document_id'],))
        assert bool(first['matched_transaction_id']) is explicit
        assert not second['matched_transaction_id']
        if not explicit:
            assert {r[0] for r in conn.execute('SELECT reason FROM intake_events')} == {'unverified_status'}
