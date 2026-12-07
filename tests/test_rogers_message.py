from __future__ import annotations

import subprocess
from base64 import b64encode
from dataclasses import FrozenInstanceError
from email import policy
from email.message import EmailMessage
from types import SimpleNamespace

import dkim
import dns.exception
import dns.message
import dns.rcode
import dns.resolver
import dns.rrset
import pytest
from pydantic import ValidationError

from app.banking import rogers_message
from app.banking.rogers_message import (
    MAX_MESSAGE_BYTES,
    Alert,
    AlertFormat,
    MessageRejected,
    MessageRetry,
    parse_message,
)

SENDER = "alerts@example.invalid"
RECIPIENT = "original@example.invalid"
DOMAIN = "example.invalid"
SUBJECT = "Synthetic purchase alert"
MESSAGE_ID = "<generated-1@example.invalid>"
BODY = "Card: 4321\nPurchase: CAD 12.34\nMerchant: Fictional Books\nAuthorized: 2026-03-04\n"
PATTERN = (
    r"Card: (?P<card_last4>[^\n]+)\nPurchase: (?P<currency>[^ ]+) (?P<amount>[^\n]+)\n"
    r"Merchant: (?P<merchant>[^\n]+)\nAuthorized: (?P<authorized_on>[^\n]+)"
)
SIGNED_HEADERS = (
    b"from", b"to", b"subject", b"message-id", b"mime-version", b"content-type", b"content-transfer-encoding"
)
HTML_SIGNED_HEADERS = tuple(h for h in SIGNED_HEADERS if h != b'message-id') + (b'date',)
HTML_BODY = (
    '<html><head><title>Fixture</title></head><body><h1>Purchase approved</h1>'
    '<div>Card ending <b>••0042</b></div><p>Value: 1,234.56</p><p>Currency: USD</p>'
    '<p>Where: Fictional&nbsp;  &amp; Co.</p><p>On 2026-03-04</p><p>Fixture footer</p></body></html>'
)
HTML_TEMPLATE = (
    'Purchase approved\nCard ending ••{card_last4}\nValue: {amount}\nCurrency: {currency}\n'
    'Where: {merchant}\nOn {authorized_on}\nFixture footer'
)


@pytest.fixture(scope="module")
def signing_keys():
    # Create a new, test-only key in memory; never read or write credential files.
    private_key = subprocess.run(
        ["openssl", "genrsa", "2048"], check=True, capture_output=True, timeout=10
    ).stdout
    public_key = subprocess.run(
        ["openssl", "pkey", "-pubout", "-outform", "DER"], input=private_key,
        check=True, capture_output=True, timeout=10,
    ).stdout
    return _SigningKeys((private_key, b"v=DKIM1; k=rsa; p=" + b64encode(public_key)))


class _SigningKeys(tuple):
    def __repr__(self):
        return "<generated signing material>"


@pytest.fixture
def fmt():
    return AlertFormat(sender=SENDER, recipient=RECIPIENT, signing_domain=DOMAIN, subject=SUBJECT, body_pattern=PATTERN)


def _raw(body=BODY, *, message_id=MESSAGE_ID, sender=SENDER, recipient=RECIPIENT, subject=SUBJECT, cte=None):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = f"Synthetic Alerts <{sender}>"
    message['To'] = recipient
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message.set_content(body, charset="utf-8", cte=cte)
    return message.as_bytes()


def _signed(raw, private_key, *, headers=SIGNED_HEADERS, domain=DOMAIN, selector=b"fixture", **kwargs):
    return dkim.sign(
        raw, selector, domain.encode("ascii"), private_key, include_headers=headers, **kwargs
    ) + raw


def _dns(public_record, names):
    def lookup(name: bytes, *, timeout: float) -> bytes:
        assert timeout > 0
        names.append(name)
        return public_record

    return lookup


def _html_format(**overrides):
    return rogers_message.ConfiguredHtmlAlertFormat.model_validate({
        'profile': 'html_purchase_template_v1', 'template_revision': 1, 'body_template': HTML_TEMPLATE,
        'sender': SENDER, 'recipient': RECIPIENT, 'signing_domain': DOMAIN, 'subject': SUBJECT,
    } | overrides)


def _html_raw(body=HTML_BODY, *, sender=SENDER, recipient=RECIPIENT, subject=SUBJECT,
              sent_at='Thu, 05 Mar 2026 01:00:00 +0000', cte='quoted-printable'):
    message = EmailMessage(policy=policy.SMTP)
    message['From'], message['To'], message['Subject'] = sender, recipient, subject
    message['Message-ID'], message['Date'] = MESSAGE_ID, sent_at
    message.set_content(body, subtype='html', charset='utf-8', cte=cte)
    return message.as_bytes()


def test_configured_html_extracts_signed_explicit_body_fields(signing_keys):
    private, record = signing_keys
    names = []
    raw = _signed(_html_raw(), private, headers=HTML_SIGNED_HEADERS)
    alert = parse_message(raw, _html_format(), dns_lookup=_dns(record, names))
    assert alert == Alert(alert.message_key, '2026-03-04', '0042', -123456, 'USD', 'Fictional & Co.')
    assert names == [b'fixture._domainkey.example.invalid.']


