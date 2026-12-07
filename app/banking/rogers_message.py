"""Authenticate an intact issuer message before extracting purchase-alert evidence."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import quopri
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timezone
from email.errors import HeaderParseError
from email.headerregistry import AddressHeader, BaseHeader, ContentTypeHeader
from email.message import Message
from email.parser import BytesHeaderParser
from email.policy import default
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import ClassVar, Literal, Protocol, cast

import dkim
import dns.exception
import dns.message
import dns.query
import dns.rcode
import dns.resolver
import regex
from dkim.canonicalization import CanonicalizationPolicy, InvalidCanonicalizationPolicyError
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

MAX_MESSAGE_BYTES = 256 * 1024
_MAX_HEADER_BYTES = 32 * 1024
_MAX_BODY_BYTES = 32 * 1024
_MAX_HEADERS = 128
_MAX_CRITICAL_HEADER_BYTES = 2048
_MAX_SIGNATURES = 5
_MAX_SIGNATURE_BYTES = 4096
_MAX_KEY_BYTES = 2048
_MAX_TEMPLATE_LINES = 32
_MAX_TEMPLATE_LINE_CHARS = 512
_DNS_TIMEOUT = 2.0
_MATCH_TIMEOUT = 0.05

_REQUIRED_HEADERS = {b"from", b"to", b"subject", b"message-id"}
_MIME_HEADERS = {b"mime-version", b"content-type", b"content-transfer-encoding", b"content-disposition"}
_FIELDS = {"card_last4", "amount", "currency", "merchant", "authorized_on"}
_DOT_ATOM = r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_DOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
_SELECTOR = re.compile(_LABEL.encode("ascii"))
_SERVICE_TYPE = re.compile(
    rb"[ \t]*(?:\r\n[ \t]+)?(\*|[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?)[ \t]*(?:\r\n[ \t]+)?"
)
_MESSAGE_ID = re.compile(rf"<{_DOT_ATOM}@{_DOT_ATOM}>")
_HEADER_START = re.compile(rb"[\x21-\x39\x3b-\x7e]+:")
_AMOUNT = re.compile(r"(0|[1-9][0-9]{0,11}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,3})\.([0-9]{2})")
_PLACEHOLDER_LINE = re.compile(r'([^{}]*)\{([a-z0-9_]+)\}([^{}]*)')
# dkimpy diagnostics can contain signature fields and even rejected message data.
_QUIET_DKIM = logging.Logger(__name__, level=logging.CRITICAL + 1)

RejectCode = Literal["untrusted_sender", "untrusted_recipient", "unauthenticated", "unsupported_format", "message_too_large"]


class MessageRejected(ValueError):
    def __init__(self, code: RejectCode):
        self.code = code
        super().__init__(code)


class MessageRetry(RuntimeError):
    """A transient DNS failure prevented authentication; the message can be retried."""

    code = "dns_unavailable"

    def __init__(self):
        super().__init__(self.code)


class _LookupRetry(MessageRetry):
    """A selector lookup failed; unlike policy errors, other signatures may still verify."""


class DNSLookup(Protocol):
    def __call__(self, name: bytes, *, timeout: float) -> bytes | None: ...


class _PurchaseFormat(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)

    sender: str = Field(min_length=3, max_length=254)
    recipient: str = Field(min_length=3, max_length=254)
    signing_domain: str = Field(min_length=3, max_length=253)
    subject: str = Field(min_length=1, max_length=512)

    @field_validator("sender", "recipient")
    @classmethod
    def _valid_address(cls, address: str) -> str:
        local, separator, domain = address.rpartition("@")
        if not separator or len(local) > 64 or not re.fullmatch(_DOT_ATOM, local) or not _DOMAIN.fullmatch(domain):
            raise ValueError("expected a single ASCII addr-spec")
        return address

    @field_validator("signing_domain")
    @classmethod
    def _valid_domain(cls, domain: str) -> str:
        if not _DOMAIN.fullmatch(domain):
            raise ValueError("expected a fully qualified ASCII signing domain")
        return domain

    @field_validator("subject")
    @classmethod
    def _valid_subject(cls, subject: str) -> str:
        if subject != subject.strip() or not subject.isprintable():
            raise ValueError("expected an exact printable subject")
        return subject


class _PatternPurchaseFormat(_PurchaseFormat):
    _pattern: regex.Pattern = PrivateAttr()


class AlertFormat(_PatternPurchaseFormat):
    """Default strict plain-text format."""

    body_pattern: str = Field(min_length=1, max_length=2048)

    @model_validator(mode='after')
    def _compile(self):
        try:
            pattern = regex.compile(self.body_pattern, flags=regex.VERSION1)
        except (regex.error, OverflowError, RecursionError):
            raise ValueError("invalid alert body pattern") from None
        if pattern.groupindex.keys() != _FIELDS or pattern.groups != len(_FIELDS):
            raise ValueError('expected exactly the five named alert fields; use non-capturing helper groups')
        self._pattern = pattern
        return self


class RogersHtmlAlertFormat(_PatternPurchaseFormat):
    """Opt-in adapter for the issuer's English HTML purchase alerts."""

    profile: Literal['rogers_html_purchase_v1']
    _body_pattern: ClassVar[regex.Pattern] = regex.compile(
        r'\$ ?(?P<amount>[0-9][0-9,.]*\.[0-9]{2}) on (?P<authorized_on>[A-Za-z]+ [0-9]{1,2},? [0-9]{4}) '
        r'on your credit card ending (?:in )?[*xX•● -]*(?P<card_last4>[0-9]{4})\.\s+Details: '
        r'(?P<merchant>[^\n]{1,160}?)\.(?:\n[^\n]*)*', flags=regex.VERSION1,
    )

    @model_validator(mode='after')
    def _issuer(self):
        if self.signing_domain != 'rogersbank.com' or self.sender.rsplit('@', 1)[1].lower() != 'rogersbank.com':
            raise ValueError('Rogers HTML requires the Rogers Bank issuer domain')
        if (not re.search(r'\bpurchase\b', self.subject, re.I) or
                re.search(r'\b(?:declin\w*|fraud|refund\w*|fail\w*)\b', self.subject, re.I)):
            raise ValueError('Rogers HTML requires a positive purchase subject')
        self._pattern = self._body_pattern
        return self


