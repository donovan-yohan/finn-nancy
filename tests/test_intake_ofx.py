"""Generated OFX/QFX statements through the keyed preview and import routes."""
import pytest

from app.db import engine
from tests.test_intake_identity import _require_statement
from tests.test_structured_import_adapters import OFX2
from tests.test_structured_import_api import PREVIEW, ROOT, _id, _json, _snapshot, client
from tests.test_structured_imports import _ofx


BANK_SOURCE = b'<BANKACCTFROM><BANKID>001<ACCTID>generated-1234<ACCTTYPE>CHECKING</BANKACCTFROM>'
BANK_TARGET = b'<BANKACCTTO><BANKID>002<ACCTID>private-target-9876<ACCTTYPE>SAVINGS</BANKACCTTO>'
BANK_TRANSFER = b'''OFXHEADER:100
DATA:OFXSGML
VERSION:102
SECURITY:NONE
ENCODING:USASCII
CHARSET:1252

<OFX><SIGNONMSGSRSV1><SONRS><DTSERVER>20260701120000
<FI><ORG>Synthetic Bank<FID>9001</FI></SONRS></SIGNONMSGSRSV1>
<BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>CAD
''' + BANK_SOURCE + b'''
<BANKTRANLIST><DTSTART>20260601000000<DTEND>20260630000000
<STMTTRN><TRNTYPE>XFER<DTPOSTED>20260610120000<TRNAMT>-20.00
<FITID>generated-transfer<NAME>TRANSFER REF:EXAMPLE
''' + BANK_TARGET + b'''
</STMTTRN></BANKTRANLIST>
<LEDGERBAL><BALAMT>80.00<DTASOF>20260630120000</LEDGERBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>'''
CARD_TRANSFER = (OFX2.replace(b'9999888877774242', b'generated-1234')
                 .replace(b'DEBIT', b'XFER')
                 .replace(b'<BALAMT>-42.10', b'<BALAMT>57.90')
                 .replace(b'<NAME>Synthetic Grocer</NAME><MEMO>weekly shop</MEMO>',
                          b'<NAME>TRANSFER REF:EXAMPLE</NAME>'
                          b'<CCACCTTO><ACCTID>private-target-9876</ACCTID></CCACCTTO>'))


def _submit(client, raw, action='import'):
    response = client.post(PREVIEW, data={'account_id': '7', 'adapter_kind': 'ofx', 'action': action,
                                          'opening_balance': '100'},
                           files={'file': ('generated.qfx', raw, 'application/x-ofx')})
    return _json(client.get(f'{ROOT}/{_id(response)}'))


def _confirm(client, preview):
    attempt = preview['import_id']
    response = client.post(f'/review/import/{attempt}/confirm', data={'expected_revision': preview['revision']})
    assert response.status_code == 303
    return _json(client.get(f'{ROOT}/{attempt}'))


@pytest.mark.parametrize('raw, adapter, action, amount', [
    (BANK_TRANSFER, 'ofx_sgml', 'import', -2000),
    (CARD_TRANSFER, 'ofx_xml', 'preview', -4210),
], ids=['bank-sgml', 'card-xml'])
def test_transfer_uses_only_the_statement_source_account(client, empty_db, raw, adapter, action, amount):
    detail = _submit(client, raw, action)
    assert detail['adapter_id'] == adapter and detail['review_reasons'] == []
    if action == 'preview':
        assert detail['status'] == 'preview_ready' and detail['staged_count'] == 0
        detail = _confirm(client, detail)
    assert detail['status'] == 'confirmed' and detail['staged_count'] == 1
    with engine.read_conn(empty_db) as conn:
        line, = conn.execute('SELECT id, account_id, amount_cents FROM statement_lines')
        assert tuple(line) == (detail['rows'][0]['statement_line_id'], 7, amount)
        assert conn.execute('SELECT account_last4 FROM structured_statement_imports').fetchone()[0] == '1234'
    before = _snapshot(empty_db)
    assert _submit(client, raw) == detail and _snapshot(empty_db) == before


def test_matching_destination_cannot_override_a_different_source(client, empty_db):
    raw = BANK_TRANSFER.replace(b'generated-1234', b'generated-5678').replace(b'9876', b'1234')
    preview = _submit(client, raw)
    assert preview['review_reasons'] == ['account_identity_mismatch']
    assert _confirm(client, preview)['staged_count'] == 0
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM structured_provider_account_bindings').fetchone()