def test_configured_html_supports_other_issuer_layout_and_currency(signing_keys):
    private, record = signing_keys
    domain = 'signing.example.invalid'
    sender, subject = 'purchase-notices@example.invalid', 'Synthetic card purchase approved'
    body = (
        '<!doctype html><html><body><table><tr><th>Approved on [2026-03-03]</th></tr>'
        '<tr><td>At Café fictif</td><td>Pounds: GBP</td></tr>'
        '<tr><td>Debit (41.02)</td><td>****0007 (suffix)</td></tr></table>'
        '<script>Fixture not projected</script><img src="https://example.invalid/image"></body></html>'
    )
    template = (
        'Approved on [{authorized_on}]\nAt {merchant}\nPounds: {currency}\n'
        'Debit ({amount})\n****{card_last4} (suffix)'
    )
    fmt = _html_format(signing_domain=domain, sender=sender, subject=subject, body_template=template)
    wire = _html_raw(body, sender=sender, subject=subject, cte='base64')
    raw = _signed(wire, private, headers=HTML_SIGNED_HEADERS, domain=domain)
    names = []
    alert = parse_message(raw, fmt, dns_lookup=_dns(record, names))
    assert alert == Alert(alert.message_key, '2026-03-03', '0007', -4102, 'GBP', 'Café fictif')
    assert names == [b'fixture._domainkey.signing.example.invalid.']


def test_configured_html_replay_key_binds_issuer_date_mime_and_body_not_revision_or_delivery(signing_keys):
    private, record = signing_keys
    wire = _html_raw(HTML_BODY.replace('••', '&#8226;&#8226;'), cte='8bit')

    def sign(data, domain=DOMAIN):
        return _signed(data, private, headers=HTML_SIGNED_HEADERS, domain=domain, canonicalize=(b'relaxed', b'relaxed'))

    def parse(data, **format_overrides):
        return parse_message(data, _html_format(**format_overrides), dns_lookup=_dns(record, []))

    raw = sign(wire)
    original = parse(raw)
    forwarded = raw.replace(MESSAGE_ID.encode(), b'<relay@example.invalid>')
    forwarded = (b'Received: by relay.invalid\r\nResent-To: mailbox@example.invalid\r\n' + forwarded
                 .replace(b'Synthetic purchase', b'Synthetic\t purchase').replace(b'Purchase approved', b'Purchase  approved'))
    template = '\n\t' + HTML_TEMPLATE.replace('Where: ', 'Where:\t ') + '\n\n'
    assert parse(forwarded, template_revision=2, body_template=template) == original == parse(raw)
    assert parse(raw, template_revision=3, body_template=HTML_TEMPLATE.replace('Where: ', 'Where: Fictional ')) == (
        Alert(original.message_key, original.authorized_on, original.card_last4,
              original.amount_cents, original.currency, '& Co.')
    )
    second = parse(sign(wire.replace(b'01:00:00', b'01:00:01')))
    assert second == Alert(second.message_key, original.authorized_on, original.card_last4,
                           original.amount_cents, original.currency, original.merchant)
    other_issuer = parse(sign(wire, domain='signing.example.invalid'), signing_domain='signing.example.invalid')
    # The exact same canonical body is legal under two distinct signed MIME encodings.
    cte = b'Content-Transfer-Encoding: '
    assert cte + b'8bit' in wire
    other_encoding = parse(sign(wire.replace(cte + b'8bit', cte + b'7bit')))
    assert other_encoding == Alert(other_encoding.message_key, original.authorized_on, original.card_last4,
                                   original.amount_cents, original.currency, original.merchant)
    assert parse(sign(wire.replace(cte + b'8bit', cte + b'8BIT'))) == original
    other_body = parse(sign(wire.replace(b'<b>', b'<span>').replace(b'</b>', b'</span>')))
    keys = {alert.message_key for alert in (original, second, other_issuer, other_encoding, other_body)}
    assert len(keys) == 5


@pytest.mark.parametrize('header', [b'to', b'subject', b'date', b'content-type', b'content-transfer-encoding', b'mime-version'])
def test_configured_html_requires_all_consumed_headers_in_one_valid_signature(signing_keys, header):
    raw = _signed(_html_raw(), signing_keys[0], headers=tuple(h for h in HTML_SIGNED_HEADERS if h != header))
    _assert_rejected(raw, _html_format(), 'unauthenticated')


@pytest.mark.parametrize('override,code', [
    ({'sender': 'other@example.invalid'}, 'untrusted_sender'),
    ({'recipient': 'other@example.invalid'}, 'untrusted_recipient'),
    ({'subject': 'Re: Synthetic purchase alert'}, 'unsupported_format'),
    ({'sent_at': 'Thu, 05 Mar 2026 01:00:00 -0000'}, 'unsupported_format'),
])
def test_configured_html_refuses_other_signed_notice_authority(signing_keys, override, code):
    private, record = signing_keys
    raw = _signed(_html_raw(**override), private, headers=HTML_SIGNED_HEADERS)
    _assert_rejected(raw, _html_format(), code,
                     _dns(record, []) if code == 'unsupported_format' else _never_lookup)


def test_configured_html_refuses_unsigned_rewritten_tampered_and_partially_signed_mail(signing_keys):
    private, record = signing_keys
    wire = _html_raw()
    raw = _signed(wire, private, headers=HTML_SIGNED_HEADERS)
    _assert_rejected(wire, _html_format(), 'unauthenticated')
    _assert_rejected(_html_raw('Fwd: ' + wire.decode('ascii')), _html_format(), 'unauthenticated')
    tampered = raw.replace(b'1,234.56', b'1,234.57')
    assert tampered != raw
    _assert_rejected(tampered, _html_format(), 'unauthenticated')
    _assert_rejected(raw.replace(b'01:00:00', b'01:00:01'), _html_format(), 'unauthenticated', _dns(record, []))
    partial = _signed(wire, private, headers=HTML_SIGNED_HEADERS, length=True)
    _assert_rejected(partial, _html_format(), 'unauthenticated')
    wrong_domain = _signed(wire, private, headers=HTML_SIGNED_HEADERS, domain='signing.example.invalid')
    _assert_rejected(wrong_domain, _html_format(), 'unauthenticated')