class ConfiguredHtmlAlertFormat(_PurchaseFormat):
    """Opt-in signed HTML purchase alerts with a literal whole-text template."""

    profile: Literal['html_purchase_template_v1']
    template_revision: int = Field(ge=1, le=2_147_483_647)
    body_template: str = Field(min_length=1, max_length=4096, repr=False)
    _lines: tuple[tuple[str, str | None, str], ...] = PrivateAttr()

    @model_validator(mode='after')
    def _compile(self):
        if _has_text_controls(self.body_template):
            raise ValueError('invalid HTML template text')
        lines = _normalized_lines(self.body_template)
        if len(lines) > _MAX_TEMPLATE_LINES or any(
                len(line) > _MAX_TEMPLATE_LINE_CHARS or not line.isprintable() for line in lines):
            raise ValueError('invalid HTML template line budget')
        seen = set()
        compiled = []
        for line in lines:
            if '{' not in line and '}' not in line:
                compiled.append((line, None, ''))
                continue
            match = _PLACEHOLDER_LINE.fullmatch(line)
            if not match:
                raise ValueError('expected at most one placeholder per HTML template line')
            prefix, name, suffix = match.groups()
            if name not in _FIELDS or name in seen:
                raise ValueError('invalid or repeated HTML template field')
            seen.add(name)
            compiled.append((prefix, name, suffix))
        if seen != _FIELDS:
            raise ValueError('expected all five HTML template fields')
        self._lines = tuple(compiled)
        return self


PurchaseAlertFormat = AlertFormat | RogersHtmlAlertFormat | ConfiguredHtmlAlertFormat


