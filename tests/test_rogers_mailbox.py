"""Generated IMAP and mounted app tests. No upstream mailbox or DNS is used."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import socketserver
import ssl
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from types import SimpleNamespace

import dkim
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from app.banking.client import BankingError
from app.banking import rogers_imap, rogers_mailbox as mailbox
from app.banking.rogers_message import MAX_MESSAGE_BYTES, AlertFormat, MessageRetry, parse_message
from app.config import Settings, get_settings
from app.db import engine, repo_rogers_alerts as repo

SENDER = 'alerts@example.invalid'
OTHER_DOMAIN = 'card.example.invalid'
OTHER_SENDER = 'purchases@' + OTHER_DOMAIN
ROGERS_DOMAIN = 'rogersbank.com'
ROGERS_SENDER = 'generated-alert@' + ROGERS_DOMAIN
RECIPIENT = 'original@example.invalid'
SUBJECT = 'Example purchase authorization'
ORIGIN = 'http://finance.example.invalid'
PATTERN = (r'Approved on (?P<authorized_on>[0-9-]{10})\nCard ending (?P<card_last4>[0-9]{4})'
           r'\nAmount: (?P<currency>[A-Z]{3}) (?P<amount>[0-9]+\.[0-9]{2})\nMerchant: (?P<merchant>[^\n]+)')
CONSENT = 'forwarded-email-alerts-v1'
PLAINTEXT_FORMAT = {'sender': SENDER, 'recipient': RECIPIENT, 'subject': SUBJECT,
                    'signing_domain': 'example.invalid', 'body_pattern': PATTERN}
ROGERS_HTML_FORMAT = {'profile': 'rogers_html_purchase_v1', 'sender': ROGERS_SENDER,
                      'recipient': RECIPIENT, 'signing_domain': ROGERS_DOMAIN, 'subject': SUBJECT}


@pytest.fixture
def generated_mail(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def lookup(name, **kwargs):
        assert name.rstrip(b'.') in {
            f'fixture._domainkey.{domain}'.encode() for domain in ('example.invalid', ROGERS_DOMAIN, OTHER_DOMAIN)
        }
        return b'v=DKIM1; k=rsa; p=' + base64.b64encode(public)

    def signed(*, id='first', last4='0123', amount='7.65', sender=SENDER, recipient=RECIPIENT, html=False,
               template_html=None, sent_at='Sun, 05 Apr 2026 14:00:00 +0000'):
        msg = EmailMessage(policy=SMTP)
        msg['From'] = sender
        msg['To'] = recipient
        msg['Subject'] = SUBJECT
        msg['Message-ID'] = f'<{id}@example.invalid>'
        msg['Date'] = sent_at
        headers = [b'from', b'to', b'subject', b'date', b'content-type', b'content-transfer-encoding', b'mime-version']
        if template_html is not None:
            msg.set_content(template_html, subtype='html')
        elif html:
            msg.set_content(f'<html><body><p>${amount} on April 5, 2026 on your credit card ending '
                            f'{last4}. Details: Example Store.</p></body></html>', subtype='html')
        else:
            headers.append(b'message-id')
            msg.set_content(f'Approved on 2026-04-05\nCard ending {last4}\nAmount: CAD {amount}\nMerchant: Example Store')
        raw = msg.as_bytes()
        domain = ROGERS_DOMAIN if html else (OTHER_DOMAIN if sender == OTHER_SENDER else 'example.invalid')
        return dkim.sign(raw, b'fixture', domain.encode(), private,
                         include_headers=headers) + raw

    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).add_extension(
                x509.SubjectAlternativeName([x509.DNSName('localhost')]), critical=False).sign(key, hashes.SHA256()))
    certfile, keyfile = tmp_path / 'test-cert.pem', tmp_path / 'test-key.pem'
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(private)
    return signed, lookup, certfile, keyfile


@dataclass
class Messages:
    items: dict
    validity: int = 41
    calls: list[bytes] = field(default_factory=list)
    logins: list[bytes] = field(default_factory=list)
    search_ranges: list[tuple[int, int]] = field(default_factory=list)
    extra_metadata: bytes = b''


@pytest.fixture
def wire(monkeypatch, generated_mail):
    signed, lookup, certfile, keyfile = generated_mail
    first = signed()
    messages = Messages({1: first, 2: first, 3: signed(id='second', last4='4567'),
                         4: first.replace(b'Example Store', b'Tampered Store'),
                         5: signed(id='foreign', recipient='other@example.invalid')})
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certfile, keyfile)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

        def get_request(self):
            sock, addr = super().get_request()
            sock.settimeout(3)
            return tls.wrap_socket(sock, server_side=True), addr

    class Handler(socketserver.StreamRequestHandler):
        def emit(self, payload):
            self.wfile.write(payload)

        def handle(self):
            self.emit(b'* OK test mailbox\r\n')
            while raw := self.rfile.readline(1024):
                tag, _, body = raw.strip().partition(b' ')
                command, _, rest = body.partition(b' ')
                messages.calls.append(command + (b' ' + rest.split(maxsplit=1)[0] if command == b'UID' else b''))
                if command == b'CAPABILITY':
                    self.emit(b'* CAPABILITY IMAP4rev1\r\n')
                elif command == b'LOGIN':
                    messages.logins.append(rest)
                elif command == b'EXAMINE':
                    assert rest == b'INBOX'
                    self.emit(f'* {len(messages.items)} EXISTS\r\n* OK [UIDVALIDITY {messages.validity}] epoch\r\n'
                              f'* OK [UIDNEXT {max(messages.items, default=0) + 1}] next\r\n'.encode())
                    self.emit(messages.extra_metadata)
                elif command == b'UID' and rest.startswith(b'SEARCH UID '):
                    _, _, interval, field, sender = rest.split()
                    assert field == b'FROM' and sender in {
                        f'"{address}"'.encode() for address in (SENDER, ROGERS_SENDER, OTHER_SENDER)
                    }
                    low, high = map(int, interval.split(b':'))
                    messages.search_ranges.append((low, high))
                    uids = b' '.join(str(uid).encode() for uid in sorted(messages.items) if low <= uid <= high)
                    self.emit(b'* SEARCH' + (b' ' + uids if uids else b'') + b'\r\n')
                elif command == b'UID' and rest.startswith(b'FETCH '):
                    _, requested, spec = rest.split(maxsplit=2)
                    assert spec == f'(UID BODY.PEEK[]<0.{MAX_MESSAGE_BYTES + 1}>)'.encode()
                    data = messages.items[int(requested)][:MAX_MESSAGE_BYTES + 1]
                    self.emit(f'* 1 FETCH (BODY[]<0> {{{len(data)}}}\r\n'.encode() + data + b' UID ' + requested + b')\r\n')
                else:
                    self.emit(tag + b' BAD unexpected command\r\n')
                    continue
                self.emit(tag + b' OK complete\r\n')

    client = ssl.create_default_context(cafile=str(certfile))
    monkeypatch.setattr(rogers_imap, 'create_default_context', lambda: client)
    with Server(('127.0.0.1', 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield server.server_address[1], messages, functools.partial(parse_message, dns_lookup=lookup), signed
        finally:
            server.shutdown()
            runner.join(timeout=5)


def configure(tmp_path, empty_db, port, *, consent_version=CONSENT, **overrides):
    with engine.write_tx(empty_db) as conn:
        account = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES('Example card','credit','CAD')").lastrowid
    intake = {'transport': 'imap', 'kind': 'card_purchase', 'host': 'localhost', 'port': port,
              'username': 'bank-alerts@example.invalid', 'password': 'generated mailbox password',
              'format': PLAINTEXT_FORMAT, 'card_accounts': {'0123': account}} | overrides
    path = tmp_path.resolve() / 'mailbox.json'
    path.write_text(json.dumps({'consent_version': consent_version, 'intakes': [intake]}))
    path.chmod(0o600)
    return account, path


def app_settings(empty_db, path, *, email_alerts_enabled=True, strict_local_mode=False,
                 read_only=False, _env_file=None):
    return Settings(_env_file=_env_file, db_path=Path(empty_db), email_alerts_enabled=email_alerts_enabled,
                    email_alerts_config_file=path, strict_local_mode=strict_local_mode, read_only=read_only)


def add_intake(path, override):
    data = json.loads(path.read_text())
    first, = data['intakes']
    data['intakes'].append(first | override(first))
    path.write_text(json.dumps(data))


def plaintext_legacy_file(path):
    intake, = json.loads(path.read_text())['intakes']
    del intake['transport'], intake['kind']
    legacy = path.with_name('retired-mailbox.json')
    legacy.write_text(json.dumps({'consent_version': 'rogers-forwarded-alerts-v1', **intake}))
    legacy.chmod(0o600)
    return legacy


def source_key(path):
    return mailbox.EmailAlertsConfig.model_validate_json(path.read_text()).intakes[0].source_key


def await_check(box):
    deadline = time.monotonic() + 8
    while box.outcome is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert box.outcome == 'checked'


@pytest.mark.parametrize('retired_flag', ['true', 'not-a-boolean'])
def test_retired_mailbox_environment_does_not_start_polling_or_break_startup(
        monkeypatch, tmp_path, empty_db, retired_flag):
    from app.web import app as web_module

    _, generic = configure(tmp_path, empty_db, 993)
    path = plaintext_legacy_file(generic)
    for name, value in {'DB_PATH': empty_db, 'DATA_DIR': str(tmp_path),
                        'ROGERS_ALERTS_ENABLED': retired_flag, 'ROGERS_ALERTS_CONFIG_FILE': str(path),
                        'STRICT_LOCAL_MODE': 'false'}.items():
        monkeypatch.setenv(name, value)
    for name in ('EMAIL_ALERTS_ENABLED', 'EMAIL_ALERTS_CONFIG_FILE'):
        monkeypatch.delenv(name, raising=False)
    started = []

    async def record_start(stop, box):
        started.append(box)

    async def no_warm():
        return False

    monkeypatch.setattr(web_module, 'run_mailbox', record_start)
    monkeypatch.setattr(web_module, 'warm', no_warm)
    monkeypatch.setattr(mailbox, 'private_read', lambda _: pytest.fail('retired config was read'))
    get_settings.cache_clear()
    try:
        app = web_module.create_app()
        with TestClient(app, base_url=ORIGIN) as client:
            assert client.get('/healthz').status_code == 200
            assert client.get('/bank-feed').status_code == 200
        assert not started
        box = mailbox.RogersMailbox(connect=lambda *a, **k: pytest.fail('retired mailbox dispatched'))
        box.poll_safely()
        assert box.outcome == 'mailbox_disabled'
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize('html', [False, True], ids=['plaintext', 'rogers-html'])
def test_tls_mailbox_to_normal_feed_and_review(monkeypatch, tmp_path, empty_db, wire, html):
    from app.web import app as web_module

    port, messages, parse, signed = wire
    account, path = configure(tmp_path, empty_db, port, format=ROGERS_HTML_FORMAT if html else PLAINTEXT_FORMAT)
    if html:
        first = signed(sender=ROGERS_SENDER, html=True)
        messages.items = {1: first, 2: first, 3: signed(sender=ROGERS_SENDER, html=True, last4='4567'),
                          4: first.replace(b'Example Store', b'Tampered Store'),
                          5: signed(sender=ROGERS_SENDER, html=True, recipient='other@example.invalid')}
    for name, value in {'DB_PATH': empty_db, 'DATA_DIR': str(tmp_path), 'EMAIL_ALERTS_ENABLED': 'true',
                        'EMAIL_ALERTS_CONFIG_FILE': str(path), 'STRICT_LOCAL_MODE': 'false',
                        'PLAID_ORIGIN': ORIGIN}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    async def no_warm():
        return False

    monkeypatch.setattr(web_module, 'warm', no_warm)
    try:
        app = web_module.create_app()
        box = app.state.rogers_mailbox
        box.parse = parse
        with TestClient(app, base_url=ORIGIN) as client:
            await_check(box)
            view = client.get('/bank-feed')
            assert view.status_code == 200 and view.headers['cache-control'] == 'no-store'
            assert view.text.count('Example Store') == 2
            assert 'Email alerts' in view.text and 'Not booked' in view.text and 'Intake rejections: 2' in view.text
            assert 'generated mailbox password' not in view.text and (ROGERS_SENDER if html else SENDER) not in view.text
            state = box.page()
            mapped = next(row for row in state['rows'] if row['card_last4'] == '0123')
            unbound = next(row for row in state['rows'] if row['card_last4'] == '4567')
            action = {'expected_review_id': 0, 'action': 'confirm', 'account_id': account, 'reason': 'Verified card'}
            url = '/connections/data/rogers-alert/'
            assert client.post(url + str(mapped['id']), json=action).status_code == 403
            csrf = client.get('/connections/data/overview').json()['csrf']
            headers = {'Origin': ORIGIN, 'X-Banking-CSRF': csrf}
            assert client.post(url + str(unbound['id']), headers=headers, json=action).status_code == 409
            assert client.post(url + str(mapped['id']), headers=headers, json=action).json()['status'] == 'confirm'
            assert 'Account confirmed' in client.get('/bank-feed').text
            with engine.read_conn(empty_db) as conn:
                assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0
                assert conn.execute('SELECT COUNT(*) FROM bank_observations').fetchone()[0] == 0
    finally:
        get_settings.cache_clear()
    assert messages.calls.count(b'UID FETCH') == 5
    assert set(messages.calls) == {b'CAPABILITY', b'LOGIN', b'EXAMINE', b'UID SEARCH', b'UID FETCH'}


def _custom_html_format(**changes):
    return {
        'profile': 'html_purchase_template_v1', 'template_revision': 1,
        'sender': SENDER, 'recipient': RECIPIENT, 'signing_domain': 'example.invalid', 'subject': SUBJECT,
        'body_template': 'Purchased {authorized_on}\nCard suffix {card_last4}\nCurrency {currency}\n'
                         'Charged {amount}\nMerchant {merchant}',
    } | changes


def test_configurable_html_layouts_reach_bank_feed_from_private_config(monkeypatch, tmp_path, empty_db, wire):
    from app.web import app as web_module

    port, messages, parse, signed = wire
    docs = (Path(__file__).resolve().parents[1] / 'docs/EMAIL_ALERTS.md').read_text(encoding='utf-8')
    example = docs.split('## Configure an HTML purchase template\n', 1)[1].split('```json\n', 1)[1].split('```', 1)[0]
    first, path = configure(tmp_path, empty_db, port, format=json.loads(example))
    with engine.write_tx(empty_db) as conn:
        conn.execute('UPDATE accounts SET currency=? WHERE id=?', ('USD', first))
        second = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES('Example card','credit','EUR')").lastrowid
    other = 'peer@example.invalid'
    add_intake(path, lambda _: {
        'format': _custom_html_format(sender=OTHER_SENDER, signing_domain=OTHER_DOMAIN, recipient=other,
                                     body_template='Store: {merchant}\nCost: {amount}\nISO: {currency}\n'
                                                   'Date: {authorized_on}\nEnding {card_last4}'),
        'card_accounts': {'0123': second},
    })
    alpha = ('<html><body><p>Purchased 2026-04-03</p><p>Card suffix 0123</p><p>Currency USD</p>'
             '<p>Charged 7.65</p><p>Merchant Alpha Store</p></body></html>')
    bravo = ('<html><body><div>Store: Bravo Store<br>Cost: 8.30<br>ISO: EUR<br>'
             'Date: 2026-04-04<br>Ending 0123</div></body></html>')
    messages.items = {
        1: signed(template_html=alpha),
        2: signed(template_html=alpha, id='forwarded-again'),
        3: signed(template_html=alpha, sent_at='Sun, 05 Apr 2026 14:01:00 +0000'),
        4: signed(sender=OTHER_SENDER, recipient=other, template_html=bravo),
        5: signed(template_html=alpha).replace(b'Alpha Store', b'Wrong Store'),
        6: signed(template_html=alpha.replace('</body>', '<p>Charged 99.00</p></body>')),
    }
    for name, value in {'DB_PATH': empty_db, 'DATA_DIR': str(tmp_path), 'EMAIL_ALERTS_ENABLED': 'true',
                        'EMAIL_ALERTS_CONFIG_FILE': str(path), 'STRICT_LOCAL_MODE': 'false',
                        'PLAID_ORIGIN': ORIGIN}.items():
        monkeypatch.setenv(name, value)

    async def no_warm():
        return False

    monkeypatch.setattr(web_module, 'warm', no_warm)
    get_settings.cache_clear()
    try:
        app = web_module.create_app()
        box = app.state.rogers_mailbox
        box.parse = parse
        with TestClient(app, base_url=ORIGIN) as client:
            await_check(box)
            page = client.get('/bank-feed').text
            assert page.count('Alpha Store') == 2 and page.count('Bravo Store') == 1
            assert 'Not booked' in page and 'Wrong Store' not in page
            rows = box.page()['rows']
            assert sorted((row['merchant'], row['authorized_on'], row['currency'], row['amount_cents'],
                           row['suggested_account_id']) for row in rows) == [
                ('Alpha Store', '2026-04-03', 'USD', -765, first),
                ('Alpha Store', '2026-04-03', 'USD', -765, first),
                ('Bravo Store', '2026-04-04', 'EUR', -830, second),
            ]
            selected = next(row for row in rows if row['merchant'] == 'Bravo Store')
            csrf = client.get('/connections/data/overview').json()['csrf']
            route = '/connections/data/rogers-alert/' + str(selected['id'])
            headers = {'Origin': ORIGIN, 'X-Banking-CSRF': csrf}
            action = {'expected_review_id': 0, 'action': 'confirm', 'account_id': first, 'reason': 'Fixture review'}
            assert client.post(route, headers=headers, json=action).status_code == 409
            assert client.post(route, headers=headers, json=action | {'account_id': second}).json()['status'] == 'confirm'
            assert 'Account confirmed' in client.get('/bank-feed').text
    finally:
        get_settings.cache_clear()
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM transaction_splits').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM bank_observations').fetchone()[0] == 0


def test_configurable_html_rescan_separates_cursor_and_evidence_identity(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port, format=_custom_html_format())
    alpha = ('<html><body><p>Purchased 2026-04-03</p><p>Card suffix 0123</p><p>Currency CAD</p>'
             '<p>Charged 7.65</p><p>Merchant Alpha Store</p></body></html>')
    messages.items = {1: signed(template_html=alpha),
                      2: signed(template_html=alpha.replace('Merchant Alpha Store', 'Seller Bravo Store'))}
    box = mailbox.RogersMailbox(lambda: app_settings(empty_db, path), parse=parse)
    original = source_key(path)
    box.poll_safely()
    assert box.outcome == 'checked'
    accepted, = box.page()['rows']
    assert accepted['merchant'] == 'Alpha Store'

    config = json.loads(path.read_text())
    fmt = config['intakes'][0]['format']
    fmt['template_revision'] = 2
    path.write_text(json.dumps(config))
    replay = source_key(path)
    assert replay != original
    box.poll_safely()
    assert box.outcome == 'checked'
    repeated, = box.page()['rows']
    assert repeated['id'] == accepted['id']

    fmt['body_template'] = fmt['body_template'].replace('Merchant ', 'Seller ')
    path.write_text(json.dumps(config))
    corrected = source_key(path)
    assert corrected not in (original, replay)
    box.poll_safely()
    assert box.outcome == 'checked'
    assert sorted(row['merchant'] for row in box.page()['rows']) == ['Alpha Store', 'Bravo Store']
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, original) == repo.cursor(conn, replay) == repo.cursor(conn, corrected) == (41, 2)


@pytest.mark.parametrize('overlap', ['template-revision', 'different-html-profile', 'different-signing-domain'])
def test_overlapping_html_source_is_refused_before_dispatch(tmp_path, empty_db, overlap):
    if overlap == 'template-revision':
        _, path = configure(tmp_path, empty_db, 993, format=_custom_html_format())
        peer = _custom_html_format(template_revision=2)
    elif overlap == 'different-html-profile':
        _, path = configure(tmp_path, empty_db, 993, format=ROGERS_HTML_FORMAT)
        peer = _custom_html_format(**{k: ROGERS_HTML_FORMAT[k] for k in ('sender', 'recipient', 'signing_domain', 'subject')})
    else:
        _, path = configure(tmp_path, empty_db, 993, format=_custom_html_format())
        peer = _custom_html_format(signing_domain=OTHER_DOMAIN)
    add_intake(path, lambda _: {'format': peer})
    box = mailbox.RogersMailbox(lambda: app_settings(empty_db, path),
                                connect=lambda *a, **k: pytest.fail('ambiguous profiles dispatched'))
    box.poll_safely()
    assert box.outcome == 'setup_required'


def test_email_alerts_file_runs_multiple_qualified_intakes(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    first, path = configure(tmp_path, empty_db, port)
    with engine.write_tx(empty_db) as conn:
        second = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES('Second card','credit','CAD')").lastrowid
    second_recipient = 'other@example.invalid'
    add_intake(path, lambda source: {'format': source['format'] | {'recipient': second_recipient},
                                    'card_accounts': {'0123': second}})
    messages.items = {1: signed(id='first-intake'), 2: signed(id='second-intake', recipient=second_recipient)}
    settings = app_settings(empty_db, path)
    box = mailbox.RogersMailbox(lambda: settings, parse=parse)
    box.poll_safely()
    assert box.outcome == 'checked'
    page = box.page()
    assert page is not None
    assert [row['suggested_account_id'] for row in page['rows']] == [second, first]
    with engine.read_conn(empty_db) as conn:
        cursors = conn.execute('SELECT uid_validity,last_uid FROM rogers_alert_mailboxes ORDER BY source_key').fetchall()
        assert [tuple(row) for row in cursors] == [(41, 2), (41, 2)]
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0


@pytest.mark.parametrize('peer_last4', ['4567', '0123'])
def test_rogers_html_two_recipients_map_separately_through_real_poller(tmp_path, empty_db, wire, peer_last4):
    port, messages, parse, signed = wire
    first, path = configure(tmp_path, empty_db, port, format=ROGERS_HTML_FORMAT)
    with engine.write_tx(empty_db) as conn:
        second = conn.execute("INSERT INTO accounts(name,kind,currency) VALUES('Second card','credit','CAD')").lastrowid
    peer = 'second@example.invalid'
    add_intake(path, lambda base: {'format': base['format'] | {'recipient': peer},
                                  'card_accounts': {peer_last4: second}})
    original = signed(html=True, sender=ROGERS_SENDER)
    messages.items = {1: original, 2: original.replace(b'<first@example.invalid>', b'<relay@example.invalid>'),
                      3: signed(id='other', html=True, sender=ROGERS_SENDER, recipient=peer,
                                last4=peer_last4, amount='8.76')}
    box = mailbox.RogersMailbox(lambda: app_settings(empty_db, path), parse=parse)
    box.poll_safely()
    assert box.outcome == 'checked'
    page = box.page()
    assert page is not None
    assert {row['amount_cents']: (row['card_last4'], row['suggested_account_id']) for row in page['rows']} == {
        -765: ('0123', first), -876: (peer_last4, second),
    }
    assert len(page['rows']) == 2
    for row in page['rows']:
        wrong = first if row['suggested_account_id'] == second else second
        with pytest.raises(BankingError, match='alert_account_changed'):
            box.decide(row['id'], expected_review_id=0, action='confirm', account_id=wrong,
                       reason='Generated wrong mapping test')
        assert box.decide(row['id'], expected_review_id=0, action='confirm', account_id=row['suggested_account_id'],
                          reason='Generated card mapping test')['status'] == 'confirm'
    with engine.read_conn(empty_db) as conn:
        for table in ('transactions', 'transaction_splits', 'bank_observations'):
            assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


@pytest.mark.parametrize('invalid', ['duplicate', 'unsupported_kind', 'unsupported_transport', 'missing_path',
                                     'strict_local', 'read_only', 'no_consent', 'retired_flat_file'])
def test_email_alerts_rejects_ambiguous_or_unapproved_configs_before_network(tmp_path, empty_db, invalid):
    _, path = configure(tmp_path, empty_db, 993)
    overrides = {}
    if invalid == 'duplicate':
        add_intake(path, lambda intake: {'format': intake['format'] | {'subject': 'Another approval'}})
    elif invalid == 'unsupported_kind':
        add_intake(path, lambda _: {'kind': 'receipt'})
    elif invalid == 'unsupported_transport':
        add_intake(path, lambda _: {'transport': 'gmail_api'})
    elif invalid == 'missing_path':
        path = None
    elif invalid == 'strict_local':
        overrides['strict_local_mode'] = True
    elif invalid == 'read_only':
        overrides['read_only'] = True
    elif invalid == 'no_consent':
        data = json.loads(path.read_text())
        del data['consent_version']
        path.write_text(json.dumps(data))
    elif invalid == 'retired_flat_file':
        path = plaintext_legacy_file(path)
    settings = app_settings(empty_db, path, **overrides)
    box = mailbox.RogersMailbox(lambda: settings, connect=lambda *a, **k: pytest.fail('unexpected dispatch'))
    box.poll_safely()
    assert box.outcome == ('mailbox_disabled' if invalid in {'strict_local', 'read_only'} else 'setup_required')


@pytest.mark.parametrize('name,value', [('ROGERS_ALERTS_ENABLED', 'false'),
                                       ('ROGERS_ALERTS_CONFIG_FILE', ''),
                                       ('rogers_alerts_config_file', '/placeholder/unused')])
@pytest.mark.parametrize('dotenv', [False, True], ids=['env', 'dotenv'])
def test_retired_setting_presence_blocks_generic_opt_in(monkeypatch, tmp_path, empty_db, name, value, dotenv):
    _, path = configure(tmp_path, empty_db, 993)
    env_file = None
    if dotenv:
        env_file = tmp_path / 'generated-settings.txt'
        env_file.write_text(f'{name}={value}\n')
    else:
        monkeypatch.setenv(name, value)
    settings = app_settings(empty_db, path, _env_file=env_file)
    monkeypatch.setattr(mailbox, 'private_read', lambda _: pytest.fail('mixed configuration was read'))
    box = mailbox.RogersMailbox(lambda: settings, connect=lambda *a, **k: pytest.fail('unexpected dispatch'))
    box.poll_safely()
    assert box.outcome == 'setup_required'
    assert box.page()['outcome'] == 'setup_required'


def test_generic_email_alerts_failure_of_one_intake_does_not_block_peer(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    account, path = configure(tmp_path, empty_db, port, host='offline.example.invalid')
    add_intake(path, lambda _: {'host': 'localhost'})
    messages.items = {1: signed(id='available')}
    settings = app_settings(empty_db, path)
    calls = []

    def connect(host, *args, **kwargs):
        calls.append(host)
        if host == 'offline.example.invalid':
            raise TimeoutError
        return rogers_imap.BoundedIMAP(host, *args, **kwargs)

    box = mailbox.RogersMailbox(lambda: settings, connect=connect, parse=parse)
    box.poll_safely()
    assert calls == ['offline.example.invalid', 'localhost']
    assert box.outcome == 'retrying'
    page = box.page()
    assert page is not None and [row['suggested_account_id'] for row in page['rows']] == [account]


@pytest.mark.parametrize('duplicate_key', ['card_suffix', 'consent_version'])
def test_duplicate_key_in_private_json_never_dispatches(tmp_path, empty_db, duplicate_key):
    account, path = configure(tmp_path, empty_db, 993)
    text = path.read_text()
    if duplicate_key == 'card_suffix':
        original, duplicate = f'"0123": {account}', '"0123": 123'
    else:
        original, duplicate = f'"consent_version": "{CONSENT}"', '"consent_version": "stale"'
    assert text.count(original) == 1
    path.write_text(text.replace(original, f'{duplicate}, {original}'))
    settings = app_settings(empty_db, path)
    box = mailbox.RogersMailbox(lambda: settings, connect=lambda *a, **k: pytest.fail('ambiguous intake dispatched'))
    box.poll_safely()
    assert box.outcome == 'setup_required'


def test_offline_conversion_preserves_plaintext_source_cursor_retries_and_review_history(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    account, initial = configure(tmp_path, empty_db, port)
    old = json.loads(plaintext_legacy_file(initial).read_text())

    # Seed the durable pre-upgrade state under the old seven-element identity.
    # Do not derive the expected key using the config model under test.
    old_identity = ['localhost', port, 'bank-alerts@example.invalid', 'INBOX', SENDER, RECIPIENT, 'example.invalid']
    source = hashlib.sha256(json.dumps(old_identity, separators=(',', ':')).encode()).hexdigest()
    messages.items = {1: signed(id='retained', amount='7.65'), 2: signed(id='retry', amount='8.76')}
    retained = parse(messages.items[1], AlertFormat.model_validate(old['format']))
    reviews_sql = 'SELECT * FROM rogers_alert_reviews ORDER BY id'
    with engine.write_tx(empty_db) as conn:
        assert repo.advance(conn, source, None, (41, 1), alert=retained) == 'staged'
        assert repo.advance(conn, source, (41, 1), (41, 2), retry_at=100) == 'deferred'
        alert_id = repo.list_alerts(conn, source, old['card_accounts'])[0]['id']
        first = repo.decide(conn, alert_id, 0, 'dismiss', None, 'Initial review', source, old['card_accounts'])
        latest = repo.decide(conn, alert_id, first['review_id'], 'confirm', account, 'Verified card',
                             source, old['card_accounts'])
        history = [tuple(row) for row in conn.execute(reviews_sql)]
        assert len(history) == 2
        assert repo.due_retries(conn, source, 41, 100, 1) == [2]

    del old['consent_version']
    path = initial.with_name('converted-mailbox.json')
    path.write_text(json.dumps({'consent_version': CONSENT, 'intakes': [old | {
        'transport': 'imap', 'kind': 'card_purchase',
    }]}))
    path.chmod(0o600)
    assert source_key(path) == source
    settings = app_settings(empty_db, path)
    box = mailbox.RogersMailbox(lambda: settings, parse=parse, clock=lambda: 100)
    box.poll_safely()
    assert box.outcome == 'checked'
    assert messages.calls == [b'CAPABILITY', b'LOGIN', b'EXAMINE', b'UID FETCH']
    page = box.page()
    assert page is not None and [row['suggested_account_id'] for row in page['rows']] == [account, account]
    new_row, old_row = page['rows']
    assert new_row['amount_cents'] == -876 and new_row['review_id'] is None
    assert (old_row['id'], old_row['review_id'], old_row['decision'], old_row['reason']) == (
        alert_id, latest['review_id'], 'confirm', 'Verified card',
    )
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 2)
        assert conn.execute('SELECT COUNT(*) FROM rogers_alert_mailboxes').fetchone()[0] == 1
        assert repo.counts(conn, source)['deferred_count'] == 0
        assert [tuple(row) for row in conn.execute(reviews_sql)] == history
        assert conn.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0


def test_removing_shared_consent_stops_current_commit_and_remaining_intakes(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port)
    add_intake(path, lambda intake: {'format': intake['format'] | {'recipient': 'other@example.invalid'}})
    messages.items = {1: signed(id='not-committed')}
    settings = app_settings(empty_db, path)

    def revoke(raw, fmt, **kwargs):
        alert = parse(raw, fmt, **kwargs)
        path.unlink()
        return alert

    box = mailbox.RogersMailbox(lambda: settings, parse=revoke)
    box.poll_safely()
    assert box.outcome == 'retrying'
    assert messages.calls.count(b'LOGIN') == 1
    with engine.read_conn(empty_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM rogers_alerts').fetchone()[0] == 0
        assert [row[0] for row in conn.execute('SELECT last_uid FROM rogers_alert_mailboxes')] == [0]


def test_login_quotes_configured_username_on_wire(tmp_path, empty_db, wire):
    port, messages, _, _ = wire
    messages.items.clear()
    _, path = configure(tmp_path, empty_db, port, username='alerts%desk@example.invalid')
    settings = app_settings(empty_db, path)
    box = mailbox.RogersMailbox(lambda: settings)
    box.poll_safely()
    assert box.outcome == 'checked'
    assert messages.logins == [b'"alerts%desk@example.invalid" "generated mailbox password"']


def test_restart_uid_epoch_and_transient_failure_keep_progress(tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port)
    settings = app_settings(empty_db, path)
    source = source_key(path)
    messages.items = {1: signed(), 3: signed(id='new'), 4: signed(id='later')}

    def transient(raw, *args, **kwargs):
        if b'<new@example.invalid>' in raw:
            raise MessageRetry()
        return parse(raw, *args, **kwargs)

    mailbox.RogersMailbox(lambda: settings, parse=transient, clock=lambda: 100).poll()
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 4)
        assert repo.counts(conn, source) == {'conflict_count': 0, 'rejected_count': 0, 'deferred_count': 1}
        assert len(repo.list_alerts(conn, source, {})) == 2
    replacement = mailbox.RogersMailbox(lambda: settings, parse=parse, clock=lambda: 100 + mailbox.RETRY_SECONDS)
    for metadata in (b'* OK [UIDVALIDITY 42] conflict\r\n', b'* OK [UIDNEXT 6] conflict\r\n'):
        calls = len(messages.calls)
        messages.extra_metadata = metadata
        replacement.poll_safely()
        assert replacement.outcome == 'retrying'
        assert messages.calls[calls:] == [b'CAPABILITY', b'LOGIN', b'EXAMINE']
        with engine.read_conn(empty_db) as conn:
            assert repo.cursor(conn, source) == (41, 4)
            assert repo.due_retries(conn, source, 41, 100 + mailbox.RETRY_SECONDS, 1) == [3]
    messages.extra_metadata = b''
    replacement.poll_safely()
    assert replacement.outcome == 'checked'
    with engine.read_conn(empty_db) as conn:
        assert repo.counts(conn, source)['deferred_count'] == 0
        assert len(repo.list_alerts(conn, source, {})) == 3
    messages.validity = 92
    messages.items = {2: signed(id='new'), 5: signed(id='epoch')}
    replacement.poll_safely()
    assert replacement.outcome == 'checked'
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (92, 5)
        assert conn.execute('SELECT COUNT(*) FROM rogers_alerts').fetchone()[0] == 4


def test_fresh_alert_stages_before_slow_due_retry(monkeypatch, tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port)
    settings = app_settings(empty_db, path)
    source = source_key(path)
    with engine.write_tx(empty_db) as conn:
        repo.advance(conn, source, None, (41, 1), retry_at=100)
    messages.items = {1: signed(id='old', amount='1.00'), 2: signed(id='fresh', amount='2.00')}
    started = now = time.monotonic()
    monkeypatch.setattr(mailbox, 'time', SimpleNamespace(monotonic=lambda: now))
    attempts = []
    deadlines = []

    def slow_retry(raw, *args, deadline=None, **kwargs):
        nonlocal now
        deadlines.append(deadline)
        if b'<old@example.invalid>' in raw:
            attempts.append('old')
            now += mailbox.POLL_BUDGET  # A retry uses the rest of this poll's time.
            raise MessageRetry()
        attempts.append('fresh')
        return parse(raw, *args, deadline=deadline, **kwargs)

    box = mailbox.RogersMailbox(lambda: settings, parse=slow_retry, clock=lambda: 100)
    box.poll_safely()
    assert attempts == ['fresh', 'old']
    assert deadlines == [started + mailbox.POLL_BUDGET] * 2
    assert box.outcome == 'retrying'
    assert messages.calls[-3:] == [b'UID SEARCH', b'UID FETCH', b'UID FETCH']
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 2)
        assert [row['amount_cents'] for row in repo.list_alerts(conn, source, {})] == [-200]
        assert repo.due_retries(conn, source, 41, 100, 2) == [1]

    # The expired attempt never takes ownership of the pointer; the next poll
    # can settle it, even with no new mail left to search.
    box.parse = parse
    box.poll_safely()
    assert box.outcome == 'checked'
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 2)
        assert [row['amount_cents'] for row in repo.list_alerts(conn, source, {})] == [-100, -200]
        assert repo.due_retries(conn, source, 41, 100, 2) == []


def test_one_due_retry_gets_a_turn_during_fresh_backlog(monkeypatch, tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port)
    settings = app_settings(empty_db, path)
    source = source_key(path)
    with engine.write_tx(empty_db) as conn:
        repo.advance(conn, source, None, (41, 1), retry_at=100)
        repo.advance(conn, source, (41, 1), (41, 2), retry_at=100)
    monkeypatch.setattr(mailbox, 'BATCH', 2)
    messages.items = {uid: signed(id=str(uid), amount=f'{uid}.00') for uid in range(1, 6)}
    box = mailbox.RogersMailbox(lambda: settings, parse=parse, clock=lambda: 100)

    box.poll()
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 4)
        assert [row['amount_cents'] for row in repo.list_alerts(conn, source, {})] == [-400, -100, -300]
        assert repo.due_retries(conn, source, 41, 100, 2) == [2]

    box.poll()
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 5)
        assert [row['amount_cents'] for row in repo.list_alerts(conn, source, {})] == [-200, -500, -400, -100, -300]
        assert repo.due_retries(conn, source, 41, 100, 2) == []


def test_uid_windows_make_bounded_progress_on_a_sparse_mailbox(monkeypatch, tmp_path, empty_db, wire):
    port, messages, parse, signed = wire
    _, path = configure(tmp_path, empty_db, port)
    settings = app_settings(empty_db, path)
    source = source_key(path)
    monkeypatch.setattr(mailbox, 'UID_WINDOW', 4)
    messages.items = {10: signed(), 21: signed(id='later')}
    box = mailbox.RogersMailbox(lambda: settings, parse=parse)
    box.poll()
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 16)
        assert len(repo.list_alerts(conn, source, {})) == 1
    box.poll()
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 21)
        assert len(repo.list_alerts(conn, source, {})) == 2
    assert messages.search_ranges == [(1, 4), (5, 8), (9, 12), (13, 16), (17, 20), (21, 21)]


@pytest.mark.parametrize('override', [{'email_alerts_enabled': False}, {'strict_local_mode': True}, {'read_only': True}])
def test_policy_blocks_connect(tmp_path, empty_db, override):
    _, path = configure(tmp_path, empty_db, 993)
    settings = app_settings(empty_db, path, **override)
    box = mailbox.RogersMailbox(lambda: settings, connect=lambda *a, **k: pytest.fail('unexpected dispatch'))
    box.poll_safely()
    assert box.outcome == 'mailbox_disabled'


@pytest.mark.parametrize('mode,consent', [(0o644, CONSENT), (0o600, 'stale')])
def test_private_file_and_current_consent_are_required(tmp_path, empty_db, mode, consent):
    _, path = configure(tmp_path, empty_db, 993, consent_version=consent)
    path.chmod(mode)
    box = mailbox.RogersMailbox(lambda: app_settings(empty_db, path),
                               connect=lambda *a, **k: pytest.fail('unexpected dispatch'))
    box.poll_safely()
    assert box.outcome == 'setup_required'


@pytest.mark.parametrize('slow_read', [1, 2], ids=['initial-consent', 'dispatch-recheck'])
def test_consent_read_that_exhausts_deadline_blocks_connect(monkeypatch, tmp_path, empty_db, slow_read):
    _, path = configure(tmp_path, empty_db, 993)
    settings = app_settings(empty_db, path)
    now = 100.0
    reads = 0
    dispatched = []
    read = mailbox.private_read

    def read_consent(path):
        nonlocal now, reads
        snapshot = read(path)
        reads += 1
        if reads == slow_read:
            now += mailbox.POLL_BUDGET
        return snapshot

    def connect(*args, **kwargs):
        dispatched.append(True)
        raise TimeoutError

    monkeypatch.setattr(mailbox, 'time', SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(mailbox, 'private_read', read_consent)
    box = mailbox.RogersMailbox(lambda: settings, connect=connect)
    box.poll_safely()
    assert not dispatched
    assert reads == slow_read
    assert box.outcome == 'retrying'


def test_consent_change_while_fetching_blocks_commit(tmp_path, empty_db, wire):
    port, _, parse, _ = wire
    _, path = configure(tmp_path, empty_db, port)
    settings = app_settings(empty_db, path)
    source = source_key(path)

    def revoke(raw, *args, **kwargs):
        item = parse(raw, *args, **kwargs)
        replacement = path.with_suffix('.next')
        replacement.write_text(json.dumps(json.loads(path.read_text()) | {'consent_version': 'revoked'}))
        replacement.chmod(0o600)
        replacement.replace(path)
        return item

    box = mailbox.RogersMailbox(lambda: settings, parse=revoke)
    box.poll_safely()
    assert box.outcome == 'retrying'
    with engine.read_conn(empty_db) as conn:
        assert repo.cursor(conn, source) == (41, 0)
        assert repo.list_alerts(conn, source, {}) == []