def test_configured_html_checks_policy_before_selector_lookup(signing_keys):
    raw = _signed(_html_raw(), signing_keys[0], headers=HTML_SIGNED_HEADERS)
    withdrawn = TimeoutError()

    def check_allowed():
        raise withdrawn

    with pytest.raises(TimeoutError) as error:
        parse_message(raw, _html_format(), dns_lookup=_never_lookup, check_allowed=check_allowed)
    assert error.value is withdrawn


@pytest.mark.parametrize('body', [
    HTML_BODY.replace('Fictional&nbsp;  &amp; Co.',
                      'Fictional &amp; Co. <span>Card ending ••0999 Value: 4.56 '
                      'Currency: EUR Where: Fictional Cafe On 2026-03-05</span>'),
    HTML_BODY.replace('</body>', '</body><p>Card ending ••0999 Value: 4.56 Currency: EUR '
                     'Where: Fictional Cafe On 2026-03-05</p>'),
    HTML_BODY.replace('Fictional&nbsp;  &amp; Co.',
                      'Fictional &amp; Co. <span>Alternate authorization amount: 4.56</span>'),
], ids=['folded-into-merchant', 'after-body', 'alternate-amount-without-new-date'])
def test_configured_html_refuses_second_summary_outside_template_lines(signing_keys, body):
    private, record = signing_keys
    raw = _signed(_html_raw(body), private, headers=HTML_SIGNED_HEADERS)
    _assert_rejected(raw, _html_format(), 'unsupported_format', _dns(record, []))


@pytest.mark.parametrize('before,after', [
    ('Fixture footer</p>', 'Fixture footer</p><p>Unexpected footer</p>'),
    ('Fixture footer', 'Other literal footer'),
    ('<p>Where:', '<p>Where: Extra</p><p>Where:'),
    ('<p>Where: Fictional&nbsp;  &amp; Co.</p>', '<p>Where: </p>'),
    ('USD', 'usd'), ('USD', '$'), ('2026-03-04', '2026-02-30'), ('2026-03-04', '03/04/2026'),
    ('1,234.56', '0.00'), ('1,234.56', '-1,234.56'), ('1,234.56', '1,23.56'), ('••0042', '••０042'),
    ('Fictional&nbsp;  &amp; Co.', 'Fictional&#x202e; Co.'),
    ('Fictional&nbsp;  &amp; Co.', 'F' * 161),
    ('</body>', '</body><body></body>'),
])
def test_configured_html_rejects_wrong_whole_text_shape_or_invalid_fields(signing_keys, before, after):
    private, record = signing_keys
    body = HTML_BODY.replace(before, after)
    assert body != HTML_BODY
    raw = _signed(_html_raw(body), private, headers=HTML_SIGNED_HEADERS)
    _assert_rejected(raw, _html_format(), 'unsupported_format', _dns(record, []))


@pytest.mark.parametrize('header, replacement', [
    (b'text/html', b'text/plain'),
    (b'text/html', b'multipart/alternative'),
    (b'text/html', b'message/rfc822'),
    (b'charset="utf-8"', b'charset="iso-8859-1"'),
    (b'quoted-printable', b'base64'),
])
def test_configured_html_rejects_unsupported_signed_mime(signing_keys, header, replacement):
    private, record = signing_keys
    wire = _html_raw()
    modified = wire.replace(header, replacement)
    assert modified != wire
    raw = _signed(modified, private, headers=HTML_SIGNED_HEADERS)
    _assert_rejected(raw, _html_format(), 'unsupported_format', _dns(record, []))


def test_configured_html_rejects_attachment_and_decoded_oversize_before_projection(signing_keys):
    private, record = signing_keys
    mime = b'Content-Disposition: attachment; filename=fixture.html\r\n'
    attachment = _signed(mime + _html_raw(), private, headers=HTML_SIGNED_HEADERS + (b'content-disposition',))
    # Padding is hidden by the inert projection, so an accidentally unbounded decoder would accept it.
    body = HTML_BODY.replace('</head>', '<!--' + 'X' * (32 * 1024) + '--></head>')
    oversized = _signed(_html_raw(body, cte='base64'), private, headers=HTML_SIGNED_HEADERS)
    assert len(oversized) < MAX_MESSAGE_BYTES
    _assert_rejected(attachment, _html_format(), 'unsupported_format', _dns(record, []))
    _assert_rejected(oversized, _html_format(), 'unsupported_format', _dns(record, []))
    _assert_rejected(b'x' * (MAX_MESSAGE_BYTES + 1), _html_format(), 'message_too_large')


@pytest.mark.parametrize('override', [
    {'profile': 'rogers_html_purchase_v1'},
    {'template_revision': '2'}, {'template_revision': 2.0}, {'template_revision': True},
    {'template_revision': 0}, {'template_revision': 2**31},
    {'body_template': HTML_TEMPLATE.replace('{amount}', '{amount} {merchant}')},
    {'body_template': HTML_TEMPLATE.replace('{merchant}', '{amount}')},
    {'body_template': HTML_TEMPLATE.replace('{currency}', 'USD')},
    {'body_template': HTML_TEMPLATE + '\n{ignore}'},
    {'body_template': HTML_TEMPLATE + '\n{merchant!r}'},
    {'body_template': HTML_TEMPLATE + '\n' + 'X' * 513},
    {'body_template': HTML_TEMPLATE + '\nX' * 32},
    {'body_template': HTML_TEMPLATE + '\n' + 'X' * 4096},
    {'body_template': HTML_TEMPLATE.replace('\n', '\r\n')},
    {'body_pattern': PATTERN},
])
def test_configured_html_template_shape_and_revision_are_validated_on_construction(override):
    with pytest.raises(ValidationError):
        _html_format(**override)