@dataclass(frozen=True, slots=True)
class Alert:
    message_key: str
    authorized_on: str
    card_last4: str
    amount_cents: int
    currency: str
    merchant: str


def _read_wire(raw: bytes) -> dkim.DKIM:
    if len(raw) > MAX_MESSAGE_BYTES:
        raise MessageRejected("message_too_large")
    wire = raw.replace(b"\r\n", b"\n")
    head, separator, body = wire.partition(b"\n\n")
    if not separator or not head or len(head) > _MAX_HEADER_BYTES or b"\r" in wire:
        raise MessageRejected("unsupported_format")
    lines = head.split(b"\n")
    if lines[0].startswith((b" ", b"\t")) or any(
        len(line) > 998
        or re.search(rb"[\x00-\x08\x0b-\x1f\x7f]", line)
        or not (line.startswith((b" ", b"\t")) or _HEADER_START.match(line))
        for line in lines
    ):
        raise MessageRejected("unsupported_format")
    if any(len(line) > 998 for line in body.split(b"\n")):
        raise MessageRejected("unsupported_format")
    message = dkim.DKIM(wire, timeout=_DNS_TIMEOUT, logger=_QUIET_DKIM)
    if len(message.headers) > _MAX_HEADERS:
        raise MessageRejected("unsupported_format")
    return message


def _critical(name: bytes) -> bool:
    return name in _REQUIRED_HEADERS or name == b"mime-version" or name.startswith(b"content-")


def _header_view(headers: list[tuple[bytes, bytes]], names: set[bytes] | None = None) -> Message:
    # Feed the email parser only the specific headers consumed here. Trace and
    # relay assertions, including Authentication-Results, are never authority.
    return BytesHeaderParser(policy=default).parsebytes(
        b"".join(name + b":" + value for name, value in headers
                 if (name.lower() in names if names is not None else _critical(name.lower()))) + b"\r\n"
    )


def _check_address(headers: Message, header: str, expected: str, code: RejectCode) -> None:
    try:
        field = cast(AddressHeader | None, headers.get(header))
    except (HeaderParseError, ValueError, IndexError, RecursionError):
        raise MessageRejected(code) from None
    if (field is None or cast(BaseHeader, field).defects or len(field.groups) != 1
            or field.groups[0].display_name is not None or len(field.addresses) != 1
            or field.addresses[0].addr_spec != expected):
        raise MessageRejected(code)


def _system_dns(name: bytes, *, deadline: float, check_allowed: Callable[[], None]) -> bytes | None:
    """Try system-configured recursive servers within one TXT lookup deadline."""
    try:
        addresses = dns.resolver.Resolver().nameservers
        request = dns.message.make_query(name.decode("ascii"), "TXT")
    except (dns.exception.DNSException, OSError, ValueError):
        raise _LookupRetry() from None

    for index, address in enumerate(addresses):
        now = time.monotonic()
        if now >= deadline:
            break
        # Reserve a fair share for every remaining server. UDP and TCP share
        # this server's slice, and unused time goes to the remaining servers.
        attempt_deadline = now + (deadline - now) / (len(addresses) - index)
        # Policy failures must propagate, even if shaped like transport errors.
        check_allowed()
        remaining = attempt_deadline - time.monotonic()
        if remaining <= 0:
            continue
        try:
            response = dns.query.udp(request, address, timeout=remaining, raise_on_truncation=True)
        except dns.message.Truncated:
            if time.monotonic() >= attempt_deadline:
                continue
            check_allowed()
            remaining = attempt_deadline - time.monotonic()
            if remaining <= 0:
                continue
            try:
                response = dns.query.tcp(request, address, timeout=remaining)
            except (dns.exception.DNSException, OSError):
                continue
        except (dns.exception.DNSException, OSError):
            continue

        rcode = response.rcode()
        if rcode == dns.rcode.NXDOMAIN:
            return None
        if rcode != dns.rcode.NOERROR:
            continue
        try:
            answer = response.resolve_chaining().answer
        except dns.exception.DNSException:
            continue
        if answer is None or len(answer) != 1:
            return None
        return b"".join(next(iter(answer)).strings)

    raise _LookupRetry()