@pytest.mark.parametrize('raw, reason', [
    (BANK_TRANSFER.replace(BANK_SOURCE, b'').replace(b'9876', b'1234'), 'ofx_account_missing'),
    (BANK_TRANSFER.replace(BANK_SOURCE, BANK_SOURCE * 2), 'ofx_account_invalid'),
    (BANK_TRANSFER.replace(b'<ACCTTYPE>CHECKING', b'<ACCTID>other-1234'), 'ofx_account_invalid'),
    (BANK_TRANSFER.replace(BANK_SOURCE, BANK_SOURCE + b'<ACCTID>other-1234'), 'ofx_account_invalid'),
    (BANK_TRANSFER.replace(BANK_SOURCE, BANK_SOURCE + b'<CCACCTFROM><ACCTID>other-1234</CCACCTFROM>'),
     'ofx_account_invalid'),
    (BANK_TRANSFER.replace(b'<CURDEF>CAD', b'<CURDEF>CAD<CURDEF>USD'), 'ofx_account_invalid'),
    (BANK_TRANSFER.replace(b'</STMTTRNRS>', b'</STMTTRNRS><STMTTRNRS><STMTRS>' + BANK_SOURCE
                           + b'</STMTRS></STMTTRNRS>'), 'ofx_account_aggregate_count'),
], ids=['destination-only', 'two-sources', 'two-source-ids', 'stray-id', 'mixed-sources',
        'two-currencies', 'two-statements'])
def test_missing_or_ambiguous_statement_source_never_stages(client, empty_db, raw, reason):
    detail = _submit(client, raw)
    assert detail['status'] == 'needs_review' and detail['review_reasons'] == [reason]
    assert not detail['can_confirm'] and not detail['rows']
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM structured_provider_account_bindings').fetchone()
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


@pytest.mark.parametrize('earlier', [False, True], ids=['same-file', 'earlier-import'])
@pytest.mark.parametrize('correction', [b'REPLACE', b'DELETE'])
def test_correction_holds_the_whole_statement_before_posting(client, empty_db, earlier, correction):
    _require_statement(empty_db)
    original = ('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-20.00', 'private-sale')
    revision = ('2026-06-10', 'POS PURCHASE GENERATED SHOP', '-19.00', 'private-revision')
    if earlier:
        first = _submit(client, _ofx(original, account_token='generated-1234'))
        assert first['status'] == 'confirmed'
        expected = [(first['source_document_id'], -2000)]
        raw = _ofx(revision, account_token='generated-1234').replace(b'80.00', b'81.00')
        raw = raw.replace(b'20260701', b'20260801').replace(b'202606', b'202607')
    else:
        expected = []
        raw = _ofx(original, revision, account_token='generated-1234').replace(b'80.00', b'61.00')
    raw = raw.replace(b'<STMTTRN>', b'<STMTTRN><TRNTYPE>POS</TRNTYPE>').replace(
        b'private-revision</FITID>', b'private-revision</FITID><CORRECTFITID>private-sale</CORRECTFITID>'
        b'<CORRECTACTION>' + correction + b'</CORRECTACTION>')

    def check_ledger():
        with engine.read_conn(empty_db) as conn:
            posted = conn.execute('SELECT source_document_id, amount_cents FROM transactions')
            assert [tuple(row) for row in posted] == expected
            lines = conn.execute('SELECT source_document_id, amount_cents FROM statement_lines')
            assert [tuple(row) for row in lines] == expected
            assert [row[0] for row in conn.execute('SELECT amount_cents FROM transaction_splits')] == (
                [-2000] if earlier else [])

    check_ledger()
    preview = _submit(client, raw)
    check_ledger()
    assert preview['status'] == 'needs_review' and preview['review_reasons'] == ['ofx_correction']
    assert preview['evaluated_at'] is None and len(preview['rows']) == (1 if earlier else 2)
    assert all(row['statement_line_id'] is None for row in preview['rows'])
    held = _confirm(client, preview)
    assert held['status'] == 'needs_review' and held['evaluated_at'] and held['staged_count'] == 0
    assert held['statement_review_id'] is None and 'ofx_correction' in held['review_reasons']
    before = _snapshot(empty_db)
    assert _submit(client, raw) == _confirm(client, preview) == held
    assert _snapshot(empty_db) == before
    check_ledger()


@pytest.mark.parametrize('marker', [
    b'<CORRECTFITID>private-sale', b'<CORRECTACTION>DELETE',
    b'<CORRECTFITID>private-sale<CORRECTACTION>REPLACE',
    b'<CORRECTACTION>REPLACE<CORRECTACTION>DELETE', b'<CORRECTACTION></CORRECTACTION>',
], ids=['id-only', 'action-only', 'replace', 'conflicting-actions', 'empty-action'])
def test_even_incomplete_sgml_corrections_require_inspection(client, empty_db, marker):
    raw = BANK_TRANSFER.replace(b'<NAME>', marker + b'<NAME>')
    preview = _submit(client, raw, 'preview')
    assert preview['status'] == 'needs_review' and preview['review_reasons'] == ['ofx_correction']
    assert _confirm(client, preview)['staged_count'] == 0
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()


@pytest.mark.parametrize('source', [BANK_TRANSFER, CARD_TRANSFER], ids=['sgml', 'xml'])
def test_empty_correction_id_cannot_be_absorbed_into_fitid(client, empty_db, source):
    raw = source.replace(b'<NAME>', b'<CORRECTFITID/><NAME>')
    detail = _submit(client, raw)
    assert detail['status'] == 'needs_review' and detail['staged_count'] == 0
    assert detail['review_reasons'] == ['ofx_correction'] and len(detail['rows']) == 1
    with engine.read_conn(empty_db) as conn:
        assert not conn.execute('SELECT 1 FROM statement_lines').fetchone()