def test_verified_original_survives_intact_forwarding(signing_keys, fmt):
    private_key, key_record = signing_keys
    names = []
    stages = []
    raw = _signed(_raw(), private_key)
    forwarded = b"Received: from relay.invalid by mailbox.invalid\r\nResent-To: inbox@example.invalid\r\n" + raw

    def lookup(name, *, timeout):
        stages.append("resolve")
        return _dns(key_record, names)(name, timeout=timeout)

    alert = parse_message(forwarded, fmt, dns_lookup=lookup, check_allowed=lambda: stages.append("policy"))
    assert alert == Alert(
        message_key=alert.message_key, authorized_on="2026-03-04", card_last4="4321",
        amount_cents=-1234, currency="CAD", merchant="Fictional Books",
    )
    # Compatibility key captured by running this fixture against the predecessor parser.
    assert alert.message_key == 'b2f377199e2c1ce1854d3965f1a7c4342e46c60260106763641fc94b25a9cbde'
    assert names == [b"fixture._domainkey.example.invalid."]
    assert stages == ["policy", "resolve"]


def test_exact_replay_collapses_but_equal_signed_alerts_with_other_ids_do_not(signing_keys, fmt):
    private_key, record = signing_keys
    first = _signed(_raw(), private_key)
    equal = _signed(_raw(message_id="<generated-2@example.invalid>"), private_key)
    parse = lambda raw: parse_message(raw, fmt, dns_lookup=_dns(record, []))
    original = parse(first)
    assert original == parse(first) == parse(b"Received: by forwarding.invalid\r\n" + first)
    second = parse(equal)
    assert original.message_key != second.message_key
    assert (original.authorized_on, original.card_last4, original.amount_cents, original.currency, original.merchant) == (
        second.authorized_on, second.card_last4, second.amount_cents, second.currency, second.merchant
    )


def test_signed_plain_alternative_ignores_html_and_refuses_attachments(signing_keys, fmt):
    message = EmailMessage(policy=policy.SMTP)
    message['From'], message['Subject'], message['Message-ID'] = SENDER, SUBJECT, MESSAGE_ID
    message['To'] = RECIPIENT
    message.set_content(BODY, cte='base64')
    message.add_alternative('<img src="https://example.invalid/a">Different merchant', subtype='html')
    private, record = signing_keys
    raw = _signed(message.as_bytes(), private)
    actual = parse_message(raw, fmt, dns_lookup=_dns(record, []))
    assert (actual.merchant, actual.amount_cents) == ('Fictional Books', -1234)
    _assert_rejected(raw.replace(b'Different merchant', b'Different merchant!'), fmt, 'unauthenticated')
    next(message.iter_parts())['Content-Disposition'] = 'attachment; filename="original.txt"'
    _assert_rejected(_signed(message.as_bytes(), private), fmt, 'unsupported_format', _dns(record, []))


def test_rogers_html_requires_signed_evidence_and_not_the_relay_message_id(signing_keys):
    from app.banking.rogers_mailbox import EmailAlertIntake

    private, record = signing_keys
    issuer = 'rogersbank.com'
    sender = 'fixture@' + issuer
    intake = EmailAlertIntake.model_validate({
        'transport': 'imap', 'kind': 'card_purchase', 'host': 'imap.example.invalid',
        'username': 'fixture', 'password': 'generated fixture',
        'format': {'profile': 'rogers_html_purchase_v1', 'sender': sender,
                   'recipient': RECIPIENT, 'subject': SUBJECT, 'signing_domain': issuer},
    })
    message = EmailMessage(policy=policy.SMTP)
    message['From'], message['To'], message['Subject'] = sender, RECIPIENT, SUBJECT
    message['Message-ID'], message['Date'] = MESSAGE_ID, 'Thu, 05 Mar 2026 01:00:00 +0000'
    message.set_content('<html><head><title>Ignored</title></head><body><p>$12.34 on March 4, 2026 '
                        'on your credit card ending <b>4321</b>. Details: Fictional &amp; Co.</p>'
                        '<p><a href="https://example.invalid/ignored">Fixture footer</a></p></body></html>', subtype='html')
    signed_headers = HTML_SIGNED_HEADERS
    raw = _signed(message.as_bytes(), private, headers=signed_headers, domain=issuer)
    parse = lambda data: parse_message(data, intake.format, dns_lookup=_dns(record, []))
    first = parse(raw)
    assert first.message_key == '5b62dde303309f11d2385d9e49e984415f5ceb60272bcc18ec524712607d788d'
    assert (first.authorized_on, first.card_last4, first.amount_cents, first.currency, first.merchant) == (
        '2026-03-04', '4321', -1234, 'CAD', 'Fictional & Co')
    rewritten = raw.replace(MESSAGE_ID.encode(), b'<relay@example.invalid>')
    assert parse(b'Received: by relay.invalid\r\n' + rewritten) == first
    message.replace_header('Date', 'Thu, 05 Mar 2026 01:00:01 +0000')
    second = _signed(message.as_bytes(), private, headers=signed_headers, domain=issuer)
    assert parse(second).message_key != first.message_key
    with pytest.raises(MessageRejected, match='unauthenticated'):
        parse(raw.replace(b'4321', b'0123'))
    with pytest.raises(MessageRejected, match='unauthenticated'):
        parse(_signed(message.as_bytes(), private, headers=tuple(h for h in signed_headers if h != b'date'),
                      domain=issuer))
    message.replace_header('To', 'second@example.invalid')
    with pytest.raises(MessageRejected, match='untrusted_recipient'):
        parse(_signed(message.as_bytes(), private, headers=signed_headers, domain=issuer))
    with pytest.raises(MessageRejected, match='unauthenticated'):
        parse_message(raw, AlertFormat(sender=sender, recipient=RECIPIENT, signing_domain=issuer,
                                       subject=SUBJECT, body_pattern=PATTERN), dns_lookup=_dns(record, []))