def _lookup_key(
    name: bytes,
    dns_lookup: DNSLookup | None,
    check_allowed: Callable[[], None],
    *,
    deadline: float | None,
) -> bytes | None:
    if dns_lookup is not None:
        check_allowed()  # Outside exception handling, including TimeoutError-shaped policy withdrawal.
    now = time.monotonic()
    if deadline is not None and now >= deadline:
        raise TimeoutError
    if dns_lookup is None:
        cutoff = now + _DNS_TIMEOUT
        if deadline is not None:
            cutoff = min(cutoff, deadline)
        return _system_dns(name, deadline=cutoff, check_allowed=check_allowed)
    timeout = _DNS_TIMEOUT if deadline is None else min(_DNS_TIMEOUT, deadline - now)
    try:
        return dns_lookup(name, timeout=timeout)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return None
    except (MessageRetry, dns.exception.DNSException, OSError):
        raise _LookupRetry() from None


def _email_key(record: bytes | None) -> bytes | None:
    if not record or len(record) > _MAX_KEY_BYTES:
        return None
    try:
        tags = dkim.parse_tag_value(record)
    except dkim.InvalidTagValueList:
        return None
    if not (
        bool(tags.get(b"p"))
        and tags.get(b"k", b"rsa") == b"rsa"
        and b"sha256" in re.split(rb"\s*:\s*", tags.get(b"h", b"sha256"))
    ):
        return None
    services = [_SERVICE_TYPE.fullmatch(s) for s in tags.get(b"s", b"*").split(b":")]
    if any(s is None for s in services) or not any(s and s[1] in {b"*", b"email"} for s in services):
        return None
    if len(services) == 1:
        return record
    # RFC 6376 permits a service list, but dkimpy accepts only a single type.
    # Project the already-validated list onto this verifier's email service.
    tags[b"s"] = b"email"
    return b"; ".join(name + b"=" + value for name, value in tags.items())


def _authenticated_view(
    message: dkim.DKIM,
    critical_names: set[bytes],
    domain: bytes,
    dns_lookup: DNSLookup | None,
    check_allowed: Callable[[], None],
    *,
    deadline: float | None,
) -> tuple[list[tuple[bytes, bytes]], bytes]:
    count = sum(name.lower() == b"dkim-signature" for name, _ in message.headers)
    if not 1 <= count <= _MAX_SIGNATURES:
        raise MessageRejected("unauthenticated")

    keys: dict[bytes, bytes | None] = {}
    deferred = set()
    for index, value in enumerate(value for name, value in message.headers if name.lower() == b"dkim-signature"):
        if len(value) > _MAX_SIGNATURE_BYTES:
            continue
        try:
            tags, signed, _ = message.verify_headerprep(index)
            if (tags[b"d"] != domain or tags[b"a"] != b"rsa-sha256" or b"l" in tags
                    or not _SELECTOR.fullmatch(tags[b"s"]) or not critical_names.issubset(signed)):
                continue
            # Restrict the optional signing identity to this same domain, not a subdomain.
            if b"i" in tags and tags[b"i"].rsplit(b"@", 1)[-1] != domain:
                continue
            canon = CanonicalizationPolicy.from_c_value(tags.get(b"c"))
            body = canon.canonicalize_body(message.body)
            claimed_hash = base64.b64decode(re.sub(rb"\s+", b"", tags[b"bh"]), validate=True)
            if claimed_hash != hashlib.sha256(body).digest():
                continue
        except (dkim.DKIMException, InvalidCanonicalizationPolicyError, ValueError, IndexError):
            continue

        name = tags[b"s"] + b"._domainkey." + domain + b"."
        if len(name) > 254 or name in deferred:
            continue
        if name not in keys:
            try:
                keys[name] = _lookup_key(name, dns_lookup, check_allowed, deadline=deadline)
            except _LookupRetry:
                deferred.add(name)
            # Expiring the poll is not a selector failure, even if the resolver
            # reported a timeout or returned an answer as the budget ran out.
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            if name in deferred:
                continue
        record = _email_key(keys[name])
        if record is None:
            continue
        # Only this candidate's DNS name can use the prefetched TXT record. No
        # transport or policy exception crosses the verifier's exception handlers.
        def public_key(query, *, timeout):
            return record if query == name else None

        try:
            if message.verify(index, dnsfunc=public_key):
                return canon.canonicalize_headers(message.headers), body
        except (dkim.DKIMException, ValueError, IndexError, TypeError):
            continue
    if deferred:
        raise MessageRetry()
    raise MessageRejected("unauthenticated")


