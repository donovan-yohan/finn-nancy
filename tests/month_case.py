"""#76 generated CAD household. Nothing in this fixture computes a report."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import NamedTuple

import pytest
from PIL import Image, ImageDraw

from app.config import get_settings
from app.api import finance
from app.db import engine, repo_card_holders, repo_ledger, repo_period_policy
from app.db import repo_statement_expectations as expectations
from app.ingest.pipeline import process_document
from app.ingest.schemas import ReceiptLineItem
from app.ingest.storage import capture
from tests.test_structured_import_api import ROOT, _id, _upload
from tests.test_automatic_intake import detail, reader
from tests.test_banking_feed import banking
from tests.test_intake_links import bind_account, ingest, observation
from tests.test_receipt_posting import _capture, _receipt
from tests.test_statement_extract import _clean_statement, _make_pdf
from tests.test_structured_imports import _csv

DEC, JAN, FEB = '2025-12', '2026-01', '2026-02'
END = {DEC: '2025-12-31', JAN: '2026-01-31', FEB: '2026-02-28'}
ISSUED = {DEC: '2026-01-01', JAN: '2026-02-01', FEB: '2026-03-01'}
CLOSE = {
    DEC: {'A': 100_000, 'S': 50_000, 'C': 0},
    JAN: {'A': 271_500, 'S': 70_000, 'C': -42_000},
    FEB: {'A': 394_500, 'S': 70_200, 'C': 3_000},
}
ACCOUNT = {'A': 'generated-account', 'S': 'generated-savings', 'C': 'generated-credit'}
KIND = {'A': 'chequing', 'S': 'savings', 'C': 'credit'}
SUFFIX = {'A': '9011', 'S': '9022', 'C': '9033'}


class Line(NamedTuple):
    account: str
    date: str
    cents: int
    description: str


LINES = {
    'pay1': Line('A', '2026-01-02', 200_000, 'PAYROLL DEPOSIT GENERATED WORKS'),
    'repeat1': Line('A', '2026-01-05', -4_000, 'POS PURCHASE GENERATED MARKET REF:MARKET01'),
    'cardSplit': Line('C', '2026-01-08', -12_000, 'CARD PURCHASE GENERATED MARKET REF:MIXED120'),
    'saveOut': Line('A', '2026-01-12', -20_000, 'TRANSFER REF:SAVE0200'),
    'saveIn': Line('S', '2026-01-12', 20_000, 'TRANSFER REF:SAVE0200'),
    'repeat2': Line('A', '2026-01-05', -4_000, 'POS PURCHASE GENERATED MARKET REF:MARKET02'),
    'fee': Line('A', '2026-01-29', -500, 'BANK FEE'),
    'oneOff': Line('C', '2026-01-31', -30_000, 'CARD PURCHASE GENERATED OUTFITTERS REF:GEAR300'),
    'boundary': Line('A', '2026-02-01', -6_000, 'POS PURCHASE GENERATED BOOKS REF:BOOK0060'),
    'pay2': Line('A', '2026-02-02', 180_000, 'PAYROLL DEPOSIT GENERATED WORKS'),
    'paymentOut': Line('A', '2026-02-04', -42_000, 'CARD PAYMENT REF:BILL0420'),
    'paymentIn': Line('C', '2026-02-04', 42_000, 'CARD PAYMENT REF:BILL0420'),
    'installment': Line('A', '2026-02-10', -11_000, 'LOAN PAYMENT PRINCIPAL 100.00 INTEREST 10.00'),
    'refund': Line('C', '2026-02-12', 3_000, 'REFUND ORIGINAL:GEAR300'),
    'reimb': Line('A', '2026-02-18', 2_000, 'REIMBURSEMENT ORIGINAL:MIXED120'),
    'earned': Line('S', '2026-02-28', 200, 'INTEREST EARNED'),
}


def bank_row(symbol):
    line = LINES[symbol]
    kwargs = {'pending_transaction_id': 'jan-auth'} if symbol == 'boundary' else {}
    return observation(symbol, line.description, line.cents, ACCOUNT[line.account], line.date, **kwargs)


def _dollars(cents):
    return format(Decimal(cents) / 100, '.2f')


@dataclass
class Seed:
    banking: tuple
    accounts: dict[str, int]
    reader: object
    receipt: int
    card_txn: int
    split_ids: tuple[int, int]
    documents: dict[tuple[str, str], int] = field(default_factory=dict)
    originals: dict[int, bytes] = field(default_factory=dict)

    @property
    def db(self):
        return self.banking[0].db_path

    def feed(self, *symbols, cursor, pending_hold=False, remove_pending_hold=False):
        rows = [bank_row(key) for key in symbols]
        if pending_hold:
            rows.append(observation('jan-auth', LINES['boundary'].description, -6000,
                                    day='2026-01-31', pending=True))
        removed = [{'transaction_id': 'jan-auth'}] if remove_pending_hold else []
        result = ingest(self.banking, *rows, removed=removed, cursor=cursor)
        assert (result['status'], result['observations']) == ('synced', len(rows) + len(removed))

    def statement(self, month, account):
        prev = {JAN: DEC, FEB: JAN}[month]
        rows = [(line.date, line.description, _dollars(line.cents), 'CAD', 'posted', f'csv-{key}')
                for key, line in LINES.items() if line.account == account and line.date[:7] == month]
        raw = _csv(*rows)
        client = self.reader()
        client.follow_redirects = False
        try:
            receipt = _upload(client, raw=raw, action='import', account_id=str(self.accounts[account]),
                              period_start_on=month+'-01', period_end_on=END[month],
                              statement_issued_on=ISSUED[month], opening_balance=_dollars(CLOSE[prev][account]),
                              closing_balance=_dollars(CLOSE[month][account]))
            attempt = _id(receipt)
            response = client.get(f'{ROOT}/{attempt}')
            assert response.status_code == 200 and response.headers['X-FN-Caller']=='api'
            result = response.json()
        finally:
            client.close()
        assert (result['status'], result['staged_count']) == ('confirmed', len(rows))
        doc = result['source_document_id']
        self.documents[month, account] = doc
        self.originals[doc] = raw
        return attempt, doc

    def january_sources(self):
        self.feed('pay1', 'repeat1', 'repeat2', 'fee', 'saveOut', 'saveIn',
                  pending_hold=True, cursor='jan-bank')
        self.statement(JAN, 'C')

    def finish_january(self):
        self.statement(JAN, 'A')
        self.statement(JAN, 'S')
        self.feed('cardSplit', 'oneOff', cursor='jan-corroborated')

    def february_sources(self):
        self.feed('pay2', 'paymentOut', 'installment', 'refund', 'reimb', 'earned', cursor='feb-first')

    def payment_arrives(self):
        self.feed('paymentIn', cursor='feb-paired')
        self.statement(FEB, 'S')
        self.statement(FEB, 'C')

    def finish_february(self):
        self.feed('boundary', remove_pending_hold=True, cursor='feb-posted')
        self.statement(FEB, 'A')

    def complete(self):
        self.january_sources()
        self.finish_january()
        self.february_sources()
        self.payment_arrives()
        self.finish_february()
        return self

    def transaction_ids(self):
        """Resolve fixture handles even before the card's bank feed arrives."""
        with engine.read_conn(self.db) as conn:
            ids = dict(conn.execute('''SELECT s.provider_transaction_id,a.transaction_id
                FROM bank_subjects s JOIN v_bank_associations a ON a.subject_id=s.id'''))
            ids.setdefault('cardSplit', self.card_txn)
            if (JAN, 'C') in self.documents:
                [line] = conn.execute('''SELECT matched_transaction_id FROM statement_lines
                    WHERE source_document_id=? AND posted_on='2026-01-31' AND amount_cents=-30000''',
                    (self.documents[JAN, 'C'],))
                assert line[0] is not None
                ids.setdefault('oneOff', line[0])
            return ids