@pytest.mark.parametrize('separator', ['</p><p>', ' '])
def test_rogers_html_rejects_conflicting_signed_purchase_summaries(signing_keys, separator):
    from app.banking.rogers_message import RogersHtmlAlertFormat

    private, record = signing_keys
    issuer = 'rogersbank.com'
    sender = 'fixture@' + issuer
    fmt = RogersHtmlAlertFormat(profile='rogers_html_purchase_v1', sender=sender, recipient=RECIPIENT,
                                signing_domain=issuer, subject=SUBJECT)
    message = EmailMessage(policy=policy.SMTP)
    message['From'], message['To'], message['Subject'] = sender, RECIPIENT, SUBJECT
    message['Date'] = 'Thu, 05 Mar 2026 01:00:00 +0000'
    message.set_content('<html><body><p>$12.34 on March 4, 2026 on your credit card ending 4321. '
                        f'Details: Fictional Books.{separator}$56.78 on March 4, 2026 on your credit card ending '
                        '0123. Details: Fictional Cafe.</p></body></html>', subtype='html')
    headers = tuple(h for h in SIGNED_HEADERS if h != b'message-id') + (b'date',)
    _assert_rejected(_signed(message.as_bytes(), private, headers=headers, domain=issuer),
                     fmt, 'unsupported_format', _dns(record, []))


def test_message_key_is_scoped_by_verified_sender(signing_keys, fmt):
    private_key, record = signing_keys
    another_sender = "fixture-other@example.invalid"
    other_fmt = AlertFormat(**(fmt.model_dump() | {"sender": another_sender}))
    first = parse_message(_signed(_raw(), private_key), fmt, dns_lookup=_dns(record, []))
    second = parse_message(
        _signed(_raw(sender=another_sender), private_key), other_fmt, dns_lookup=_dns(record, [])
    )
    assert first.message_key != second.message_key


def _never_lookup(*args, **kwargs):
    pytest.fail("no DNS request is authorized for this input")


def _assert_rejected(raw, fmt, code, dns_lookup=_never_lookup):
    with pytest.raises(MessageRejected) as error:
        parse_message(raw, fmt, dns_lookup=dns_lookup)
    assert error.value.code == str(error.value) == code


def test_spoofed_authentication_results_is_not_a_signature(fmt):
    spoof = b"Authentication-Results: relay.invalid; dkim=pass header.d=example.invalid\r\n"
    _assert_rejected(spoof + _raw(), fmt, "unauthenticated")


def test_signed_original_recipient_not_forwarding_destination(signing_keys, fmt):
    private, record = signing_keys
    other = _signed(_raw(recipient='other@example.invalid'), private)
    _assert_rejected(b'Resent-To: original@example.invalid\r\n' + other, fmt, 'untrusted_recipient', _dns(record, []))


def test_inline_manual_forward_is_not_the_signed_original(signing_keys, fmt):
    quoted = "Forwarded original:\n" + _signed(_raw(), signing_keys[0]).decode("ascii")
    _assert_rejected(_raw(quoted), fmt, "unauthenticated")


def test_mailbox_and_domain_are_exact(signing_keys, fmt):
    private_key, _ = signing_keys
    wrong_sender = _signed(_raw(sender="Alerts@example.invalid"), private_key)
    _assert_rejected(wrong_sender, fmt, "untrusted_sender")
    wrong_domain = _signed(_raw(), private_key, domain="sub.example.invalid")
    _assert_rejected(wrong_domain, fmt, "unauthenticated")


def test_recursive_malformed_from_fails_closed(fmt):
    raw = _raw().replace(b"Synthetic Alerts <", b"(" * 650 + b"\r\n " + b"(" * 650 + b"<")
    _assert_rejected(raw, fmt, "untrusted_sender")


@pytest.mark.parametrize("header", SIGNED_HEADERS[1:])
def test_all_consumed_present_headers_must_be_in_the_valid_signature(signing_keys, fmt, header):
    covered = tuple(name for name in SIGNED_HEADERS if name != header)
    _assert_rejected(_signed(_raw(), signing_keys[0], headers=covered), fmt, "unauthenticated")


def test_signatures_cannot_combine_domain_and_header_authority(signing_keys, fmt):
    raw = _raw()
    private_key, _ = signing_keys
    covers_headers = _signed(raw, private_key, domain="relay.invalid")[:-len(raw)]
    correct_domain = _signed(raw, private_key, headers=(b"from", b"subject"))
    _assert_rejected(covers_headers + correct_domain, fmt, "unauthenticated")


@pytest.mark.parametrize("header,code", [
    (b"fRoM: alerts@example.invalid", "untrusted_sender"),
    (b"To: other@example.invalid", "untrusted_recipient"),
    (b"subject: Synthetic purchase alert", "unsupported_format"),
    (b"message-id: <alternate@example.invalid>", "unsupported_format"),
    (b"content-type: text/plain", "unsupported_format"),
    (b"content-transfer-encoding: base64", "unsupported_format"),
    (b"mime-version: 1.0", "unsupported_format"),
])
def test_duplicate_critical_headers_are_rejected_even_when_original_is_signed(signing_keys, fmt, header, code):
    _assert_rejected(header + b"\r\n" + _signed(_raw(), signing_keys[0]), fmt, code)