def _plain_alternative(body: bytes, boundary: str) -> tuple[Message, bytes]:
    """Accept exactly two signed leaf parts; never decode or render the HTML sibling."""
    if not re.fullmatch(r"[A-Za-z0-9'()+_,./:=? -]{1,70}", boundary) or boundary.endswith(' '):
        raise MessageRejected('unsupported_format')
    marker = re.escape(b'--' + boundary.encode('ascii'))
    delimiters = list(re.finditer(rb'^' + marker + rb'(--)?[ \t]*\r\n', body, flags=re.M))
    if [item[1] for item in delimiters] != [None, None, b'--']:
        raise MessageRejected('unsupported_format')
    parts = []
    for start, end, mime_type in zip(delimiters, delimiters[1:], ('text/plain', 'text/html')):
        part = body[start.end():end.start()].removesuffix(b'\r\n')
        head, sep, payload = part.partition(b'\r\n\r\n')
        if not sep or not head or len(head) > _MAX_CRITICAL_HEADER_BYTES:
            raise MessageRejected('unsupported_format')
        headers = BytesHeaderParser(policy=default).parsebytes(head + b'\r\n\r\n')
        names = [name.lower().encode('ascii') for name in headers.keys()]
        if (len(names) != len(set(names)) or set(names) - (_MIME_HEADERS - {b'content-disposition'})
                or headers.defects or any(cast(BaseHeader, item).defects for item in headers.values())
                or 'Content-Type' not in headers or headers.get_content_type() != mime_type):
            raise MessageRejected('unsupported_format')
        parts.append((headers, payload))
    return parts[0]


def _text(headers: Message, body: bytes) -> str:
    if headers.get("MIME-Version", "1.0") != "1.0" or "Content-Disposition" in headers:
        raise MessageRejected("unsupported_format")
    mime = cast(ContentTypeHeader | None, headers.get("Content-Type"))
    if mime is not None and mime.content_type == 'multipart/alternative':
        if (mime.params.keys() != {'boundary'}
                or headers.get('Content-Transfer-Encoding', '7bit').lower() not in {'7bit', '8bit'}):
            raise MessageRejected('unsupported_format')
        try:
            part, payload = _plain_alternative(body, mime.params['boundary'])
        except (HeaderParseError, ValueError, IndexError, RecursionError):
            raise MessageRejected('unsupported_format') from None
        return _text(part, payload)
    return _decode_leaf(headers, body, mime, 'text/plain')