def _opening(seed, key, fake_llm):
    # The January opening is an actual independently approved prior statement,
    # not a computed balance, adjustment, or manufactured opening transaction.
    cents, suffix, kind = CLOSE[DEC][key], SUFFIX[key], KIND[key]
    raw = _make_pdf([
        'Synthetic Bank MONTHLY STATEMENT - page 1 of 1', f'{kind} account ending {suffix}',
        'Statement period 2025-12-01 to 2025-12-31. Issued 2026-01-01.',
        f'Opening balance CAD {_dollars(cents)}', 'No activity. 0 transactions.',
        f'Closing balance CAD {_dollars(cents)}',
    ])
    parsed = _clean_statement(suffix).model_copy(update={
        'account_hint': kind, 'statement_period': DEC, 'period_start_on': DEC + '-01',
        'period_end_on': END[DEC], 'statement_issued_on': ISSUED[DEC],
        'opening_balance_cents': cents, 'closing_balance_cents': cents,
        'declared_row_count': 0, 'zero_activity': True, 'rows': [],
    })
    doc = capture(raw=raw, original_name=f'{DEC}-{key}.pdf', channel='web')['source_document_id']
    assert process_document(seed.db, doc, fake_llm(parsed)) == {
        'status': 'staged', 'lines': 0, 'duplicates': 0, 'reconcile_job': None,
    }
    seed.documents[DEC, key] = doc
    seed.originals[doc] = raw