def test_tampered_body_and_signed_message_id_are_rejected(signing_keys, fmt):
    private_key, record = signing_keys
    raw = _signed(_raw(), private_key)
    _assert_rejected(raw.replace(b"12.34", b"82.34"), fmt, "unauthenticated")
    _assert_rejected(
        raw.replace(MESSAGE_ID.encode(), b"<alternate@example.invalid>"),
        fmt, "unauthenticated", _dns(record, []),
    )


def test_partial_body_signature_is_rejected_even_without_append(signing_keys, fmt):
    _assert_rejected(_signed(_raw(), signing_keys[0], length=True), fmt, "unauthenticated")


def test_signature_selector_and_candidate_budget_are_bounded(signing_keys, fmt):
    private_key, _ = signing_keys
    raw = _raw()
    _assert_rejected(_signed(raw, private_key, selector=b"bad.name"), fmt, "unauthenticated")
    signed = _signed(raw, private_key)
    signature = signed[:-len(raw)]
    _assert_rejected(signature * 20 + raw, fmt, "unauthenticated")


def test_eligible_second_signature_has_an_independent_guarded_resolution(signing_keys, fmt):
    private_key, record = signing_keys
    raw = _raw()
    first = _signed(raw, private_key, selector=b"missing")[:-len(raw)]
    calls = []

    def lookup(name, *, timeout):
        calls.append(name)
        if name.startswith(b"missing."):
            raise dns.exception.Timeout
        return record

    alert = parse_message(
        first + _signed(raw, private_key), fmt,
        dns_lookup=lookup, check_allowed=lambda: calls.append("guard"),
    )
    assert alert.amount_cents == -1234
    assert calls == ["guard", b"missing._domainkey.example.invalid.",
                     "guard", b"fixture._domainkey.example.invalid."]


def test_resolver_timeout_is_retryable_and_content_free(signing_keys, fmt, monkeypatch):
    now = 100.0

    def unavailable(name, *, timeout):
        nonlocal now
        assert timeout == rogers_message._DNS_TIMEOUT
        now += timeout
        raise dns.exception.Timeout("synthetic resolver text not for display")

    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(MessageRetry, match="^dns_unavailable$"):
        parse_message(_signed(_raw(), signing_keys[0]), fmt, dns_lookup=unavailable, deadline=116.0)


def test_injected_dns_gets_remaining_poll_budget_for_each_selector(signing_keys, fmt, monkeypatch):
    private_key, record = signing_keys
    raw = _raw()
    first = _signed(raw, private_key, selector=b"missing")[:-len(raw)]
    now = 100.0
    calls = []

    def check():
        nonlocal now
        calls.append("guard")
        now += 0.0625

    def lookup(name, *, timeout):
        nonlocal now
        calls.append((name, timeout))
        if name.startswith(b"missing."):
            now += 0.125
            raise dns.exception.Timeout
        return record

    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: now))
    alert = parse_message(
        first + _signed(raw, private_key), fmt, dns_lookup=lookup, check_allowed=check, deadline=100.5,
    )
    assert alert.amount_cents == -1234
    assert calls == ["guard", (b"missing._domainkey.example.invalid.", 0.4375),
                     "guard", (b"fixture._domainkey.example.invalid.", 0.25)]


@pytest.mark.parametrize("system", [False, True], ids=["injected", "system"])
def test_expired_poll_does_not_dispatch_dns(signing_keys, fmt, monkeypatch, system):
    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(rogers_message.dns.resolver, "Resolver", _never_lookup)
    with pytest.raises(TimeoutError):
        parse_message(_signed(_raw(), signing_keys[0]), fmt,
                      dns_lookup=None if system else _never_lookup, deadline=100.0)


@pytest.mark.parametrize("system", [False, True], ids=["injected", "system"])
@pytest.mark.parametrize("has_answer", [False, True], ids=["resolver-timeout", "late-answer"])
def test_dns_poll_expiry_is_not_a_selector_result(signing_keys, fmt, monkeypatch, system, has_answer):
    private_key, record = signing_keys
    now = 100.0
    calls = []

    def lookup(name, *, timeout):
        nonlocal now
        calls.append(timeout)
        now += timeout
        if not has_answer:
            raise dns.exception.Timeout
        return record

    def udp(request, address, *, timeout, raise_on_truncation):
        return _txt_response(request, lookup(request.question[0].name, timeout=timeout))

    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(rogers_message.dns.resolver, "Resolver", lambda: SimpleNamespace(nameservers=["192.0.2.1"]))
    monkeypatch.setattr(rogers_message.dns.query, "udp", udp)
    monkeypatch.setattr(rogers_message.dns.query, "tcp", _never_lookup)
    with pytest.raises(TimeoutError):
        parse_message(_signed(_raw(), private_key), fmt, dns_lookup=None if system else lookup, deadline=100.25)
    assert calls == [0.25]


@pytest.mark.parametrize("service", [b"email:other", b"other : email", b"other:*", b"other:\r\n\temail"])
def test_dkim_key_service_list_allows_email_or_wildcard(signing_keys, fmt, service):
    private_key, record = signing_keys
    alert = parse_message(_signed(_raw(), private_key), fmt, dns_lookup=_dns(record + b"; s=" + service, []))
    assert alert.amount_cents == -1234


@pytest.mark.parametrize("service", [b"tlsrpt:other", b"emails:other", b"email::other", b"other:\nemail"])
def test_dkim_key_service_list_does_not_allow_unrelated_or_invalid_services(signing_keys, fmt, service):
    private_key, record = signing_keys
    _assert_rejected(_signed(_raw(), private_key), fmt, "unauthenticated", _dns(record + b"; s=" + service, []))