def _decode_leaf(headers: Message, body: bytes, mime: ContentTypeHeader | None, media_type: str) -> str:
    if mime is not None:
        if mime.content_type != media_type or mime.params.keys() - {"charset"}:
            raise MessageRejected("unsupported_format")
        charset = mime.params.get("charset", "us-ascii").lower()
    else:
        charset = "us-ascii"
    if charset not in {"us-ascii", "utf-8"}:
        raise MessageRejected("unsupported_format")
    encoding = str(headers.get("Content-Transfer-Encoding", "7bit")).strip().lower()
    try:
        if encoding == "base64":
            compact = body.replace(b"\r\n", b"")
            body = base64.b64decode(compact, validate=True)
            if base64.b64encode(body) != compact:
                raise ValueError
        elif encoding == "quoted-printable":
            if (re.search(rb"[^\x09\x0d\x0a\x20-\x7e]|=(?![0-9A-F]{2}|\r\n)|[ \t]\r\n", body)
                    or body.endswith(b"=\r\n")):
                raise ValueError
            body = quopri.decodestring(body)
        elif (encoding not in {"7bit", "8bit"}) or (encoding == "7bit" and not body.isascii()):
            raise ValueError
        if len(body) > _MAX_BODY_BYTES:
            raise ValueError
        text = body.decode(charset).replace("\r\n", "\n").rstrip("\n")
        if not text or any(
            char not in "\n\t" and unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in text
        ):
            raise ValueError
    except ValueError:
        raise MessageRejected("unsupported_format") from None
    return text


_HTML_BLOCKS = frozenset('address article blockquote br div h1 h2 h3 h4 h5 h6 hr li ol p section table td th tr ul'.split())
_HTML_OPAQUE = frozenset('head title style script template iframe object svg math noscript textarea'.split())
_HTML_VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
_ROGERS_CARD_SUMMARY = re.compile(r'\bon\s+your\s+credit\s+card\s+ending\b', re.IGNORECASE)
_MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
           'October', 'November', 'December')


class _InertHTML(HTMLParser):
    """Bounded text projection. Never interpret CSS or load a resource."""

    def __init__(self, *, reject_outside_text: bool):
        super().__init__(convert_charrefs=True)
        self.reject_outside_text = reject_outside_text
        self.text: list[str] = []
        self.opaque: list[str] = []
        self.bodies = 0
        self.in_body = False

    def handle_starttag(self, tag, attrs):
        if self.opaque:
            if tag not in _HTML_VOID:
                self._suppress(tag)
            return
        attributes = dict(attrs)
        if (tag in _HTML_OPAQUE or 'hidden' in attributes or attributes.get('aria-hidden') == 'true'):
            if tag not in _HTML_VOID:
                self._suppress(tag)
            return
        if tag == 'body':
            self.bodies += 1
            self.in_body = True
        if self.in_body and tag in _HTML_BLOCKS:
            self.text.append('\n')

    def _suppress(self, tag):
        if len(self.opaque) >= 128:
            raise ValueError
        self.opaque.append(tag)

    def handle_endtag(self, tag):
        if self.opaque:
            if self.opaque[-1] == tag:
                self.opaque.pop()
            return
        if tag == 'body':
            self.in_body = False
        elif self.in_body and tag in _HTML_BLOCKS:
            self.text.append('\n')

    def handle_data(self, data):
        if self.opaque:
            return
        if self.in_body:
            self.text.append(re.sub(r'[\n\t ]+', ' ', data))
        elif self.reject_outside_text and data.strip():
            raise ValueError


def _has_text_controls(text: str) -> bool:
    return any(c not in '\t\n' and unicodedata.category(c) in {'Cc', 'Cf', 'Zl', 'Zp'} for c in text)


def _normalized_lines(text: str) -> list[str]:
    return [line for part in text.split('\n') if (line := ' '.join(part.split()))]


def _html_text(headers: Message, body: bytes, *, reject_outside_text: bool) -> list[str]:
    mime = cast(ContentTypeHeader | None, headers.get('Content-Type'))
    if (mime is None or headers.get('MIME-Version', '1.0') != '1.0' or 'Content-Disposition' in headers):
        raise MessageRejected('unsupported_format')
    parser = _InertHTML(reject_outside_text=reject_outside_text)
    try:
        parser.feed(_decode_leaf(headers, body, mime, 'text/html'))
        parser.close()
        raw_text = ''.join(parser.text)
        if parser.bodies != 1 or parser.in_body or parser.opaque or _has_text_controls(raw_text):
            raise ValueError
    except (ValueError, AssertionError, RecursionError):
        raise MessageRejected('unsupported_format') from None
    return _normalized_lines(raw_text)