def _prior_receipt(db, client, fake_llm, make_jpeg):
    receipt = _receipt(merchant='Generated Market REF:MIXED120', purchased_on='2026-01-08',
                       total_cents=12_000, subtotal_cents=12_000, category_guess='', line_items=[
                           ReceiptLineItem(description='Groceries', amount_cents=8000),
                           ReceiptLineItem(description='Household', amount_cents=4000),
                       ])
    image = Image.open(BytesIO(make_jpeg(color=(255, 255, 255), size=(480, 240))))
    ImageDraw.Draw(image).multiline_text((15, 15), 'Generated Market REF:MIXED120\n2026-01-08\n'
        'Groceries 80.00\nHousehold 40.00\nCAD 120.00\nCard ending 0123', fill='black', spacing=8)
    buf = BytesIO()
    image.save(buf, format='JPEG')
    doc, result = _capture(db, fake_llm, buf.getvalue, receipt)
    assert result['status'] == 'inserted'
    txn = result['transaction_id']
    # Pre-existing household history only, as in test_split_approval_labels. No app
    # writer partitions a purchase. Neither portion receives a category by fiat.
    with engine.write_tx(db) as conn:
        repo_period_policy.guard_transaction_write(conn, txn)
        [split] = conn.execute('SELECT * FROM transaction_splits WHERE transaction_id=?', (txn,))
        assert split['amount_cents'] == -12_000
        changed = conn.execute('''UPDATE transaction_splits SET amount_cents=-8000
                                  WHERE transaction_id=? AND id=? AND amount_cents=-12000''', (txn, split['id']))
        assert changed.rowcount == 1
        second = repo_ledger.insert_split(conn, transaction_id=txn, category_id=split['category_id'],
                                          amount_cents=-4000, memo='Household')
        assert conn.execute('SELECT SUM(amount_cents) FROM transaction_splits WHERE transaction_id=?',
                            (txn,)).fetchone()[0] == -12_000
        categories = [conn.execute("INSERT INTO categories(name,kind) VALUES (?,'expense')", (item.description,)).lastrowid
                      for item in receipt.line_items]
    ids = (split['id'], second)
    for sid, category in zip(ids, categories, strict=True):
        prior = detail(client, {'id': txn})
        proposal = finance.propose_category(
            operation_key=f'generated:prior:{sid}', transaction_id=txn, split_id=sid,
            to_category_id=category, expected_state_digest=prior['state_digest'],
            rationale='Pre-existing allocation by item on the generated receipt', evidence_refs=[f'document:{doc}'])
        response = client.post(f"/actions/{proposal['id']}/approve", follow_redirects=False)
        assert response.status_code == 303, response.text
        assert finance.proposal_detail(proposal['id'])['status'] == 'approved'
    return doc, txn, ids, buf.getvalue()


@pytest.fixture
def seed(banking, reader, fake_llm, make_jpeg, monkeypatch, tmp_path):
    monkeypatch.setenv('TRIAGE_ENABLED', 'false')
    monkeypatch.setenv('HOME_CURRENCY', 'CAD')
    get_settings.cache_clear()
    db = banking[0].db_path
    assert Path(db) == get_settings().db_path == tmp_path / 'empty.sqlite'
    assert get_settings().data_dir == tmp_path / 'generated'
    accounts = {'A': banking[2], 'S': bind_account(banking, 'savings', ACCOUNT['S']),
                'C': bind_account(banking, 'credit', ACCOUNT['C'])}
    with engine.write_tx(db) as conn:
        for key, account in accounts.items():
            conn.execute('UPDATE accounts SET external_ref=? WHERE id=?',
                         (f'Synthetic Bank:{KIND[key]}:{SUFFIX[key]}', account))
            expectations.record_policy(conn, account_id=account, effective_from_month=DEC,
                configuration_state='configured', requirement_mode='required', cadence='monthly',
                actor='test:policy', reason='Generated required monthly statement')
        for month in (DEC, JAN, FEB):
            expectations.prepare_period(conn, month=month, actor='test:policy', reason='Generated months')
        [card] = repo_card_holders.card_accounts(conn)
        assert card['account_id'] == accounts['C']
        repo_card_holders.register(conn, account_key=card['account_key'], card_last4='0123', role='supplementary')
    client = reader()
    try:
        doc, txn, ids, raw = _prior_receipt(db, client, fake_llm, make_jpeg)
    finally:
        client.close()
    case = Seed(banking, accounts, reader, doc, txn, ids)
    case.originals[doc] = raw
    for key in accounts:
        _opening(case, key, fake_llm)
    return case