def test_dkim_library_errors_do_not_log_message_or_key_material(signing_keys, fmt, caplog):
    caplog.set_level("DEBUG")
    raw = _signed(_raw(), signing_keys[0])
    _assert_rejected(raw, fmt, "unauthenticated", _dns(b"v=DKIM1; k=rsa; p=QUJDRA==", []))
    assert not caplog.records


@pytest.mark.parametrize("withdrawal", [TimeoutError, MessageRetry])
def test_policy_withdrawal_is_never_reclassified(signing_keys, fmt, withdrawal):
    stopped = withdrawal()

    def check():
        raise stopped

    with pytest.raises(withdrawal) as error:
        parse_message(_signed(_raw(), signing_keys[0]), fmt, dns_lookup=_never_lookup, check_allowed=check,
                      deadline=rogers_message.time.monotonic() + 10)
    assert error.value is stopped


def _txt_response(request, record):
    response = dns.message.make_response(request)
    chunks = [f'"{record[i:i + 200].decode("ascii")}"' for i in range(0, len(record), 200)]
    response.answer.append(dns.rrset.from_text(request.question[0].name, 60, "IN", "TXT", " ".join(chunks)))
    return dns.message.from_wire(response.to_wire())


@pytest.mark.parametrize("withdrawn", [False, True])
def test_system_dns_checks_policy_again_before_tcp_fallback(signing_keys, fmt, monkeypatch, withdrawn):
    private_key, record = signing_keys
    calls = []
    stopped = TimeoutError()

    def check():
        calls.append("guard")
        if withdrawn and calls == ["guard", "udp", "guard"]:
            raise stopped

    def udp(request, address, *, timeout, raise_on_truncation):
        calls.append("udp")
        request = dns.message.from_wire(request.to_wire())
        assert request.question[0].name.to_text() == "fixture._domainkey.example.invalid."
        assert address == "192.0.2.1" and raise_on_truncation and timeout > 0
        raise dns.message.Truncated

    def tcp(request, address, *, timeout):
        calls.append("tcp")
        assert address == "192.0.2.1" and timeout > 0
        return _txt_response(request, record)

    class Resolver:
        nameservers = ["192.0.2.1"]

    monkeypatch.setattr(rogers_message.dns.resolver, "Resolver", Resolver)
    monkeypatch.setattr(rogers_message.dns.query, "udp", udp)
    monkeypatch.setattr(rogers_message.dns.query, "tcp", tcp)
    raw = _signed(_raw(), private_key)
    if withdrawn:
        with pytest.raises(TimeoutError) as error:
            parse_message(raw, fmt, check_allowed=check)
        assert error.value is stopped
        assert calls == ["guard", "udp", "guard"]
    else:
        assert parse_message(raw, fmt, check_allowed=check).amount_cents == -1234
        assert calls == ["guard", "udp", "guard", "tcp"]


@pytest.mark.parametrize("failure", ["udp_timeout", "tcp_timeout", "servfail"])
@pytest.mark.parametrize("poll_budget", [None, 0.25, 16.0], ids=["local", "poll-cap", "local-cap"])
def test_system_dns_uses_healthy_secondary_within_shared_budget(signing_keys, fmt, monkeypatch, failure, poll_budget):
    private_key, record = signing_keys
    primary, secondary = "192.0.2.1", "192.0.2.2"
    budget = min(rogers_message._DNS_TIMEOUT, poll_budget) if poll_budget is not None else rogers_message._DNS_TIMEOUT
    now = 100.0
    deadline = None if poll_budget is None else now + poll_budget
    calls = []

    def udp(request, address, *, timeout, raise_on_truncation):
        nonlocal now
        calls.append(("udp", address, timeout))
        assert request.question[0].name.to_text() == "fixture._domainkey.example.invalid."
        assert raise_on_truncation
        if address == secondary:
            return _txt_response(request, record)
        assert address == primary
        if failure == "servfail":
            response = dns.message.make_response(request)
            response.set_rcode(dns.rcode.SERVFAIL)
            return response
        if failure == "tcp_timeout":
            now += budget / 8
            raise dns.message.Truncated
        now += timeout
        raise dns.exception.Timeout

    def tcp(request, address, *, timeout):
        nonlocal now
        assert failure == "tcp_timeout" and address == primary
        calls.append(("tcp", address, timeout))
        now += timeout
        raise dns.exception.Timeout

    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(rogers_message.dns.resolver, "Resolver", lambda: SimpleNamespace(nameservers=[primary, secondary]))
    monkeypatch.setattr(rogers_message.dns.query, "udp", udp)
    monkeypatch.setattr(rogers_message.dns.query, "tcp", tcp)
    alert = parse_message(_signed(_raw(), private_key), fmt, check_allowed=lambda: calls.append("guard"),
                          deadline=deadline)
    assert alert.amount_cents == -1234
    tcp_attempt = ["guard", ("tcp", primary, budget * 3 / 8)] if failure == "tcp_timeout" else []
    secondary_budget = budget if failure == "servfail" else budget / 2
    assert calls == ["guard", ("udp", primary, budget / 2), *tcp_attempt, "guard", ("udp", secondary, secondary_budget)]