def _template_fields(fmt: ConfiguredHtmlAlertFormat, lines: list[str]) -> dict[str, str]:
    if len(lines) != len(fmt._lines):
        raise MessageRejected('unsupported_format')
    fields = {}
    for line, (prefix, name, suffix) in zip(lines, fmt._lines):
        if name is None:
            if line != prefix:
                raise MessageRejected('unsupported_format')
        else:
            if len(line) <= len(prefix) + len(suffix) or not line.startswith(prefix) or not line.endswith(suffix):
                raise MessageRejected('unsupported_format')
            fields[name] = line[len(prefix):len(line) - len(suffix)]
    return fields


def _rogers_purchase_date(value: str) -> str:
    match = re.fullmatch(r'([A-Za-z]{3,9}) ([0-9]{1,2}),? ([0-9]{4})', value)
    if not match:
        raise MessageRejected('unsupported_format')
    month, day, year = match.groups()
    for index, name in enumerate(_MONTHS, start=1):
        if month.lower() in {name.lower(), name[:3].lower()}:
            try:
                return date(int(year), index, int(day)).isoformat()
            except ValueError:
                break
    raise MessageRejected('unsupported_format')


def _pattern_fields(fmt: _PatternPurchaseFormat, text: str) -> dict[str, str]:
    try:
        match = fmt._pattern.fullmatch(text, timeout=_MATCH_TIMEOUT)
    except TimeoutError:
        raise MessageRejected("unsupported_format") from None
    if not match:
        raise MessageRejected("unsupported_format")
    captures = match.capturesdict()
    if any(len(values) != 1 for values in captures.values()):
        raise MessageRejected("unsupported_format")
    return {name: values[0] for name, values in captures.items()}