def test_system_dns_does_not_send_to_secondary_after_consent_withdrawal(signing_keys, fmt, monkeypatch):
    primary, secondary = "192.0.2.1", "192.0.2.2"
    now = 0.0
    calls = []
    stopped = TimeoutError()

    def check():
        calls.append("guard")
        if now:
            raise stopped

    def udp(request, address, *, timeout, raise_on_truncation):
        nonlocal now
        assert address == primary
        calls.append(address)
        now += timeout
        raise dns.exception.Timeout

    monkeypatch.setattr(rogers_message, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(rogers_message.dns.resolver, "Resolver", lambda: SimpleNamespace(nameservers=[primary, secondary]))
    monkeypatch.setattr(rogers_message.dns.query, "udp", udp)
    monkeypatch.setattr(rogers_message.dns.query, "tcp", _never_lookup)
    with pytest.raises(TimeoutError) as error:
        parse_message(_signed(_raw(), signing_keys[0]), fmt, check_allowed=check)
    assert error.value is stopped
    assert calls == ["guard", primary, "guard"]


@pytest.mark.parametrize("cte", ["7bit", "base64", "quoted-printable", "8bit"])
def test_supported_signed_plaintext_encodings_parse_identically(signing_keys, fmt, cte):
    private_key, record = signing_keys
    body = BODY if cte == "7bit" else BODY.replace("Fictional Books", "Librairie fictive Montréal")
    alert = parse_message(_signed(_raw(body, cte=cte), private_key), fmt, dns_lookup=_dns(record, []))
    assert alert.merchant == ("Fictional Books" if cte == "7bit" else "Librairie fictive Montréal")


def test_signed_canonical_whitespace_not_wire_whitespace_drives_the_pattern(signing_keys, fmt):
    private_key, record = signing_keys
    raw = _signed(_raw(), private_key, canonicalize=(b"relaxed", b"relaxed"))
    equivalent = raw.replace(b"purchase alert", b"purchase \t alert").replace(b"Fictional Books", b"Fictional\t Books")
    assert parse_message(raw, fmt, dns_lookup=_dns(record, [])) == parse_message(
        equivalent, fmt, dns_lookup=_dns(record, [])
    )


@pytest.mark.parametrize("transform", [
    lambda raw: raw.replace(b"text/plain", b"text/html"),
    lambda raw: raw.replace(b"text/plain", b"message/rfc822"),
    lambda raw: raw.replace(b"text/plain", b"multipart/mixed"),
    lambda raw: raw.replace(b"charset=\"utf-8\"", b"charset=\"utf-8\"; charset=\"us-ascii\""),
    lambda raw: raw.replace(b"7bit", b"base64"),
    lambda raw: raw.replace(b"7bit", b"quoted-printable").replace(b"Fictional", b"Fictional=QZ"),
    lambda raw: b"Content-Disposition: attachment; filename=fixture.txt\r\n" + raw,
])
def test_signed_but_unsupported_or_malformed_mime_is_not_extracted(signing_keys, fmt, transform):
    private_key, record = signing_keys
    raw = _raw()
    modified = transform(raw)
    assert modified != raw
    signed = _signed(modified, private_key, headers=SIGNED_HEADERS + (b"content-disposition",))
    _assert_rejected(signed, fmt, "unsupported_format", _dns(record, []))


@pytest.mark.parametrize("before,after", [
    ("2026-03-04", "2026-02-30"), ("2026-03-04", "20260304"),
    ("12.34", "0.00"), ("12.34", "-12.34"), ("12.34", "12.345"), ("12.34", "1,2.34"),
    ("4321", "４３２１"), ("CAD", "$"), ("Fictional Books", " "), ("Fictional Books", "A\u202eB"),
    ("Authorized: 2026-03-04", "Authorized: 2026-03-04\nDeclined"),
])
def test_independent_field_validation_and_fullmatch_reject_ambiguous_alerts(signing_keys, fmt, before, after):
    private_key, record = signing_keys
    raw = _signed(_raw(BODY.replace(before, after)), private_key)
    _assert_rejected(raw, fmt, "unsupported_format", _dns(record, []))


def test_signed_subject_must_be_exact(signing_keys, fmt):
    private_key, record = signing_keys
    raw = _signed(_raw(subject="Synthetic declined alert"), private_key)
    _assert_rejected(raw, fmt, "unsupported_format", _dns(record, []))


def test_named_fields_cannot_capture_multiple_values(signing_keys, fmt):
    private_key, record = signing_keys
    repeat = PATTERN.replace(r"(?P<card_last4>[^\n]+)", r"(?P<card_last4>[0-9]{4}) (?P<card_last4>[0-9]{4})")
    fmt = AlertFormat(**(fmt.model_dump() | {"body_pattern": repeat}))
    raw = _signed(_raw(BODY.replace("4321", "4321 9876")), private_key)
    _assert_rejected(raw, fmt, "unsupported_format", _dns(record, []))


def test_pattern_backtracking_is_bounded(signing_keys, fmt):
    private_key, record = signing_keys
    pathological = PATTERN.replace(r"(?P<merchant>[^\n]+)", r"(?P<merchant>(?:a|aa)+b)")
    fmt = AlertFormat(**(fmt.model_dump() | {"body_pattern": pathological}))
    raw = _signed(_raw(BODY.replace("Fictional Books", "a" * 120)), private_key)
    _assert_rejected(raw, fmt, "unsupported_format", _dns(record, []))


def test_message_byte_limit_precedes_parsing_and_egress(fmt):
    raw = b"x" * (MAX_MESSAGE_BYTES + 1)
    _assert_rejected(raw, fmt, "message_too_large")


def test_strict_frozen_format_and_frozen_alert(signing_keys, fmt):
    private_key, record = signing_keys
    with pytest.raises(ValidationError, match="string_type"):
        AlertFormat(**(fmt.model_dump() | {"subject": b"not a string"}))
    with pytest.raises(ValidationError, match="five named alert fields"):
        AlertFormat(**(fmt.model_dump() | {"body_pattern": r"(?P<other>.+)"}))
    with pytest.raises(ValidationError, match="frozen_instance"):
        fmt.subject = "replacement"
    result = parse_message(_signed(_raw(), private_key), fmt, dns_lookup=_dns(record, []))
    with pytest.raises(FrozenInstanceError):
        setattr(result, "currency", "USD")