def _purchase(fmt: PurchaseAlertFormat, headers: Message, body: bytes) -> Alert:
    try:
        bad_headers = headers.defects or any(cast(BaseHeader, header).defects for header in headers.values())
    except (HeaderParseError, ValueError, IndexError, RecursionError):
        raise MessageRejected("unsupported_format") from None
    if bad_headers:
        raise MessageRejected("unsupported_format")
    if headers.get("Subject") != fmt.subject:
        raise MessageRejected("unsupported_format")
    rogers_html = isinstance(fmt, RogersHtmlAlertFormat)
    if isinstance(fmt, AlertFormat):
        message_id = str(headers["Message-ID"]).strip(" \t")
        if len(message_id) > 254 or not _MESSAGE_ID.fullmatch(message_id):
            raise MessageRejected("unsupported_format")
        identity = f"rogers-alert\0{fmt.sender}\0{fmt.recipient}\0{message_id}"
        fields = _pattern_fields(fmt, _text(headers, body))
    else:
        try:
            sent_at = parsedate_to_datetime(str(headers['Date']))
            if sent_at.tzinfo is None:
                raise ValueError
            sent_at = sent_at.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            raise MessageRejected('unsupported_format') from None
        lines = _html_text(headers, body, reject_outside_text=not rogers_html)
        if isinstance(fmt, RogersHtmlAlertFormat):
            identity = json.dumps(['rogers-html-purchase-v1', fmt.sender, fmt.recipient, fmt.subject,
                                   sent_at.isoformat(), hashlib.sha256(body).hexdigest()], separators=(',', ':'))
            text = '\n'.join(lines)
            # A signature proves who sent the body, not which of two summaries to stage.
            if len(_ROGERS_CARD_SUMMARY.findall(text)) != 1:
                raise MessageRejected('unsupported_format')
            fields = _pattern_fields(fmt, text)
        else:
            fields = _template_fields(fmt, lines)
            mime = cast(ContentTypeHeader, headers['Content-Type'])  # Required by the HTML leaf parser.
            # Bind the canonical body and the signed inputs to interpreting it,
            # not template text, revision, captured values, or delivery metadata.
            identity = json.dumps([
                fmt.profile, fmt.signing_domain, fmt.sender, fmt.recipient, fmt.subject, sent_at.isoformat(),
                mime.params.get('charset', 'us-ascii').lower(),
                str(headers.get('Content-Transfer-Encoding', '7bit')).strip().lower(),
                hashlib.sha256(body).hexdigest(),
            ], separators=(',', ':'))
    authorized_on = _rogers_purchase_date(fields['authorized_on']) if rogers_html else fields['authorized_on']
    card_last4 = fields["card_last4"]
    # Rogers documents CAD display amounts even when the original purchase was foreign.
    currency = 'CAD' if rogers_html else fields['currency']
    merchant = fields["merchant"]
    amount = _AMOUNT.fullmatch(fields["amount"])
    if (not amount or not re.fullmatch(r"[0-9]{4}", card_last4)
            or not re.fullmatch(r"[A-Z]{3}", currency) or not 1 <= len(merchant) <= 160
            or merchant != merchant.strip() or not merchant.isprintable()
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", authorized_on)):
        raise MessageRejected("unsupported_format")
    # The only free-text field must not swallow a second amount folded into
    # the same line by inline markup. Refuse even a genuine merchant name
    # with an amount-like decimal rather than choosing a displayed amount.
    if isinstance(fmt, ConfiguredHtmlAlertFormat) and re.search(r'[0-9][.,][0-9]{2}(?![0-9])', merchant):
        raise MessageRejected('unsupported_format')
    try:
        date.fromisoformat(authorized_on)
    except ValueError:
        raise MessageRejected("unsupported_format") from None
    whole, fraction = amount.groups()
    cents = int(whole.replace(",", "")) * 100 + int(fraction)
    if cents <= 0:
        raise MessageRejected("unsupported_format")
    key = hashlib.sha256(identity.encode('ascii')).hexdigest()
    return Alert(key, authorized_on, card_last4, -cents, currency, merchant)


def parse_message(
    raw: bytes,
    fmt: PurchaseAlertFormat,
    *,
    dns_lookup: DNSLookup | None = None,
    check_allowed: Callable[[], None] = lambda: None,
    deadline: float | None = None,
) -> Alert:
    """Accept signed plaintext or an explicitly selected HTML purchase profile.

    ``deadline``, if supplied, is the poll's absolute monotonic DNS cutoff.
    """
    message = _read_wire(raw)
    html = isinstance(fmt, (RogersHtmlAlertFormat, ConfiguredHtmlAlertFormat))
    required = (_REQUIRED_HEADERS - {b'message-id'}) | {b'date', b'content-type'} if html else _REQUIRED_HEADERS
    critical = []
    for name, value in message.headers:
        name = name.lower()
        if (html and name == b'date') or (_critical(name) and not (html and name == b'message-id')):
            if len(value) > _MAX_CRITICAL_HEADER_BYTES:
                raise MessageRejected("unsupported_format")
            critical.append(name)
    names = set(critical)
    if critical.count(b"from") != 1:
        raise MessageRejected("untrusted_sender")
    if critical.count(b"to") != 1:
        raise MessageRejected("untrusted_recipient")
    if (len(critical) != len(names) or not required.issubset(names) or names - required - _MIME_HEADERS):
        raise MessageRejected("unsupported_format")
    headers = _header_view(message.headers, names)
    _check_address(headers, 'From', fmt.sender, 'untrusted_sender')
    _check_address(headers, 'To', fmt.recipient, 'untrusted_recipient')
    signed_headers, signed_body = _authenticated_view(
        message, names, fmt.signing_domain.encode("ascii"), dns_lookup, check_allowed, deadline=deadline,
    )
    # Parse the signed canonical representation so DKIM-equivalent whitespace
    # changes cannot alter the subject, captured fields or deduplication key.
    headers = _header_view(signed_headers, names)
    _check_address(headers, 'From', fmt.sender, 'untrusted_sender')
    _check_address(headers, 'To', fmt.recipient, 'untrusted_recipient')
    return _purchase(fmt, headers, signed_body)
